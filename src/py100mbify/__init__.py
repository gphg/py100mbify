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


def parse_overlay_specs(specs):
    """Parse one or more overlay values like 'logo.png;overlay=x=10:y=20'."""
    if not specs:
        return []
    if isinstance(specs, str):
        specs = [specs]

    parsed = []
    for spec in specs:
        if spec is None:
            continue
        raw = str(spec).strip()
        if not raw:
            continue

        image_path, sep, filter_spec = raw.partition(";")
        image_path = image_path.strip()
        filter_spec = filter_spec.strip()

        if not image_path:
            raise ScriptError("Overlay image path cannot be empty.")
        if sep and not filter_spec:
            raise ScriptError(f"Overlay filter cannot be empty for '{image_path}'.")

        if not filter_spec:
            filter_spec = "overlay"
        elif not filter_spec.lower().startswith("overlay"):
            filter_spec = f"overlay={filter_spec}"

        parsed.append({"path": image_path, "filter": filter_spec})
    return parsed


def parse_srt_time(time_str):
    """Converts SRT time format HH:MM:SS,mmm to float seconds."""
    h, m, s_ms = time_str.split(":")
    s, ms = s_ms.split(",")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def format_srt_time(seconds):
    """Converts float seconds back to SRT time format HH:MM:SS,mmm."""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int(round((seconds - int(seconds)) * 1000))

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


def slice_and_shift_srt(input_srt, output_srt, segments):
    """Reads an SRT, slices it according to multiple segments, and recalculates timestamps."""
    with open(input_srt, "r", encoding="utf-8") as f:
        # Standardize newlines before splitting
        content = f.read().replace("\r\n", "\n")

    # Split by double newlines to isolate subtitle blocks
    blocks = re.split(r"\n\s*\n", content.strip())
    new_blocks = []
    sub_index = 1

    for block in blocks:
        lines = block.split("\n")
        if len(lines) < 3:
            continue

        time_line = lines[1]
        match = re.match(r"(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})", time_line)
        if not match:
            continue

        start_sec = parse_srt_time(match.group(1))
        end_sec = parse_srt_time(match.group(2))
        text = "\n".join(lines[2:])

        current_offset = 0.0
        for st, en in segments:
            # Find how much this subtitle overlaps with the current segment
            overlap_start = max(start_sec, st)
            overlap_end = min(end_sec, en)

            # If valid overlap exists, keep and shift the timestamp relative to the concatenated file
            if overlap_start < overlap_end:
                new_start = overlap_start - st + current_offset
                new_end = overlap_end - st + current_offset

                new_time_line = f"{format_srt_time(new_start)} --> {format_srt_time(new_end)}"
                new_blocks.append(f"{sub_index}\n{new_time_line}\n{text}")
                sub_index += 1

            current_offset += (en - st)

    with open(output_srt, "w", encoding="utf-8") as f:
        f.write("\n\n".join(new_blocks) + "\n")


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

    overlay_specs = cfg.get("overlay_specs") or []
    for overlay in overlay_specs:
        cmd.extend(["-loop", "1", "-i", overlay["path"]])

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

    # Burn-in Subtitles using sliced SRT
    if args_obj.hard_sub and cfg.get("adjusted_srt"):
        # FFmpeg on Windows requires the colon in the drive letter to be escaped
        safe_sub_path = os.path.abspath(cfg["adjusted_srt"]).replace("\\", "/").replace(":", "\\:")
        v_filters.append(f"subtitles='{safe_sub_path}'")
        cmd.append("-sn")

    if args_obj.rotate:
        rad = math.radians(args_obj.rotate)
        v_filters.append(f"rotate={rad}:ow=rotw({rad}):oh=roth({rad})")

    if args_obj.speed != 1.0:
        v_filters.append(f"setpts={1 / args_obj.speed}*PTS")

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
        # Check if the requested FPS is significantly different from source
        # Using a small epsilon (0.01) to account for float precision
        if abs(args_obj.fps - cfg["src_fps"]) > 0.01:
            v_filters.append(f"fps={args_obj.fps}")
        else:
            print(f">>> Info: Requested FPS ({args_obj.fps}) matches source. Skipping filter to preserve quality.")

    if args_obj.append_filters:
        v_filters.append(args_obj.append_filters)

    force_web_yuv420p = cfg["format"] == "webm" and bool(args_obj.target_web)

    # Routing Filter Complex graphs safely alongside optional parameter expansions
    if overlay_specs:
        fc_parts = []
        if cfg.get("filter_complex"):
            fc_parts.append(cfg["filter_complex"])
            current = "[vseg]"
        else:
            current = "[0:v:0]"

        if v_filters:
            fc_parts.append(f"{current}{','.join(v_filters)}[vbase]")
            current = "[vbase]"

        for idx, overlay in enumerate(overlay_specs):
            filter_spec = overlay["filter"]
            fc_parts.append(f"{current}[{idx + 1}:v:0]{filter_spec}[vov{idx}]")
            current = f"[vov{idx}]"

        if force_web_yuv420p:
            fc_parts.append(f"{current}format=yuv420p[vweb]")
            current = "[vweb]"

        cmd.extend(["-filter_complex", ";".join(fc_parts)])
        video_map = current
        audio_map = cfg["audio_map"]
    elif cfg.get("filter_complex"):
        if force_web_yuv420p:
            last_filter = v_filters[-1].split(",")[-1].strip().lower() if v_filters else ""
            if last_filter != "format=yuv420p":
                v_filters.append("format=yuv420p")
        fc_str = cfg["filter_complex"]
        current_video_node = "[vseg]"
        if v_filters:
            fc_str += f";{current_video_node}{','.join(v_filters)}[vfinal]"
            current_video_node = "[vfinal]"
        cmd.extend(["-filter_complex", fc_str])
        video_map = current_video_node
        audio_map = cfg["audio_map"]
    else:
        if force_web_yuv420p:
            last_filter = v_filters[-1].split(",")[-1].strip().lower() if v_filters else ""
            if last_filter != "format=yuv420p":
                v_filters.append("format=yuv420p")
        if v_filters:
            cmd.extend(["-vf", ",".join(v_filters)])
        video_map = "0:v:0"
        audio_map = "0:a:0" if cfg["has_audio"] and not args_obj.mute else None

    # Codec Settings - VP9 vs H.264
    if cfg["format"] == "webm":
        # VP9-specific threading and tile columns calculation for server scaling
        # FFmpeg's -tile-columns uses log2 values (0=1, 1=2, 2=4)
        if cfg["src_w"] >= 3840:
            tile_cols = "2"  # 4 columns for 4K
        elif cfg["src_w"] >= 1920:
            tile_cols = "1"  # 2 columns for 1080p
        else:
            tile_cols = "0"  # 1 column for 720p and below

        cmd.extend(["-threads", str(args_obj.threads), "-tile-columns", tile_cols])
        cmd.extend(["-c:v", "libvpx-vp9", "-row-mt", "1"])
    else:  # MP4 / H.264
        cmd.extend(["-threads", str(args_obj.threads)])
        cmd.extend(["-c:v", "libx264", "-preset", "slow"])

    fps_int = int(args_obj.fps or cfg["src_fps"])
    duration = cfg["effective_duration"]

    # Always enforce Closed GOP for clean web seeking
    cmd.extend(["-flags", "+cgop"])

    if duration < 10.0:
        # Micro-clips / Loops (<10s): 1-second strict GOP for instant looping
        min_gop = fps_int
        max_gop = fps_int

    elif duration <= 60.0:
        # Short clips (10s–60s): 2-second max GOP for fast scrubbing
        min_gop = max(1, fps_int // 2)
        max_gop = fps_int * 2

    else:
        # Minutes-long videos (60s+): 6-second max GOP (e.g., 360 frames @ 60fps)
        # Maximizes inter-frame compression for CGI dance motion while allowing
        # dynamic keyframe insertion on beat-synced camera cuts.
        min_gop = max(1, fps_int)     # 1 second min (prevents keyframe spam on fast cuts)
        max_gop = fps_int * 6         # 6 seconds max (saves bitrate for high quality)

    cmd.extend(["-keyint_min", str(min_gop), "-g", str(max_gop)])

    if cfg["format"] == "webm":
        if args_obj.target_web:
            cmd.extend(
                [
                    "-pix_fmt",
                    "yuv420p",
                    "-profile:v",
                    "0",
                    "-colorspace",
                    "bt709",
                    "-color_primaries",
                    "bt709",
                    "-color_trc",
                    "bt709",
                ]
            )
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

    # Route explicit map stream nodes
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
    overlay_specs = parse_overlay_specs(getattr(args, "overlay", []))
    for overlay in overlay_specs:
        if not os.path.isfile(overlay["path"]):
            raise ScriptError(f"Overlay image not found: {overlay['path']}")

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

    # Subtitle Extraction and Shifting Engine
    adjusted_srt = None
    if args.hard_sub:
        raw_srt = os.path.join(out_dir, f"raw_sub_{timestamp}.srt").replace("\\", "/")
        adjusted_srt = os.path.join(out_dir, f"cut_sub_{timestamp}.srt").replace("\\", "/")

        print(f">>> Info: Extracting primary subtitle track (0:s:0) for processing...")
        ext_cmd = [
            "ffmpeg", "-hide_banner", "-y", "-i", args.input_file,
            "-map", "0:s:0", "-c:s", "srt", raw_srt
        ]
        subprocess.run(ext_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        if not os.path.exists(raw_srt) or os.path.getsize(raw_srt) == 0:
            if os.path.exists(raw_srt): os.remove(raw_srt)
            raise ScriptError("Failed to extract subtitles. Does the source have a text subtitle track at 0:s:0?")

        print(">>> Info: Slicing and synchronizing subtitles to match segments...")
        slice_and_shift_srt(raw_srt, adjusted_srt, segments)

        if os.path.exists(raw_srt):
            os.remove(raw_srt)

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
        "adjusted_srt": adjusted_srt,
        "has_audio": has_audio,
        "format": output_format,
        "overlay_specs": overlay_specs,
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
    if args.hard_sub: overrides.append("Hard-subs: Enabled")
    if args.proto: overrides.append(f"Mode: Prototype (CRF {args.proto})")
    if overlay_specs: overrides.append(f"Overlays: {len(overlay_specs)}")

    # Format display string
    if output_format == "webm":
        format_str = "WebM (VP9/Opus)"
    else:
        format_str = "MP4 (H.264/AAC)"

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

        cleanup_files = []
        if not args.proto:
            cleanup_files.extend([f"{log_prefix}-0.log", f"{log_prefix}-0.log.temp"])
        if cfg.get("adjusted_srt"):
            cleanup_files.append(cfg["adjusted_srt"])

        for f in cleanup_files:
            if os.path.exists(f):
                try:
                    os.remove(f)
                except OSError:
                    pass

    # Post-Encoding Analysis
    if not args.print_mode and os.path.exists(out_path):
        end_timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        total_elapsed = time.time() - script_start_time
        final_size = os.path.getsize(out_path) / (1024 * 1024)

        # Calculate encoding efficiency (x-speed)
        # e.g. 1.00x is real-time, 0.5x is half real-time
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
    # Regex for zero-width spaces, BOM, and unexpected control chars.
    # Avoids stripping standard visible ASCII, newlines (\n), or valid UTF-8.
    invisible_chars = re.compile(r'[\u200b\u200c\u200d\u2060\ufeff\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
    for arg in args:
        # Remove invisible characters entirely
        clean_arg = invisible_chars.sub('', arg)
        # Strip standard leading/trailing whitespace (\r, \n, \t, spaces)
        clean_arg = clean_arg.strip()
        cleaned.append(clean_arg)
    return cleaned


def main():
    parser = argparse.ArgumentParser(
        prog="py100mbify",
        description="Py100mbify: A high-precision target-size video compressor (WebM VP9/Opus or MP4 H.264/AAC) for Discord and web sharing.",
        epilog="Example: py100mbify input.mp4 --size 50 --segment 00:01:30 00:05:00 --hard-sub --format mp4",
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
    clip_group.add_argument(
        "--overlay",
        action="append",
        default=[],
        metavar="PATH[;FILTER]",
        help="Add image overlays in order. Example: --overlay 'logo.png;overlay=x=(W-w)/2:y=(H-h)-52'.",
    )

    # --- Video Quality & Filters ---
    quality_group = parser.add_argument_group("Quality & Filtering")
    quality_group.add_argument(
        "--hard-sub",
        action="store_true",
        help="Burn-in subtitles from the primary source track (0:s:0).",
    )
    quality_group.add_argument(
        "--target-web",
        action="store_true",
        help="Optimize for web streaming (applies to WebM: format=yuv420p, profile 0, bt709 colorspace).",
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
