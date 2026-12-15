"""Video editing tools built on FFmpeg (no Qt): trim, concat, reframe
(crop/rotate/flip), audio extract, GIF, frame grab, subtitles, color/effects,
stabilize, music, plus Whisper auto-caption.

Each op takes input/output paths + options and an optional progress callback
(0-100). Failures raise RuntimeError carrying the tail of FFmpeg's stderr, so
the GUI can show the real reason instead of a bare exit code.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Callable, Optional

import app_paths
from video_compressor import (
    _STARTUPINFO,
    _escape_filter_path,
    find_ffmpeg,
    probe_video,
)

ProgressCb = Optional[Callable[[float], None]]


def parse_time(text: str) -> float:
    """'90', '1:30', '01:02:03.5' -> seconds."""
    text = text.strip()
    if not text:
        raise ValueError("Waktu kosong.")
    parts = text.split(":")
    if len(parts) > 3:
        raise ValueError(f"Format waktu salah: {text}")
    secs = 0.0
    for p in parts:
        secs = secs * 60 + float(p)
    return secs


def format_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


def run_ffmpeg(cmd: list[str], duration_sec: float = 0.0, progress_cb: ProgressCb = None) -> None:
    cmd = list(cmd[:1]) + ["-hide_banner", "-nostdin", "-progress", "pipe:1", "-nostats"] + list(cmd[1:])
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True, startupinfo=_STARTUPINFO)
        try:
            for line in proc.stdout:
                m = re.match(r"out_time_ms=(\d+)", line.strip())
                if m and duration_sec > 0 and progress_cb:
                    progress_cb(min(99.0, int(m.group(1)) / 1_000_000 / duration_sec * 100))
        finally:
            proc.wait()
        if proc.returncode != 0:
            err.seek(0)
            lines = err.read().decode("utf-8", "replace").strip().splitlines()
            # Prefer the lines that actually say what went wrong; the raw
            # tail is often just stream metadata.
            keys = ("error", "invalid", "unable", "no such", "failed", "cannot", "unrecognized", "not found")
            picked = [l.strip() for l in lines if any(k in l.lower() for k in keys)][-4:] or [l.strip() for l in lines[-4:]]
            raise RuntimeError(f"FFmpeg gagal (kode {proc.returncode}): " + " | ".join(picked))
    if progress_cb:
        progress_cb(100.0)


def _ensure_out(path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)


_V_ENC = ["-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p"]
_A_ENC = ["-c:a", "aac", "-b:a", "160k"]


# ------------------------------------------------------------------- trim

def trim(inp: str, out: str, start: float, end: float, fast_copy: bool = False, progress_cb: ProgressCb = None) -> None:
    info = probe_video(inp)
    end = min(end, info.duration_sec) if end > 0 else info.duration_sec
    if end <= start:
        raise ValueError("Waktu akhir harus lebih besar dari waktu mulai.")
    _ensure_out(out)
    ff = find_ffmpeg()
    if fast_copy:
        # Stream copy is instant but cuts on the nearest keyframe, so the
        # start can be off by a second or two — offered as an explicit opt-in.
        cmd = [ff, "-y", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", inp, "-c", "copy", out]
    else:
        cmd = [ff, "-y", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", inp, *_V_ENC, *_A_ENC, out]
    run_ffmpeg(cmd, end - start, progress_cb)


# ----------------------------------------------------------------- concat

def concat(inputs: list[str], out: str, progress_cb: ProgressCb = None) -> bool:
    """Joins clips, normalizing each to the first clip's size and 30fps.
    Returns True if audio was kept (only when every clip has audio)."""
    if len(inputs) < 2:
        raise ValueError("Minimal 2 klip untuk digabung.")
    infos = [probe_video(p) for p in inputs]
    w, h = infos[0].width - infos[0].width % 2, infos[0].height - infos[0].height % 2
    keep_audio = all(i.has_audio for i in infos)
    parts, labels = [], ""
    for i in range(len(inputs)):
        parts.append(
            f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p[v{i}]"
        )
        labels += f"[v{i}]"
        if keep_audio:
            parts.append(f"[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]")
            labels += f"[a{i}]"
    graph = ";".join(parts) + f";{labels}concat=n={len(inputs)}:v=1:a={1 if keep_audio else 0}[v]" + ("[a]" if keep_audio else "")
    cmd = [find_ffmpeg(), "-y"]
    for p in inputs:
        cmd += ["-i", p]
    cmd += ["-filter_complex", graph, "-map", "[v]"]
    if keep_audio:
        cmd += ["-map", "[a]"]
    cmd += [*_V_ENC, *(_A_ENC if keep_audio else []), out]
    _ensure_out(out)
    run_ffmpeg(cmd, sum(i.duration_sec for i in infos), progress_cb)
    return keep_audio


# --------------------------------------------------------------- reframe

ASPECTS = {"Asli": None, "9:16 (Reels/Story)": (9, 16), "1:1 (Persegi)": (1, 1), "4:5 (Feed)": (4, 5), "16:9 (Lebar)": (16, 9)}


def reframe(inp: str, out: str, aspect: Optional[tuple[int, int]] = None, rotate: int = 0,
            flip_h: bool = False, flip_v: bool = False, progress_cb: ProgressCb = None) -> None:
    info = probe_video(inp)
    vf = []
    if rotate % 360 == 90:
        vf.append("transpose=1")
    elif rotate % 360 == 180:
        vf.append("transpose=1,transpose=1")
    elif rotate % 360 == 270:
        vf.append("transpose=2")
    if flip_h:
        vf.append("hflip")
    if flip_v:
        vf.append("vflip")
    if aspect:
        aw, ah = aspect
        # Center crop to the target ratio; trunc(.../2)*2 keeps even dims.
        vf.append(f"crop='trunc(if(gt(iw/ih,{aw}/{ah}),ih*{aw}/{ah},iw)/2)*2':'trunc(if(gt(iw/ih,{aw}/{ah}),ih,iw*{ah}/{aw})/2)*2'")
    if not vf:
        raise ValueError("Pilih minimal satu perubahan (rasio, putar, atau flip).")
    _ensure_out(out)
    cmd = [find_ffmpeg(), "-y", "-i", inp, "-vf", ",".join(vf), *_V_ENC, *_A_ENC, out]
    run_ffmpeg(cmd, info.duration_sec, progress_cb)


# ---------------------------------------------------------------- audio

AUDIO_FORMATS = {"MP3": ("libmp3lame", ["-q:a", "2"], ".mp3"), "AAC (M4A)": ("aac", ["-b:a", "192k"], ".m4a"),
                 "WAV": ("pcm_s16le", [], ".wav")}


def extract_audio(inp: str, out: str, fmt: str = "MP3", progress_cb: ProgressCb = None) -> None:
    info = probe_video(inp)
    if not info.has_audio:
        raise ValueError("Video ini tidak punya audio.")
    codec, extra, _ext = AUDIO_FORMATS[fmt]
    _ensure_out(out)
    run_ffmpeg([find_ffmpeg(), "-y", "-i", inp, "-vn", "-c:a", codec, *extra, out], info.duration_sec, progress_cb)


def add_music(video: str, music: str, out: str, mode: str = "mix", music_volume: float = 0.35,
              progress_cb: ProgressCb = None) -> None:
    """mode: 'replace' (drop original audio) or 'mix' (blend under it)."""
    info = probe_video(video)
    _ensure_out(out)
    ff = find_ffmpeg()
    if mode == "replace" or not info.has_audio:
        cmd = [ff, "-y", "-i", video, "-i", music, "-map", "0:v", "-map", "1:a", "-c:v", "copy",
               "-af", f"volume={music_volume * 2:.2f}", *_A_ENC, "-shortest", out]
    else:
        graph = f"[1:a]volume={music_volume:.2f}[m];[0:a][m]amix=inputs=2:duration=first:dropout_transition=2[a]"
        cmd = [ff, "-y", "-i", video, "-i", music, "-filter_complex", graph, "-map", "0:v", "-map", "[a]",
               "-c:v", "copy", *_A_ENC, "-shortest", out]
    run_ffmpeg(cmd, info.duration_sec, progress_cb)


# -------------------------------------------------------------- gif/frame

def to_gif(inp: str, out: str, start: float = 0.0, duration: float = 5.0, fps: int = 12, width: int = 480,
           progress_cb: ProgressCb = None) -> None:
    _ensure_out(out)
    graph = f"fps={fps},scale={width}:-1:flags=lanczos,split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer"
    cmd = [find_ffmpeg(), "-y", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", inp, "-filter_complex", graph,
           "-loop", "0", out]
    run_ffmpeg(cmd, duration, progress_cb)


def grab_frame(inp: str, out: str, at: float = 0.0) -> None:
    _ensure_out(out)
    if os.path.exists(out):
        os.remove(out)
    run_ffmpeg([find_ffmpeg(), "-y", "-ss", f"{at:.3f}", "-i", inp, "-frames:v", "1", "-q:v", "2", out])
    if not os.path.isfile(out):
        raise RuntimeError("Gagal mengambil frame (waktu di luar durasi video?).")


# ------------------------------------------------------------- subtitles

def _safe_temp_copy(src: str, suffix: str) -> str:
    """User paths can hold apostrophes/colons/brackets that cannot be escaped
    reliably across FFmpeg's two filtergraph parsing levels, so filters only
    ever see a plain temp-file name."""
    import shutil
    dst = os.path.join(tempfile.gettempdir(), f"rs_{os.getpid()}_{os.urandom(3).hex()}{suffix}")
    shutil.copyfile(src, dst)
    return dst


def burn_subtitles(inp: str, srt: str, out: str, font_size: int = 22, progress_cb: ProgressCb = None) -> None:
    info = probe_video(inp)
    _ensure_out(out)
    safe_srt = _safe_temp_copy(srt, ".srt")
    try:
        _burn(inp, safe_srt, out, font_size, info.duration_sec, progress_cb)
    finally:
        if os.path.exists(safe_srt):
            os.remove(safe_srt)


def _burn(inp: str, srt: str, out: str, font_size: int, duration: float, progress_cb: ProgressCb) -> None:
    fonts_dir = _escape_filter_path(os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts"))
    # fontsdir + an explicit FontName: this FFmpeg build ships a fontconfig
    # with no config file, so relying on font auto-discovery can crash it.
    vf = (f"subtitles='{_escape_filter_path(srt)}':fontsdir='{fonts_dir}':"
          f"force_style='FontName=Arial,FontSize={font_size},Outline=2,Shadow=0,MarginV=28'")
    run_ffmpeg([find_ffmpeg(), "-y", "-i", inp, "-vf", vf, *_V_ENC, *_A_ENC, out], duration, progress_cb)


# ----------------------------------------------------------- color/effects

@dataclass
class VideoEffects:
    brightness: int = 0      # -100..100
    contrast: int = 0        # -100..100
    saturation: int = 0      # -100..100
    gamma: int = 0           # -100..100
    sharpen: int = 0         # 0..100
    denoise: int = 0         # 0..100
    vignette: bool = False
    grayscale: bool = False
    fade_in: float = 0.0     # seconds
    fade_out: float = 0.0    # seconds
    reverse: bool = False

    def is_identity(self) -> bool:
        return self == VideoEffects()


def apply_effects(inp: str, out: str, fx: VideoEffects, progress_cb: ProgressCb = None) -> None:
    if fx.is_identity():
        raise ValueError("Atur minimal satu efek.")
    info = probe_video(inp)
    if fx.reverse and info.duration_sec > 120:
        raise ValueError("Balik arah hanya untuk klip <= 2 menit (butuh banyak memori).")
    vf, af = [], []
    if fx.denoise:
        s = fx.denoise / 100 * 8
        vf.append(f"hqdn3d={s:.1f}:{s:.1f}:{s * 1.5:.1f}:{s * 1.5:.1f}")
    if any((fx.brightness, fx.contrast, fx.saturation, fx.gamma)):
        vf.append(f"eq=brightness={fx.brightness / 250:.3f}:contrast={1 + fx.contrast / 100:.3f}:"
                  f"saturation={max(0.0, 1 + fx.saturation / 100):.3f}:gamma={2 ** (fx.gamma / 60):.3f}")
    if fx.grayscale:
        vf.append("hue=s=0")
    if fx.sharpen:
        vf.append(f"unsharp=5:5:{fx.sharpen / 50:.2f}:5:5:0")
    if fx.vignette:
        vf.append("vignette=PI/4")
    if fx.reverse:
        vf.append("reverse")
        af.append("areverse")
    dur = info.duration_sec
    if fx.fade_in > 0:
        vf.append(f"fade=t=in:st=0:d={fx.fade_in:.2f}")
        af.append(f"afade=t=in:st=0:d={fx.fade_in:.2f}")
    if fx.fade_out > 0:
        st = max(0.0, dur - fx.fade_out)
        vf.append(f"fade=t=out:st={st:.2f}:d={fx.fade_out:.2f}")
        af.append(f"afade=t=out:st={st:.2f}:d={fx.fade_out:.2f}")
    _ensure_out(out)
    cmd = [find_ffmpeg(), "-y", "-i", inp, "-vf", ",".join(vf), *_V_ENC]
    if info.has_audio:
        cmd += ["-af", ",".join(af), *_A_ENC] if af else ["-c:a", "copy"]
    cmd += [out]
    run_ffmpeg(cmd, dur, progress_cb)


def stabilize(inp: str, out: str, strength: int = 10, progress_cb: ProgressCb = None) -> None:
    """Two-pass vidstab: analyze camera shake, then smooth it out."""
    info = probe_video(inp)
    _ensure_out(out)
    trf = os.path.join(tempfile.gettempdir(), f"rs_stab_{os.getpid()}.trf")
    ff = find_ffmpeg()
    try:
        run_ffmpeg([ff, "-y", "-i", inp, "-vf", f"vidstabdetect=shakiness={max(1, min(10, strength))}:result='{_escape_filter_path(trf)}'",
                    "-f", "null", "-"], info.duration_sec, (lambda p: progress_cb(p / 2)) if progress_cb else None)
        run_ffmpeg([ff, "-y", "-i", inp, "-vf",
                    f"vidstabtransform=input='{_escape_filter_path(trf)}':smoothing={strength * 3}:zoom=2",
                    *_V_ENC, *_A_ENC, out], info.duration_sec,
                   (lambda p: progress_cb(50 + p / 2)) if progress_cb else None)
    finally:
        if os.path.exists(trf):
            os.remove(trf)


# ------------------------------------------------------------ auto caption

WHISPER_MODELS = {"Cepat (tiny, ~75 MB)": "tiny", "Seimbang (base, ~145 MB)": "base", "Akurat (small, ~480 MB)": "small"}


def _srt_time(t: float) -> str:
    ms = round(t * 1000)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def auto_caption(inp: str, srt_out: str, model_size: str = "base", language: Optional[str] = "id",
                 progress_cb: ProgressCb = None) -> int:
    """Transcribes speech to an SRT file offline with faster-whisper. The
    model is downloaded once (first use) into the per-user data folder.
    Returns the number of caption segments."""
    import numpy as np

    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    from faster_whisper import WhisperModel

    info = probe_video(inp)
    if not info.has_audio:
        raise ValueError("Video ini tidak punya audio untuk ditranskrip.")
    # Decode with our own FFmpeg (16 kHz mono float32) instead of letting
    # faster-whisper decode through PyAV — newer PyAV releases broke that path.
    proc = subprocess.run(
        [find_ffmpeg(), "-nostdin", "-i", inp, "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
        capture_output=True, startupinfo=_STARTUPINFO,
    )
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
        raise RuntimeError("Gagal membaca audio video: " + " | ".join(tail))
    raw = proc.stdout
    audio = np.frombuffer(raw, dtype=np.float32)
    model = WhisperModel(model_size, device="cpu", compute_type="int8",
                         download_root=os.path.join(app_paths.user_data_dir(), "whisper"))
    segments, _info = model.transcribe(audio, language=language or None, vad_filter=True, beam_size=1)
    _ensure_out(srt_out)
    n = 0
    with open(srt_out, "w", encoding="utf-8") as f:
        for seg in segments:
            n += 1
            f.write(f"{n}\n{_srt_time(seg.start)} --> {_srt_time(seg.end)}\n{seg.text.strip()}\n\n")
            if progress_cb and info.duration_sec > 0:
                progress_cb(min(99.0, seg.end / info.duration_sec * 100))
    if progress_cb:
        progress_cb(100.0)
    return n
