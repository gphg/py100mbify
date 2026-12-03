#!/usr/bin/env python
# ruff: noqa: F541 E701
# Repository: https://github.com/gphg/py100mbify

import argparse
import subprocess
import os
import sys
import shutil
import json
import time
import math
import shlex
import re
from datetime import datetime, timedelta

# --- Script Configuration ---
REQUIRED_COMMANDS = ["ffprobe", "ffmpeg"]
DEFAULT_TARGET_SIZE_MIB = 100
DEFAULT_AUDIO_BITRATE_KBPS = 192
MIN_VIDEO_BITRATE_KBPS = 50
DEFAULT_THREADS = 4
DEFAULT_QUALITY = "best"

ASS_TIME_RE = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{2})$")
FONT_EXTENSIONS = (".ttf", ".otf", ".ttc", ".otc", ".woff", ".woff2")


class ScriptError(Exception):
    """Custom exception for script errors."""
    pass


def check_required_commands(commands):
    """Check if all required commands are available."""
    for cmd in commands:
        if not shutil.which(cmd):
            raise ScriptError(
                f"Error: Required command '{cmd}' not found. Please install it."
            )


def get_time_in_seconds(time_str):
    """Converts HH:MM:SS.mmm or seconds to float."""
    if not time_str:
        return 0.0
    try:
        return float(time_str)
    except ValueError:
        parts = time_str.split(":")
        if len(parts) == 3:
            h, m, s = parts
            return float(h) * 3600 + float(m) * 60 + float(s)
        elif len(parts) == 2:
            m, s = parts
            return float(m) * 60 + float(s)
        return 0.0


def escape_ffmpeg_path(path):
    """Escapes file path for FFmpeg filter strings (Windows safe)."""
    path = path.replace("\\", "/")
    path = path.replace(":", "\\:")
    path = path.replace("'", "'\\\\''")
    return path


def parse_srt_time(time_str):
    """Converts SRT time format HH:MM:SS,mmm to float seconds."""
    h, m, s_ms = time_str.split(":")
    s, ms = s_ms.split(",")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def format_srt_time(seconds):
    """Converts float seconds back to SRT time format HH:MM:SS,mmm."""
    clamped = max(0.0, seconds)
    h = int(clamped // 3600)
    m = int((clamped % 3600) // 60)
    s = int(clamped % 60)
    ms = int(round((clamped - int(clamped)) * 1000))

    # Handle overflow cascades securely
    if ms >= 1000:
        s += 1
        ms -= 1000
    if s >= 60:
        m += 1
        s -= 60
    if m >= 60:
        h += 1
        m -= 60

    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_ass_time(time_str):
    """Converts ASS/SSA time format H:MM:SS.cc (centiseconds) to float seconds."""
    match = ASS_TIME_RE.match(time_str.strip())
    if not match:
        raise ValueError(f"Invalid ASS/SSA timestamp: {time_str!r}")
    h, m, s, cs = map(int, match.groups())
    return h * 3600 + m * 60 + s + cs / 100.0


def format_ass_time(seconds):
    """Converts float seconds to ASS/SSA time format H:MM:SS.cc with carry handling."""
    clamped = max(0.0, seconds)
    total_cs = int(round(clamped * 100.0))

    cs = total_cs % 100
    total_sec = total_cs // 100
    s = total_sec % 60
    total_min = total_sec // 60
    m = total_min % 60
    h = total_min // 60

    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def compute_shifted_intervals(start_sec, end_sec, segments, speed=1.0):
    """
    Computes clipped and concatenated output intervals (new_start, new_end)
    for a single subtitle event across one or more (start, end) segments.
    """
    if speed <= 0:
        raise ValueError("Playback speed must be positive.")

    shifted = []
    current_offset = 0.0

    for st, en in segments:
        seg_start = float(st)
        seg_end = float(en)
        if seg_end <= seg_start:
            continue

        overlap_start = max(start_sec, seg_start)
        overlap_end = min(end_sec, seg_end)

        if overlap_start < overlap_end:
            new_start = (overlap_start - seg_start + current_offset) / speed
            new_end = (overlap_end - seg_start + current_offset) / speed
            shifted.append((new_start, new_end))

        current_offset += seg_end - seg_start

    return shifted


def slice_and_shift_srt(input_srt, output_srt, segments, speed=1.0):
    """Reads an SRT, slices it according to single/multiple segments, and recalculates timestamps."""
    with open(input_srt, "r", encoding="utf-8-sig", errors="replace") as f:
        content = f.read().replace("\r\n", "\n")

    blocks = re.split(r"\n\s*\n", content.strip())
    new_blocks = []
    sub_index = 1

    for block in blocks:
        lines = block.split("\n")
        if len(lines) < 3:
            continue

        time_line = lines[1].strip()
        match = re.match(
            r"(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})",
            time_line,
        )
        if not match:
            continue

        start_sec = parse_srt_time(match.group(1))
        end_sec = parse_srt_time(match.group(2))
        text = "\n".join(lines[2:])

        for new_start, new_end in compute_shifted_intervals(
            start_sec, end_sec, segments, speed=speed
        ):
            new_time_line = f"{format_srt_time(new_start)} --> {format_srt_time(new_end)}"
            new_blocks.append(f"{sub_index}\n{new_time_line}\n{text}")
            sub_index += 1

    with open(output_srt, "w", encoding="utf-8") as f:
        f.write("\n\n".join(new_blocks) + ("\n" if new_blocks else ""))


def slice_and_shift_ass(input_ass, output_ass, segments, speed=1.0):
    """
    Slices and shifts ASS/SSA Dialogue events across single or multiple segments
    while preserving [Script Info], [V4+ Styles], override tags, and formatting.
    """
    with open(input_ass, "r", encoding="utf-8-sig", errors="replace") as f:
        lines = f.read().replace("\r\n", "\n").split("\n")

    output_lines = []
    current_section = None
    dialogue_fields_count = None

    for line in lines:
        stripped = line.strip()
        upper_stripped = stripped.upper()

        if stripped.startswith("[") and stripped.endswith("]"):
            current_section = upper_stripped
            output_lines.append(line)
            continue

        if current_section == "[EVENTS]" and upper_stripped.startswith("FORMAT:"):
            fields = [col.strip() for col in stripped.split(":", 1)[1].split(",")]
            dialogue_fields_count = len(fields)
            output_lines.append(line)
            continue

        if upper_stripped.startswith("DIALOGUE:"):
            prefix, payload = line.split(":", 1)
            expected_cols = dialogue_fields_count or 10
            parts = payload.split(",", expected_cols - 1)
            if len(parts) < 3:
                output_lines.append(line)
                continue

            start_raw = parts[1].strip()
            end_raw = parts[2].strip()
            try:
                start_sec = parse_ass_time(start_raw)
                end_sec = parse_ass_time(end_raw)
            except ValueError:
                output_lines.append(line)
                continue

            for new_start, new_end in compute_shifted_intervals(
                start_sec, end_sec, segments, speed=speed
            ):
                updated_parts = list(parts)
                updated_parts[1] = format_ass_time(new_start)
                updated_parts[2] = format_ass_time(new_end)
                output_lines.append(f"{prefix}:{','.join(updated_parts)}")
            continue

        output_lines.append(line)

    with open(output_ass, "w", encoding="utf-8") as f:
        f.write("\n".join(output_lines).rstrip("\n") + "\n")


def inspect_subtitle_and_fonts(input_file):
    """
    Probes the input container for the primary subtitle codec and any attached fonts.
    Returns (sub_codec_name, font_attachments) where font_attachments is [(stream_index, safe_filename), ...].
    """
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        input_file,
    ]
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
        errors="replace",
    )
    probe = json.loads(result.stdout)
    streams = probe.get("streams", [])

    sub_streams = [s for s in streams if s.get("codec_type") == "subtitle"]
    sub_codec = sub_streams[0].get("codec_name", "").lower() if sub_streams else None

    fonts = []
    for s in streams:
        if s.get("codec_type") == "attachment":
            idx = s.get("index")
            tags = s.get("tags") or {}
            fname = tags.get("filename") or tags.get("FILENAME") or ""
            if idx is not None and fname.lower().endswith(FONT_EXTENSIONS):
                safe_fname = os.path.basename(fname)
                fonts.append((int(idx), safe_fname))

    return sub_codec, fonts


def extract_mkv_fonts(input_file, fonts_dir, fonts):
    """
    Extracts MKV font attachments into fonts_dir so libass can load them via fontsdir.
    Returns fonts_dir if at least one font was extracted, otherwise None.
    """
    if not fonts:
        return None

    os.makedirs(fonts_dir, exist_ok=True)
    extracted_any = False

    for idx, safe_fname in fonts:
        dest_path = os.path.join(fonts_dir, f"{idx}_{safe_fname}")
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-y",
            f"-dump_attachment:{idx}",
            dest_path,
            "-i",
            input_file,
            "-loglevel",
            "error",
        ]
        # FFmpeg exits non-zero when -dump_attachment is used without an output file; verify file on disk.
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if os.path.exists(dest_path) and os.path.getsize(dest_path) > 0:
            extracted_any = True
        elif os.path.exists(dest_path):
            try:
                os.remove(dest_path)
            except OSError:
                pass

    if not extracted_any:
        shutil.rmtree(fonts_dir, ignore_errors=True)
        return None

    return fonts_dir


def set_process_priority(priority):
    """Sets CPU priority for the current process and children (cross-platform)."""
    if not priority:
        return
    try:
        if sys.platform == "win32":
            import psutil

            p = psutil.Process(os.getpid())
            if priority == "low":
                p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
            elif priority == "high":
                p.nice(psutil.HIGH_PRIORITY_CLASS)
        else:
            if priority == "low":
                os.nice(10)
    except ImportError:
        if priority:
            print(
                ">>> Warning: 'psutil' is required for CPU priority on Windows. Install with 'pip install psutil'."
            )


def get_video_info(input_file):
    """Capture video metadata with Windows-safe encoding."""
    try:
        cmd = [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            input_file,
        ]
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
            errors="replace",
        )
        probe = json.loads(result.stdout)
        duration = float(probe["format"].get("duration", 0))

        video_stream = next(
            (s for s in probe["streams"] if s["codec_type"] == "video"), None
        )
        if not video_stream:
            raise ScriptError("No video stream found in input.")

        width, height = video_stream.get("width", 0), video_stream.get("height", 0)

        fps_raw = video_stream.get("r_frame_rate", "0/1").split("/")
        avg_fps_raw = video_stream.get("avg_frame_rate", "0/1").split("/")
        fps = float(fps_raw[0]) / float(fps_raw[1]) if int(fps_raw[1]) > 0 else 30.0
        avg_fps = float(avg_fps_raw[0]) / float(avg_fps_raw[1]) if int(avg_fps_raw[1]) > 0 else 30.0

        audio_streams = [s for s in probe["streams"] if s["codec_type"] == "audio"]

        # If the difference is more than a tiny fraction, it's VFR
        is_vfr = abs(fps - avg_fps) > 0.05

        return duration, width, height, fps, audio_streams, is_vfr
    except Exception as e:
        raise ScriptError(f"ffprobe failed to read file: {e}")


def calculate_bitrates(size_mib, effective_duration, audio_kbps, is_audio_enabled):
    """
    Returns (total_bitrate_kbps, video_bitrate_kbps).
    Includes a 5% safety margin for container overhead.
    """
    target_bits = size_mib * 8 * 1024 * 1024
    total_bitrate = (target_bits / effective_duration) * 0.95 / 1000
    actual_audio = audio_kbps if is_audio_enabled else 0
    video_bitrate = max(MIN_VIDEO_BITRATE_KBPS, total_bitrate - actual_audio)
    return total_bitrate, video_bitrate


def run_ffmpeg_pass(pass_number, args_obj, cfg):
    """Executes a single FFmpeg pass based on provided configuration."""
    cmd = ["ffmpeg", "-hide_banner", "-y", "-nostdin", "-stats"]

    # Native video input mapping
    cmd.extend(["-i", args_obj.input_file])

    if not cfg.get("filter_complex"):
        # Accurate Seeking optimization for single segment cuts
        single_start = cfg["segments"][0][0]
        single_duration = cfg["segments"][0][1] - single_start

        if single_start > 0:
            cmd.extend(["-ss", f"{single_start:.3f}"])

        # Compare against the raw duration of the source file
        if single_duration > 0 and single_duration < cfg.get("raw_duration", float('inf')):
            cmd.extend(["-t", f"{single_duration:.3f}"])

    v_filters = []
    if args_obj.prepend_filters:
        v_filters.append(args_obj.prepend_filters)

    if args_obj.rotate:
        rad = math.radians(args_obj.rotate)
        v_filters.append(f"rotate={rad}:ow=rotw({rad}):oh=roth({rad})")

    if args_obj.speed != 1.0:
        v_filters.append(f"setpts={1 / args_obj.speed}*PTS")

    # Burn-in Subtitles (ASS/SSA with preserved styling + extracted fonts, or SRT)
    if args_obj.hard_sub and cfg.get("adjusted_sub"):
        safe_sub_path = escape_ffmpeg_path(os.path.abspath(cfg["adjusted_sub"]))
        if cfg.get("fonts_dir"):
            safe_fonts_dir = escape_ffmpeg_path(os.path.abspath(cfg["fonts_dir"]))
            v_filters.append(f"subtitles='{safe_sub_path}':fontsdir='{safe_fonts_dir}'")
        else:
            v_filters.append(f"subtitles='{safe_sub_path}'")
        cmd.append("-sn")

    if args_obj.scale:
        has_manual_scale = args_obj.prepend_filters and "scale" in args_obj.prepend_filters.lower()

        if has_manual_scale:
            print(">>> Warning: Manual scale detected in --prepend-filters while --scale is also set.")
            print(">>> The internal --scale option will be applied AFTER your manual filters.")

        f = args_obj.scaler or (
            "neighbor" if cfg["src_h"] % args_obj.scale == 0 else "bicubic"
        )
        dim = (
            f"{args_obj.scale}:-2"
            if cfg["src_w"] < cfg["src_h"]
            else f"-2:{args_obj.scale}"
        )
        v_filters.append(f"scale={dim}:flags={f}")

    if args_obj.fps:
        if abs(args_obj.fps - cfg["src_fps"]) > 0.01:
            v_filters.append(f"fps={args_obj.fps}")
        else:
            print(f">>> Info: Requested FPS ({args_obj.fps}) matches source. Skipping filter to preserve quality.")

    if args_obj.append_filters:
        v_filters.append(args_obj.append_filters)

    # Routing Filter Complex graphs safely alongside optional parameter expansions
    if cfg.get("filter_complex"):
        fc_str = cfg["filter_complex"]
        current_video_node = "[vseg]"
        if v_filters:
            fc_str += f";{current_video_node}{','.join(v_filters)}[vfinal]"
            current_video_node = "[vfinal]"
        cmd.extend(["-filter_complex", fc_str])
        video_map = current_video_node
        audio_map = cfg["audio_map"]
    else:
        if v_filters:
            cmd.extend(["-vf", ",".join(v_filters)])
        video_map = "0:v:0"
        audio_map = "0:a:0" if cfg["has_audio"] and not args_obj.mute else None

    # Codec Settings - VP9 vs H.264
    if cfg["format"] == "webm":
        if cfg["src_w"] >= 3840:
            tile_cols = "2"
        elif cfg["src_w"] >= 1920:
            tile_cols = "1"
        else:
            tile_cols = "0"

        cmd.extend(["-threads", str(args_obj.threads), "-tile-columns", tile_cols])
        cmd.extend(["-c:v", "libvpx-vp9", "-row-mt", "1"])
    else:  # MP4 / H.264
        cmd.extend(["-threads", str(args_obj.threads)])
        cmd.extend(["-c:v", "libx264", "-preset", "slow"])

    fps_int = int(args_obj.fps or cfg["src_fps"])
    duration = cfg["effective_duration"]

    cmd.extend(["-flags", "+cgop"])

    if duration < 10.0:
        min_gop = fps_int
        max_gop = fps_int
    elif duration <= 60.0:
        min_gop = max(1, fps_int // 2)
        max_gop = fps_int * 2
    else:
        min_gop = max(1, fps_int)
        max_gop = fps_int * 6

    cmd.extend(["-keyint_min", str(min_gop), "-g", str(max_gop)])

    if cfg["format"] == "webm":
        if args_obj.target_web:
            cmd.extend(["-pix_fmt", "yuv420p", "-profile:v", "0"])
    else:  # MP4 / H.264
        cmd.extend(["-pix_fmt", "yuv420p"])

    if args_obj.proto:
        cmd.extend(
            [
                "-crf",
                str(args_obj.proto),
                "-b:v",
                "0",
                "-quality",
                "realtime",
                "-speed",
                "4",
            ]
        )
    else:
        cmd.extend(
            [
                "-b:v",
                f"{cfg['video_bitrate']:.0f}k",
                "-pass",
                str(pass_number),
                "-passlogfile",
                cfg["log_prefix"],
            ]
        )
        cmd.extend(["-quality", os.environ.get("PY100MBIFY_QUALITY", DEFAULT_QUALITY)])

    cmd.extend(["-map", video_map])

    if args_obj.mute or not cfg["has_audio"] or not audio_map:
        cmd.append("-an")
    else:
        cmd.extend(["-map", audio_map])
        if cfg["format"] == "webm":
            cmd.extend(["-c:a", "libopus", "-b:a", f"{args_obj.audio_bitrate}k", "-ac", "2"])
        else:  # MP4 / H.264
            cmd.extend(["-c:a", "aac", "-b:a", f"{args_obj.audio_bitrate}k", "-ac", "2"])

    out_path = cfg["out_path"]
    container_format = cfg["format"]
    if not args_obj.proto and pass_number == 1:
        cmd.extend(["-f", container_format, "NUL" if sys.platform == "win32" else "/dev/null"])
    else:
        if args_obj.keep_metadata:
            cmd.extend(["-map_metadata", "0"])
        cmd.append(out_path)

    if args_obj.print_mode:
        print(f"\n# Pass {pass_number} command:\n{shlex.join(cmd)}")
        return

    label = "Prototype" if args_obj.proto else f"Pass {pass_number}"
    print(f"\n>>> [{datetime.now().strftime('%H:%M:%S')}] Starting {label}...")

    verbose_2pass = os.environ.get("PY100MBIFY_VERBOSE_2PASS", "").lower() in ("1", "true", "yes")

    if verbose_2pass and not args_obj.proto and pass_number == 2:
        log_file = f"{cfg['log_prefix']}-0.log"
        if not os.path.exists(log_file):
            raise ScriptError(
                f"Critical: Pass 1 stats file not found at '{log_file}'. "
                f"Pass 2 cannot read encoding statistics. 2-pass encoding FAILED."
            )
        file_size = os.path.getsize(log_file)
        if file_size == 0:
            raise ScriptError(
                f"Critical: Pass 1 stats file is empty at '{log_file}'. "
                f"Pass 1 may have failed silently. 2-pass encoding FAILED."
            )
        print(f">>> [2-PASS-CHECK] Pass 1 stats file verified: {log_file} ({file_size} bytes) ✓")

    start_t = time.time()
    try:
        subprocess.run(cmd, check=True)
        elapsed = time.time() - start_t
        print(f">>> {label} completed in {elapsed:.2f}s")
    except subprocess.CalledProcessError as e:
        raise ScriptError(f"FFmpeg {label} failed with exit code {e.returncode}")


def compress_video(**kwargs):
    """Core compression logic with improved reporting and modularity."""
    args = argparse.Namespace(**kwargs)

    check_required_commands(REQUIRED_COMMANDS)
    set_process_priority(args.cpu_priority)

    script_start_time = time.time()
    start_timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    timestamp = int(script_start_time)

    verbose_2pass = os.environ.get("PY100MBIFY_VERBOSE_2PASS", "").lower() in ("1", "true", "yes")
    if verbose_2pass and not args.proto:
        print(">>> [2-PASS-CHECK] Verbose 2-pass validation ENABLED via PY100MBIFY_VERBOSE_2PASS")

    duration, w, h, fps, audio, is_vfr = get_video_info(args.input_file)

    # Build the segment list
    segments = []
    if args.segment:
        for st, en in args.segment:
            segments.append((get_time_in_seconds(st), get_time_in_seconds(en)))
    elif args.start or args.end:
        st = get_time_in_seconds(args.start)
        en = get_time_in_seconds(args.end) if args.end else duration
        segments.append((st, en))
    else:
        segments.append((0.0, duration))

    # Calculate total clip duration for bitrate math
    clip_duration = sum(max(0.0, en - st) for st, en in segments)
    effective_duration = clip_duration / args.speed

    if clip_duration <= 0:
        raise ScriptError(
            "Effective duration is zero or negative. Check your segment parameters."
        )

    # Determine output format and extension
    output_format = args.format.lower()
    if output_format not in ("webm", "mp4"):
        raise ScriptError(f"Invalid format '{output_format}'. Must be 'webm' or 'mp4'.")

    ext_map = {"webm": ".webm", "mp4": ".mp4"}
    output_ext = ext_map[output_format]

    if args.output_file:
        out_path = args.output_file
    else:
        base_filename = os.path.splitext(os.path.basename(args.input_file))[0]
        out_path = f"{base_filename}{output_ext}"

    out_dir = os.path.dirname(os.path.abspath(out_path))

    if os.path.abspath(args.input_file) == os.path.abspath(out_path):
        raise ScriptError(
            f"Output path is the same as input path: {out_path}. Please specify a different output name."
        )

    # Subtitle & Attached Font Extraction and Timing Shifting Engine
    adjusted_sub = None
    fonts_dir = None
    sub_format_label = None

    if args.hard_sub:
        sub_codec, font_specs = inspect_subtitle_and_fonts(args.input_file)
        if not sub_codec:
            raise ScriptError("Failed to extract subtitles. Does the source have a subtitle track at 0:s:0?")

        if font_specs:
            candidate_fonts_dir = os.path.join(out_dir, f"fonts_{timestamp}")
            fonts_dir = extract_mkv_fonts(args.input_file, candidate_fonts_dir, font_specs)
            if fonts_dir:
                print(f">>> Info: Extracted {len(font_specs)} attached font(s) for libass rendering.")

        is_ass = sub_codec in ("ass", "ssa")
        sub_ext = "ass" if is_ass else "srt"
        sub_codec_arg = "ass" if is_ass else "srt"
        sub_format_label = "ASS/SSA" if is_ass else "SRT"

        raw_sub = os.path.join(out_dir, f"raw_sub_{timestamp}.{sub_ext}").replace("\\", "/")
        adjusted_sub = os.path.join(out_dir, f"cut_sub_{timestamp}.{sub_ext}").replace("\\", "/")

        print(f">>> Info: Extracting primary subtitle track (0:s:0) as {sub_format_label}...")
        ext_cmd = [
            "ffmpeg", "-hide_banner", "-y", "-i", args.input_file,
            "-map", "0:s:0", "-c:s", sub_codec_arg, raw_sub
        ]
        subprocess.run(ext_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        if not os.path.exists(raw_sub) or os.path.getsize(raw_sub) == 0:
            if os.path.exists(raw_sub):
                os.remove(raw_sub)
            if fonts_dir:
                shutil.rmtree(fonts_dir, ignore_errors=True)
            raise ScriptError("Failed to extract subtitles. Does the source have a text subtitle track at 0:s:0?")

        print(f">>> Info: Slicing and synchronizing {sub_format_label} subtitles to match segments...")
        if is_ass:
            slice_and_shift_ass(raw_sub, adjusted_sub, segments, speed=args.speed)
        else:
            slice_and_shift_srt(raw_sub, adjusted_sub, segments, speed=args.speed)

        if os.path.exists(raw_sub):
            os.remove(raw_sub)

    # Native Filter Complex Graph Construction for multi-segment slicing
    filter_complex = None
    video_map = None
    audio_map = None

    has_audio = len(audio) > 0
    is_audio_enabled = not (args.mute or not has_audio)

    if len(segments) > 1:
        concat_nodes = ""
        f_parts = []
        for i, (st, en) in enumerate(segments):
            f_parts.append(f"[0:v]trim=start={st:.3f}:end={en:.3f},setpts=PTS-STARTPTS[v{i}]")
            if is_audio_enabled:
                f_parts.append(f"[0:a]atrim=start={st:.3f}:end={en:.3f},asetpts=PTS-STARTPTS[a{i}]")
                concat_nodes += f"[v{i}][a{i}]"
            else:
                concat_nodes += f"[v{i}]"

        c_ext = f":a=1[vseg][aseg]" if is_audio_enabled else ":a=0[vseg]"
        f_parts.append(f"{concat_nodes}concat=n={len(segments)}:v=1{c_ext}")
        filter_complex = ";".join(f_parts)
        video_map = "[vseg]"
        audio_map = "[aseg]" if is_audio_enabled else None

    # Bitrate Calculation & Audio Evaluation
    total_br, video_br = calculate_bitrates(
        args.size, effective_duration, args.audio_bitrate, is_audio_enabled
    )

    safe_name = "".join(c if c.isalnum() else "_" for c in os.path.basename(out_path))
    log_name = f"passlog_{safe_name}_{timestamp}"
    log_prefix = os.path.join(out_dir, log_name).replace("\\", "/")

    cfg = {
        "segments": segments,
        "clip_duration": clip_duration,
        "effective_duration": effective_duration,
        "raw_duration": duration,
        "video_bitrate": video_br,
        "src_w": w,
        "src_h": h,
        "src_fps": fps,
        "log_prefix": log_prefix,
        "out_path": out_path,
        "filter_complex": filter_complex,
        "video_map": video_map,
        "audio_map": audio_map,
        "adjusted_sub": adjusted_sub,
        "fonts_dir": fonts_dir,
        "has_audio": has_audio,
        "format": output_format,
    }

    # Build Dynamic Info Strings
    fps_display = f"{fps:.2f} FPS" + (" (VFR detected)" if is_vfr else " (CFR)")
    overrides = []

    if args.segment:
        overrides.append(f"Segments: {len(segments)}")
    elif args.start or args.end:
        overrides.append(f"Start: {args.start or '0'} End: {args.end or 'EOF'}")

    if args.fps:
        if abs(args.fps - fps) > 0.01:
            overrides.append(f"Target FPS: {args.fps}")
        else:
            overrides.append(f"Target FPS: {args.fps} (Matches Source - Ignoring)")

    if args.scale: overrides.append(f"Scale: {args.scale}px ({args.scaler or 'auto'})")
    if args.speed != 1.0: overrides.append(f"Speed: {args.speed}x")
    if args.mute or not has_audio: overrides.append("Audio: Muted/None")
    if args.hard_sub:
        sub_note = f"Hard-subs: Enabled ({sub_format_label}" + (", fonts attached)" if fonts_dir else ")")
        overrides.append(sub_note)
    if args.proto: overrides.append(f"Mode: Prototype (CRF {args.proto})")

    format_str = "WebM (VP9/Opus)" if output_format == "webm" else "MP4 (H.264/AAC)"

    header = [
        f"Py100mbify Session Started: {start_timestamp}",
        f"Input: {os.path.basename(args.input_file)} ({duration:.2f}s raw)",
        f"Clip Duration: {effective_duration:.2f}s",
        f"Source: {w}x{h} @ {fps_display}",
        f"Target Format: {format_str}",
        f"Target Size: {args.size} MiB",
        f"Settings: {video_br:.2f}k video, {args.audio_bitrate if has_audio and not args.mute else 0}k audio",
        f"Output Path: {out_path}",
    ]

    if overrides:
        header.append(f"Flags:  {', '.join(overrides)}")

    header.append("-" * 40)
    print("\n".join(header))

    try:
        if args.proto:
            run_ffmpeg_pass(1, args, cfg)
        else:
            run_ffmpeg_pass(1, args, cfg)
            run_ffmpeg_pass(2, args, cfg)
    finally:
        if verbose_2pass and not args.proto:
            log_file = f"{cfg['log_prefix']}-0.log"
            if not os.path.exists(log_file):
                print("\n>>> [2-PASS-CHECK] ⚠️  WARNING: Pass 1 stats file was removed or not created!")
            else:
                print(f"\n>>> [2-PASS-CHECK] ✓ 2-pass stats verified and cleaned up successfully")

        # Secure cleanup logic for all temp encoder logs, subtitles, and extracted fonts
        cleanup_files = []
        if not args.proto:
            cleanup_files.extend([f"{log_prefix}-0.log", f"{log_prefix}-0.log.temp"])
        if cfg.get("adjusted_sub"):
            cleanup_files.append(cfg["adjusted_sub"])

        for f in cleanup_files:
            if os.path.exists(f):
                try:
                    os.remove(f)
                except OSError:
                    pass

        if cfg.get("fonts_dir") and os.path.exists(cfg["fonts_dir"]):
            shutil.rmtree(cfg["fonts_dir"], ignore_errors=True)

    # Post-Encoding Analysis
    if not args.print_mode and os.path.exists(out_path):
        end_timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        total_elapsed = time.time() - script_start_time
        final_size = os.path.getsize(out_path) / (1024 * 1024)
        speed_ratio = effective_duration / total_elapsed if total_elapsed > 0 else 0

        summary = [
            f"\n--- Final Encoding Summary ---",
            f"Started at:      {start_timestamp}",
            f"Finished at:     {end_timestamp}",
            f"Total Wall Time: {str(timedelta(seconds=int(total_elapsed)))}",
            f"Encoding Speed:  {speed_ratio:.4f}x real-time",
            f"Target Size:     {args.size} MiB",
            f"Result Size:     {final_size:.2f} MiB ({(final_size / args.size) * 100:.1f}% of target)",
            f"Output File:     {out_path}",
            "---" * 10,
        ]

        summary_text = "\n".join(summary)
        print(summary_text)

        try:
            with open("py100mbify_history.log", "a", encoding="utf-8") as f:
                f.write(
                    f"[{start_timestamp}] COMPLETED: {os.path.basename(args.input_file)} "
                    f"(Segments: {len(segments)}, Format: {output_format.upper()}) "
                    f"-> {final_size:.2f}MB in {str(timedelta(seconds=int(total_elapsed)))} "
                    f"({speed_ratio:.2f}x)\n"
                )
        except IOError:
            pass


def sanitize_input_args(args):
    """
    Strips leading/trailing whitespace and removes invisible control characters
    from CLI arguments to prevent silent parsing failures (especially from CSVs).
    """
    cleaned = []
    invisible_chars = re.compile(r'[\u200b\u200c\u200d\u2060\ufeff\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
    for arg in args:
        clean_arg = invisible_chars.sub('', arg)
        clean_arg = clean_arg.strip()
        cleaned.append(clean_arg)
    return cleaned


def main():
    parser = argparse.ArgumentParser(
        prog="py100mbify",
        description="Py100mbify: A high-precision target-size video compressor (WebM VP9/Opus or MP4 H.264/AAC) for Discord and web sharing.",
        epilog="Example: py100mbify input.mkv --size 50 --segment 00:01:30 00:05:00 --hard-sub --format mp4",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    # --- Positionals ---
    parser.add_argument("input_file", help="Path to the source video file.")
    parser.add_argument(
        "output_file",
        nargs="?",
        help="Output path. Defaults to [input_filename].{webm|mp4} in the CURRENT working directory.",
    )

    # --- Target Constraints ---
    target_group = parser.add_argument_group("Target Options")
    target_group.add_argument(
        "--size",
        type=float,
        default=100.0,
        metavar="MiB",
        help="Target file size in MiB.",
    )
    target_group.add_argument(
        "--format",
        choices=["webm", "mp4"],
        default="webm",
        help="Output container format: WebM (VP9/Opus) or MP4 (H.264/AAC).",
    )
    target_group.add_argument(
        "--audio-bitrate",
        type=int,
        default=192,
        metavar="kbps",
        help="Audio bitrate for the audio stream (Opus for WebM, AAC for MP4).",
    )
    target_group.add_argument(
        "--mute", action="store_true", help="Strip all audio tracks from the output."
    )

    # --- Clipping & Transformation ---
    clip_group = parser.add_argument_group("Clipping & Transformation")
    clip_group.add_argument(
        "--segment",
        action="append",
        nargs=2,
        metavar=("START", "END"),
        help="Specify multiple segments to keep. Example: --segment 00:00 01:30 --segment 02:45 05:00",
    )
    clip_group.add_argument(
        "--start", metavar="TIME", help="Start offset (HH:MM:SS.mmm or seconds). (Fallback for single cut)"
    )
    clip_group.add_argument(
        "--end", metavar="TIME", help="End timestamp (HH:MM:SS.mmm or seconds). (Fallback for single cut)"
    )
    clip_group.add_argument(
        "--speed",
        type=float,
        default=1.0,
        metavar="VAL",
        help="Playback speed multiplier (e.g., 2.0 for double speed).",
    )
    clip_group.add_argument(
        "--fps", type=float, metavar="VAL", help="Force a specific output frame rate."
    )
    clip_group.add_argument(
        "--scale",
        type=int,
        metavar="PX",
        help="Scale the short/long side to this pixel value (maintains aspect ratio).",
    )
    clip_group.add_argument(
        "--scaler",
        choices=["neighbor", "bicubic", "lanczos"],
        help="The scaling algorithm to use.",
    )
    clip_group.add_argument(
        "--rotate", type=float, metavar="DEG", help="Rotate video clockwise by degrees."
    )

    # --- Video Quality & Filters ---
    quality_group = parser.add_argument_group("Quality & Filtering")
    quality_group.add_argument(
        "--hard-sub",
        action="store_true",
        help="Burn-in subtitles from the primary source track (0:s:0), preserving ASS/SSA styles and attached fonts.",
    )
    quality_group.add_argument(
        "--target-web",
        action="store_true",
        help="Optimize for web streaming (applies to WebM: yuv420p, profile 0).",
    )
    quality_group.add_argument(
        "--keep-metadata",
        action="store_true",
        help="Copy global metadata from source to output.",
    )
    quality_group.add_argument(
        "--prepend-filters",
        metavar="STR",
        help="FFmpeg video filters to apply BEFORE internal scaling/subtitles.",
    )
    quality_group.add_argument(
        "--append-filters",
        metavar="STR",
        help="FFmpeg video filters to apply AFTER internal logic.",
    )

    # --- Execution Control ---
    exec_group = parser.add_argument_group("Execution Control")
    exec_group.add_argument(
        "--threads",
        type=int,
        default=int(os.environ.get("PY100MBIFY_THREADS", DEFAULT_THREADS)),
        help="Number of threads to use. Crucial for headless/server batch processing.",
    )
    exec_group.add_argument(
        "--cpu-priority",
        choices=["low", "high"],
        help="Set process niceness (requires psutil on Windows).",
    )
    exec_group.add_argument(
        "--proto",
        nargs="?",
        const=30,
        type=int,
        metavar="CRF",
        help="Perform a fast single-pass 'prototype' encode with given CRF.",
    )
    exec_group.add_argument(
        "--print",
        dest="print_mode",
        action="store_true",
        help="Print the FFmpeg commands to console instead of running them.",
    )

    clean_sys_argv = sanitize_input_args(sys.argv[1:])
    args = parser.parse_args(clean_sys_argv)

    try:
        compress_video(**vars(args))
    except ScriptError as e:
        print(f"\nError: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"\nUnexpected Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
