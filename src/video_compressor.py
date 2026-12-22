"""Core video compression logic. Mirrors compressor.py's shape (pure Python,
no Qt) but the actual encode is delegated to an external FFmpeg binary via
subprocess, since Pillow cannot encode video.

Design notes:
- FFmpeg is NOT bundled with this app yet (see find_ffmpeg()). During dev it
  is picked up from PATH. Before building the .exe, ffmpeg.exe/ffprobe.exe
  should be dropped into an `ffmpeg/` folder next to the app and bundled via
  PyInstaller --add-binary, so end users don't need FFmpeg installed.
- Quality is exposed as a 1-100 slider for UI consistency with the photo tab,
  internally mapped to each codec's CRF scale (lower CRF = higher quality).
  This mirrors RECOMMENDED_QUALITY's spirit even though CRF has no universal
  "sweet spot" the way JPEG quality does.
- FPS is preserved by default — capping fps is an explicit opt-in resize-like
  control, not automatic, since dropping fps is a motion/smoothness trade-off
  distinct from the size/quality trade-off CRF already controls.
- "Target file size" mode computes a target video bitrate from
  target_kb/duration (reserving a fixed audio bitrate) and does a real
  FFmpeg 2-pass encode for accuracy — CRF alone can't hit a size target.
- There is no live re-encode preview like the photo tab's estimate panel:
  video encodes take seconds-to-minutes, so re-running on every slider tick
  is impractical. The video tab shows real (ffprobe) source info instead.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile

import app_paths
import watermark
from app_paths import batch_output_name, render_name
from dataclasses import dataclass
from typing import Callable, Optional

SUPPORTED_INPUT_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"}

# label -> (container ext, video codec, ffmpeg encoder, crf range as (best, worst))
OUTPUT_PROFILES: dict[str, dict] = {
    "MP4 (H.264 — paling kompatibel)": {
        "ext": ".mp4", "vcodec": "libx264", "crf_best": 18, "crf_worst": 32, "extra": ["-pix_fmt", "yuv420p"],
    },
    "MP4 (H.265/HEVC — lebih hemat ukuran)": {
        "ext": ".mp4", "vcodec": "libx265", "crf_best": 20, "crf_worst": 34, "extra": ["-pix_fmt", "yuv420p", "-tag:v", "hvc1"],
    },
    "WEBM (VP9)": {
        "ext": ".webm", "vcodec": "libvpx-vp9", "crf_best": 22, "crf_worst": 40, "extra": ["-b:v", "0"],
    },
}
OUTPUT_FORMATS = list(OUTPUT_PROFILES.keys())
AUDIO_BITRATE_KBPS = 128

# Instagram upload targets: IG re-encodes everything to (at most) 1080px on
# the long side anyway, so pre-scaling to these dims + a sane CRF loses
# essentially nothing visually while cutting the upload size drastically —
# label -> (width, height, recommended_fps or None to keep source fps).
IG_PRESETS: dict[str, tuple[int, int, Optional[int]]] = {
    "Instagram — Feed Persegi 1:1 (1080x1080)": (1080, 1080, None),
    "Instagram — Feed Portrait 4:5 (1080x1350)": (1080, 1350, None),
    "Instagram — Reels / Story 9:16 (1080x1920)": (1080, 1920, None),
    "Instagram — Reels 9:16, 30fps (hemat ekstra)": (1080, 1920, 30),
}
IG_PRESET_QUALITY = 78  # -> CRF ~21 on H.264, a safe sharp-but-small default

# Startupinfo to keep the console window from flashing on Windows when we
# spawn ffmpeg/ffprobe from a GUI app with no console of its own.
_STARTUPINFO = None
if os.name == "nt":
    _STARTUPINFO = subprocess.STARTUPINFO()
    _STARTUPINFO.dwFlags |= subprocess.STARTF_USESHOWWINDOW


class FfmpegNotFoundError(RuntimeError):
    pass


def _bundled_dir() -> str:
    # Works from source (project/ffmpeg) and frozen (<bundle>/ffmpeg).
    return app_paths.resource_path("ffmpeg")


def find_ffmpeg() -> str:
    bundled = os.path.join(_bundled_dir(), "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if os.path.isfile(bundled):
        return bundled
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise FfmpegNotFoundError(
        "FFmpeg tidak ditemukan. Install FFmpeg (winget install Gyan.FFmpeg) atau "
        "taruh ffmpeg.exe di folder 'ffmpeg' di sebelah aplikasi ini."
    )


def find_ffprobe() -> str:
    bundled = os.path.join(_bundled_dir(), "ffprobe.exe" if os.name == "nt" else "ffprobe")
    if os.path.isfile(bundled):
        return bundled
    found = shutil.which("ffprobe")
    if found:
        return found
    raise FfmpegNotFoundError(
        "FFprobe tidak ditemukan (biasanya satu paket dengan FFmpeg). Install FFmpeg "
        "(winget install Gyan.FFmpeg) atau taruh ffprobe.exe di folder 'ffmpeg'."
    )


@dataclass
class VideoInfo:
    duration_sec: float
    width: int
    height: int
    fps: float
    bitrate_kbps: float
    vcodec: str
    has_audio: bool
    size_bytes: int


def probe_video(path: str) -> VideoInfo:
    ffprobe = find_ffprobe()
    cmd = [
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", path,
    ]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, startupinfo=_STARTUPINFO, check=True,
    )
    data = json.loads(proc.stdout)

    fmt = data.get("format", {})
    streams = data.get("streams", [])
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if vstream is None:
        raise ValueError("Tidak ada video stream di file ini.")

    duration = float(fmt.get("duration") or vstream.get("duration") or 0)

    fps = 0.0
    rate = vstream.get("avg_frame_rate") or vstream.get("r_frame_rate") or "0/1"
    if "/" in rate:
        num, den = rate.split("/")
        den = float(den)
        fps = float(num) / den if den else 0.0

    bitrate = fmt.get("bit_rate") or vstream.get("bit_rate")
    bitrate_kbps = float(bitrate) / 1000 if bitrate else 0.0

    return VideoInfo(
        duration_sec=duration,
        width=int(vstream.get("width") or 0),
        height=int(vstream.get("height") or 0),
        fps=fps,
        bitrate_kbps=bitrate_kbps,
        vcodec=vstream.get("codec_name", "?"),
        has_audio=astream is not None,
        size_bytes=int(fmt.get("size") or (os.path.getsize(path) if os.path.exists(path) else 0)),
    )


@dataclass
class VideoCompressOptions:
    output_format: str = OUTPUT_FORMATS[0]
    mode: str = "quality"            # "quality" | "target_size"
    quality: int = 80                # 1-100, mapped to CRF per codec
    target_kb: int = 5000
    resize_mode: str = "none"        # "none" | "max_dimension" | "percent" | "preset"
    max_dimension: int = 1920
    scale_percent: int = 100
    preset_size: Optional[tuple[int, int]] = None  # (width, height) when resize_mode == "preset"
    fps_limit: int = 0               # 0 = keep source fps, else cap to this value
    speed: float = 1.0               # playback speed multiplier: 2.0=2x faster, 0.5=half speed
    mute: bool = False               # True = drop audio entirely, False = keep original (re-encoded AAC)
    strip_metadata: bool = True
    watermark_enabled: bool = False
    watermark_type: str = "text"     # "text" | "image"
    watermark_text: str = ""
    watermark_image_path: str = ""
    watermark_position: str = watermark.DEFAULT_POSITION
    watermark_opacity: int = 70      # 0-100
    watermark_scale: int = 20        # image watermark width, % of video width
    watermark_font_size: int = 36    # text watermark, px
    watermark_margin: int = 24       # px from the chosen edge(s)
    # Same idea as photos: if nothing visible changes (same container, no
    # resize/FPS/speed/mute/watermark) and the result is bigger, keep a copy
    # of the original instead of a bigger "compressed" video.
    keep_original_if_larger: bool = True


@dataclass
class VideoCompressResult:
    input_path: str
    output_path: str
    original_bytes: int
    output_bytes: int
    crf_or_bitrate: str
    error: Optional[str] = None
    kept_original: bool = False

    @property
    def saved_percent(self) -> float:
        if self.original_bytes == 0:
            return 0.0
        return (1 - self.output_bytes / self.original_bytes) * 100


def quality_to_crf(quality: int, profile: dict) -> int:
    quality = max(1, min(100, quality))
    best, worst = profile["crf_best"], profile["crf_worst"]
    return round(worst - (quality / 100) * (worst - best))


def _scale_filter(opts: VideoCompressOptions, info: VideoInfo) -> Optional[str]:
    if opts.resize_mode == "max_dimension" and opts.max_dimension > 0:
        if max(info.width, info.height) <= opts.max_dimension:
            return None
        # Scale so the longest side matches max_dimension, keep aspect, force
        # even dimensions (required by yuv420p-based encoders).
        if info.width >= info.height:
            return f"scale={opts.max_dimension}:-2"
        return f"scale=-2:{opts.max_dimension}"
    if opts.resize_mode == "percent" and opts.scale_percent != 100:
        pct = max(1, opts.scale_percent) / 100
        # max(2, ...) floors tiny sources at an extreme low percent to a
        # still-even, still-positive size instead of ffmpeg rejecting a
        # computed scale=0:0 outright.
        return f"scale=max(2\\,trunc(iw*{pct}/2)*2):max(2\\,trunc(ih*{pct}/2)*2)"
    if opts.resize_mode == "preset" and opts.preset_size:
        # Scale to cover the target box, then center-crop to it exactly —
        # same "cover crop" approach as the photo tab's social presets, so a
        # 16:9 recording doesn't get squashed into a 9:16 box.
        w, h = opts.preset_size
        return f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"
    return None


def _effective_video_size(opts: VideoCompressOptions, info: VideoInfo) -> tuple[int, int]:
    """The video's own output width/height AFTER our resize filter, computed
    in Python from opts (mirrors _scale_filter's math) rather than read back
    from the ffmpeg filter graph — used to size an image watermark as a %
    of the video's REAL output width, not its pre-resize source width."""
    w, h = info.width, info.height
    if opts.resize_mode == "max_dimension" and opts.max_dimension > 0 and max(w, h) > opts.max_dimension:
        scale = opts.max_dimension / max(w, h)
        w, h = max(2, round(w * scale)), max(2, round(h * scale))
    elif opts.resize_mode == "percent" and opts.scale_percent != 100:
        pct = max(1, opts.scale_percent) / 100
        w, h = max(2, round(w * pct)), max(2, round(h * pct))
    elif opts.resize_mode == "preset" and opts.preset_size:
        w, h = opts.preset_size
    return max(2, w), max(2, h)


def _video_filters(opts: VideoCompressOptions, info: VideoInfo) -> list[str]:
    filters = []
    scale = _scale_filter(opts, info)
    if scale:
        filters.append(scale)
    speed = opts.speed if opts.speed and opts.speed > 0 else 1.0
    if speed != 1.0:
        filters.append(f"setpts={1 / speed:.6f}*PTS")
    # fps_limit is compared against the SPEED-SCALED output fps, not the
    # source fps — setpts already changes the effective frame rate (2x speed
    # doubles it), so comparing against the unscaled source fps would let a
    # cap that should apply silently be skipped.
    effective_fps = info.fps * speed
    if opts.fps_limit and opts.fps_limit > 0 and opts.fps_limit < effective_fps:
        filters.append(f"fps={opts.fps_limit}")
    if opts.watermark_enabled and opts.watermark_type == "text" and opts.watermark_text:
        filters.append(_drawtext_filter(opts))
    return filters


def _escape_drawtext(text: str) -> str:
    # ffmpeg drawtext text= needs backslash/colon/single-quote escaped.
    return text.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _escape_filter_path(path: str) -> str:
    # ffmpeg filter option values split on ':' and escape via '\' — a raw
    # Windows path's drive-letter colon and backslashes both need it.
    # Forward slashes work fine on Windows and sidestep the backslash half.
    # Callers must not pass paths containing an apostrophe — see
    # video_tools._safe_temp_copy, which hands filters a plain temp name.
    return path.replace("\\", "/").replace(":", "\\:")


_FONT_CANDIDATES = ("arial.ttf", "segoeui.ttf", "calibri.ttf", "tahoma.ttf")


def _find_drawtext_font() -> str:
    fonts_dir = os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts")
    for name in _FONT_CANDIDATES:
        candidate = os.path.join(fonts_dir, name)
        if os.path.isfile(candidate):
            return candidate
    raise FfmpegNotFoundError(
        "Tidak menemukan font untuk watermark teks (arial/segoeui/calibri/tahoma "
        f"tidak ada di {fonts_dir}). Coba pilih font lain atau pakai watermark gambar."
    )


def _drawtext_filter(opts: VideoCompressOptions) -> str:
    vertical, horizontal = watermark.POSITIONS.get(opts.watermark_position, watermark.POSITIONS[watermark.DEFAULT_POSITION])
    x_expr, y_expr = watermark.drawtext_xy_expr(vertical, horizontal, opts.watermark_margin)
    opacity = max(0, min(100, opts.watermark_opacity)) / 100
    size = max(8, opts.watermark_font_size)
    text = _escape_drawtext(opts.watermark_text)
    # fontfile= (an explicit TTF path) is used instead of font='Arial'
    # (fontconfig name lookup) — this Windows FFmpeg build has fontconfig
    # compiled in but no fonts.conf installed, so a fontconfig lookup
    # crashes the process outright instead of failing gracefully.
    fontfile = _escape_filter_path(_find_drawtext_font())
    return (
        f"drawtext=text='{text}':fontsize={size}:fontcolor=white@{opacity:.3f}:"
        f"x={x_expr}:y={y_expr}:fontfile='{fontfile}'"
    )


def _build_watermark_filter_complex(opts: VideoCompressOptions, info: VideoInfo, main_filters: list[str]) -> str:
    """Builds the -filter_complex graph for an IMAGE watermark: the main
    video (input 0) runs through its normal filter chain, the watermark
    image (input 1) is scaled to a target pixel width computed in Python
    from the video's own post-resize size (see _effective_video_size) and
    alpha-adjusted for opacity, then composited with `overlay`. Output pad
    is "[outv]".

    Earlier version used ffmpeg's `scale2ref` filter to size the watermark
    relative to the main video dynamically inside the filter graph — on
    this FFmpeg build `main_w`/`main_h` inside scale2ref resolved to the
    watermark's OWN size instead of the reference video's, silently
    producing a tiny/wrong-aspect overlay. Computing the target size in
    Python and using a plain `scale=W:-2` avoids that filter entirely."""
    vertical, horizontal = watermark.POSITIONS.get(opts.watermark_position, watermark.POSITIONS[watermark.DEFAULT_POSITION])
    x_expr, y_expr = watermark.overlay_xy_expr(vertical, horizontal, opts.watermark_margin)
    opacity = max(0, min(100, opts.watermark_opacity)) / 100
    eff_w, _eff_h = _effective_video_size(opts, info)
    target_w = max(2, round(eff_w * max(1, opts.watermark_scale) / 100))
    main_chain = ",".join(main_filters) if main_filters else "null"
    return (
        f"[0:v]{main_chain}[main];"
        f"[1:v]format=rgba,colorchannelmixer=aa={opacity:.3f},scale={target_w}:-2[wmraw];"
        f"[main][wmraw]overlay={x_expr}:{y_expr}[outv]"
    )


def _audio_speed_filter(speed: float) -> Optional[str]:
    """atempo only accepts 0.5-2.0 per instance — chain multiple stages to
    cover speeds outside that range (e.g. 4x = two 2.0 stages)."""
    if not speed or speed <= 0 or speed == 1.0:
        return None
    stages = []
    remaining = speed
    while remaining > 2.0:
        stages.append(2.0)
        remaining /= 2.0
    while remaining < 0.5:
        stages.append(0.5)
        remaining /= 0.5
    stages.append(remaining)
    return ",".join(f"atempo={s:.6f}" for s in stages)


def adjusted_duration(info: VideoInfo, opts: VideoCompressOptions) -> float:
    speed = opts.speed if opts.speed and opts.speed > 0 else 1.0
    return info.duration_sec / speed


def _uses_image_watermark(opts: VideoCompressOptions) -> bool:
    return bool(
        opts.watermark_enabled and opts.watermark_type == "image"
        and opts.watermark_image_path and os.path.isfile(opts.watermark_image_path)
    )


def _base_cmd(input_path: str, opts: VideoCompressOptions, info: VideoInfo, profile: dict) -> tuple[list[str], bool]:
    """Returns (cmd, needs_audio_map). An image watermark needs a second
    -i input and a -filter_complex graph (with an explicit -map "[outv]"
    for the video pad) instead of the normal single-input -vf chain — and
    once any -map is given, ffmpeg stops auto-selecting an audio stream, so
    the caller must then also -map 0:a? explicitly to keep audio."""
    ffmpeg = find_ffmpeg()
    filters = _video_filters(opts, info)

    if _uses_image_watermark(opts):
        graph = _build_watermark_filter_complex(opts, info, filters)
        cmd = [ffmpeg, "-y", "-i", input_path, "-i", opts.watermark_image_path]
        cmd += ["-filter_complex", graph, "-map", "[outv]"]
        cmd += ["-c:v", profile["vcodec"]]
        if opts.strip_metadata:
            cmd += ["-map_metadata", "-1"]
        return cmd, True

    cmd = [ffmpeg, "-y", "-i", input_path]
    if filters:
        cmd += ["-vf", ",".join(filters)]
    cmd += ["-c:v", profile["vcodec"]]
    if opts.strip_metadata:
        cmd += ["-map_metadata", "-1"]
    return cmd, False


def _add_audio_args(cmd: list[str], info: VideoInfo, opts: VideoCompressOptions, needs_audio_map: bool) -> None:
    audio_out = _audio_args(info, opts)
    if needs_audio_map and audio_out != ["-an"]:
        cmd += ["-map", "0:a?"] + audio_out
    else:
        cmd += audio_out


def _audio_args(info: VideoInfo, opts: VideoCompressOptions) -> list[str]:
    if opts.mute or not info.has_audio:
        return ["-an"]
    # WebM only carries Opus/Vorbis audio: AAC there made every WebM export
    # of a video with sound fail ("FFmpeg gagal (kode 234)").
    profile = OUTPUT_PROFILES.get(opts.output_format, {})
    codec = "libopus" if profile.get("ext") == ".webm" else "aac"
    args = ["-c:a", codec, "-b:a", f"{AUDIO_BITRATE_KBPS}k"]
    af = _audio_speed_filter(opts.speed)
    if af:
        args += ["-af", af]
    return args


def estimate_quality_size(input_path: str, opts: VideoCompressOptions, info: VideoInfo) -> tuple[int, str]:
    """Fast approximate output size for the live estimate panel: real-encodes
    a short sample clip at the actual CRF/settings (fast preset, no audio)
    and extrapolates bytes/sec across the full duration, rather than doing a
    full encode on every slider tick (which would freeze the UI for seconds
    to minutes on real footage). Only meaningful for quality mode — target
    size mode's output size is exactly what the user typed."""
    profile = OUTPUT_PROFILES[opts.output_format]
    crf = quality_to_crf(opts.quality, profile)

    # Clamp to the shorter of "2s" and the source's own duration first, so a
    # sub-2s clip doesn't get a sample window longer than the whole source.
    sample_sec = max(0.1, min(2.0, info.duration_sec))
    start = max(0.0, info.duration_sec * 0.3 - sample_sec / 2)

    fd, tmp_path = tempfile.mkstemp(suffix=profile["ext"])
    os.close(fd)
    try:
        ffmpeg = find_ffmpeg()
        # -ss/-t both BEFORE -i: unambiguous input-side seek/duration, so the
        # sample window is exactly sample_sec of SOURCE time regardless of
        # any setpts speed filter applied afterwards — that filter only
        # affects how long the resulting OUTPUT is, not what gets read in.
        cmd = [ffmpeg, "-y", "-ss", f"{start:.2f}", "-t", f"{sample_sec:.2f}", "-i", input_path]
        filters = _video_filters(opts, info)
        if filters:
            cmd += ["-vf", ",".join(filters)]
        cmd += ["-c:v", profile["vcodec"], "-crf", str(crf)]
        cmd += ["-preset", "ultrafast"] if profile["vcodec"] != "libvpx-vp9" else ["-deadline", "realtime", "-cpu-used", "8"]
        cmd += profile["extra"] + ["-an", tmp_path]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        startupinfo=_STARTUPINFO, check=True, timeout=30)

        speed = opts.speed if opts.speed and opts.speed > 0 else 1.0
        out_duration = adjusted_duration(info, opts)
        sample_out_sec = sample_sec / speed  # -ss/-t are on the source timeline; setpts shrinks/grows output
        sample_bytes = os.path.getsize(tmp_path)
        bytes_per_sec = sample_bytes / sample_out_sec
        video_bytes = bytes_per_sec * out_duration
        audio_bytes = 0 if (opts.mute or not info.has_audio) else (AUDIO_BITRATE_KBPS * 1024 / 8) * out_duration
        return round(video_bytes + audio_bytes), f"CRF {crf}"
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


class CompressCancelled(Exception):
    """Raised from a progress callback to stop the running FFmpeg job."""


def _run_with_progress(
    cmd: list[str], duration_sec: float, progress_cb: Optional[Callable[[float], None]],
    progress_range: tuple[float, float] = (0.0, 100.0),
) -> None:
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, startupinfo=_STARTUPINFO,
    )
    lo, hi = progress_range
    try:
        for line in proc.stdout:  # ffmpeg -progress pipe:1 emits key=value lines
            m = re.match(r"out_time_ms=(\d+)", line.strip())
            if m and duration_sec > 0 and progress_cb:
                done_sec = int(m.group(1)) / 1_000_000
                pct = lo + min(1.0, done_sec / duration_sec) * (hi - lo)
                progress_cb(pct)
    except BaseException:
        # Cancelled (or anything else went wrong mid-encode): stop FFmpeg now
        # instead of waiting for it to finish the whole file.
        proc.kill()
        raise
    finally:
        proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg gagal (kode {proc.returncode}).")


def _encode_quality_mode(
    input_path: str, output_path: str, opts: VideoCompressOptions, info: VideoInfo,
    profile: dict, progress_cb: Optional[Callable[[float], None]],
) -> str:
    crf = quality_to_crf(opts.quality, profile)
    cmd, needs_audio_map = _base_cmd(input_path, opts, info, profile)
    cmd += ["-crf", str(crf)]
    if profile["vcodec"] != "libvpx-vp9":
        cmd += ["-preset", "medium"]
    else:
        cmd += ["-deadline", "good", "-cpu-used", "2"]
    cmd += profile["extra"]
    _add_audio_args(cmd, info, opts, needs_audio_map)
    cmd += ["-progress", "pipe:1", "-nostats", output_path]
    _run_with_progress(cmd, adjusted_duration(info, opts), progress_cb)
    return f"CRF {crf}"


def _encode_target_size_mode(
    input_path: str, output_path: str, opts: VideoCompressOptions, info: VideoInfo,
    profile: dict, progress_cb: Optional[Callable[[float], None]],
) -> str:
    # -progress out_time_ms tracks the OUTPUT timeline, which setpts/atempo
    # shrink or stretch relative to the source — use the post-speed duration
    # for both the target bitrate math and progress-percent math below.
    duration = max(0.1, adjusted_duration(info, opts))
    target_bits = max(1, opts.target_kb) * 1024 * 8
    audio_kbps = AUDIO_BITRATE_KBPS if (info.has_audio and not opts.mute) else 0
    video_kbps = max(100, target_bits / duration / 1000 - audio_kbps)

    base, needs_audio_map = _base_cmd(input_path, opts, info, profile)
    devnull = os.devnull
    is_vp9 = profile["vcodec"] == "libvpx-vp9"

    # Explicit -passlogfile next to the output (always writable, since
    # compress_one already os.makedirs'd it) with a random suffix — without
    # this, ffmpeg defaults to "ffmpeg2pass-0.log" in the process's CWD,
    # which can be read-only (e.g. installed under Program Files) and which
    # two concurrent target-size encodes would clobber writing to the same
    # relative path.
    passlog_base = os.path.join(os.path.dirname(output_path), f".fc_2pass_{os.urandom(4).hex()}")

    # Pass 1 (analysis only, no real output) — weighted as the first half of
    # progress; pass 2 (real output) is the second half.
    cmd_pass1 = list(base)
    if is_vp9:
        cmd_pass1 += ["-deadline", "good", "-cpu-used", "4"]
    else:
        cmd_pass1 += ["-preset", "medium"]
    cmd_pass1 += ["-b:v", f"{video_kbps:.0f}k", "-pass", "1", "-passlogfile", passlog_base,
                  "-an", "-f", "webm" if is_vp9 else "mp4", devnull]
    _run_with_progress(cmd_pass1, duration, progress_cb, progress_range=(0, 50))

    cmd_pass2 = list(base)
    if is_vp9:
        cmd_pass2 += ["-deadline", "good", "-cpu-used", "2"]
    else:
        cmd_pass2 += ["-preset", "medium"]
    cmd_pass2 += ["-b:v", f"{video_kbps:.0f}k", "-pass", "2", "-passlogfile", passlog_base]
    _add_audio_args(cmd_pass2, info, opts, needs_audio_map)
    cmd_pass2 += ["-progress", "pipe:1", "-nostats", output_path]
    _run_with_progress(cmd_pass2, duration, progress_cb, progress_range=(50, 100))

    for suffix in ("-0.log", "-0.log.mbtree"):
        try:
            os.remove(passlog_base + suffix)
        except OSError:
            pass

    return f"~{video_kbps:.0f} kbps"


def compress_one(
    input_path: str,
    output_dir: str,
    opts: VideoCompressOptions,
    progress_cb: Optional[Callable[[float], None]] = None,
    overwrite_suffix: str = "_compressed",
    taken: Optional[set] = None,
    out_base: Optional[str] = None,
) -> VideoCompressResult:
    output_path = ""
    try:
        original_bytes = os.path.getsize(input_path)
        info = probe_video(input_path)
        profile = OUTPUT_PROFILES[opts.output_format]

        base = out_base or os.path.splitext(os.path.basename(input_path))[0]
        if out_base:
            overwrite_suffix = ""
        out_name = batch_output_name(base, overwrite_suffix, profile["ext"], taken if taken is not None else set())
        output_path = os.path.join(output_dir, out_name)
        os.makedirs(output_dir, exist_ok=True)

        if opts.mode == "target_size":
            used = _encode_target_size_mode(input_path, output_path, opts, info, profile, progress_cb)
        else:
            used = _encode_quality_mode(input_path, output_path, opts, info, profile, progress_cb)

        output_bytes = os.path.getsize(output_path) if os.path.exists(output_path) else 0
        kept = False
        untouched = (opts.resize_mode == "none" and not opts.fps_limit and abs(opts.speed - 1.0) < 1e-6
                     and not opts.mute and not opts.watermark_enabled)
        if (opts.keep_original_if_larger and untouched and output_bytes >= original_bytes
                and os.path.splitext(input_path)[1].lower() == profile["ext"]):
            if opts.strip_metadata:
                # Stream copy: same picture and sound bit-for-bit, only the
                # metadata (e.g. phone GPS location) dropped.
                root, ext = os.path.splitext(output_path)
                tmp_path = f"{root}.ringkas-tmp{ext}"
                cmd = [find_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", "-i", input_path,
                       "-map", "0", "-c", "copy", "-map_metadata", "-1", "-map_chapters", "-1", tmp_path]
                ok = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    startupinfo=_STARTUPINFO).returncode == 0 and os.path.exists(tmp_path)
                if ok and os.path.getsize(tmp_path) < output_bytes:
                    os.replace(tmp_path, output_path)
                else:
                    ok = False
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
            else:
                import shutil
                shutil.copyfile(input_path, output_path)
                ok = True
            if ok and os.path.exists(output_path):
                output_bytes, kept = os.path.getsize(output_path), True
        return VideoCompressResult(
            input_path=input_path,
            output_path=output_path,
            original_bytes=original_bytes,
            output_bytes=output_bytes,
            crf_or_bitrate=used,
            kept_original=kept,
        )
    except CompressCancelled:
        try:
            if output_path and os.path.exists(output_path):
                os.remove(output_path)  # half-written file is useless
        except (OSError, NameError):
            pass
        return VideoCompressResult(
            input_path=input_path, output_path="",
            original_bytes=os.path.getsize(input_path) if os.path.exists(input_path) else 0,
            output_bytes=0, crf_or_bitrate="-", error="Dibatalkan",
        )
    except Exception as e:  # noqa: BLE001 - surfaced to the user per-file in the UI
        return VideoCompressResult(
            input_path=input_path,
            output_path="",
            original_bytes=os.path.getsize(input_path) if os.path.exists(input_path) else 0,
            output_bytes=0,
            crf_or_bitrate="-",
            error=str(e),
        )


def compress_batch(
    input_paths: list[str],
    output_dir: str,
    opts: VideoCompressOptions,
    file_progress_cb: Optional[Callable[[int, int, float, Optional[VideoCompressResult]], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    name_pattern: str = "",
) -> list[VideoCompressResult]:
    results = []
    total = len(input_paths)
    taken: set = set()
    for i, path in enumerate(input_paths, start=1):
        if should_stop and should_stop():
            break

        def per_file_pct(pct: float, _i=i):
            if should_stop and should_stop():
                raise CompressCancelled()
            if file_progress_cb:
                file_progress_cb(_i, total, pct, None)

        out_base = render_name(name_pattern, os.path.splitext(os.path.basename(path))[0], i, total) \
            if name_pattern.strip() else None
        result = compress_one(path, output_dir, opts, progress_cb=per_file_pct, taken=taken, out_base=out_base)
        results.append(result)
        if file_progress_cb:
            file_progress_cb(i, total, 100.0, result)
    return results
