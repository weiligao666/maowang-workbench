"""Stage 1: Video and audio stream inspection via ffprobe."""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

import cv2


@dataclass
class VideoMeta:
    """Normalized metadata for an input video file."""

    path: str
    width: int
    height: int
    r_frame_rate: str
    fps: float
    nb_frames: int
    duration: float
    pix_fmt: str
    color_range: str
    color_space: str
    color_transfer: str
    color_primaries: str
    has_audio: bool
    audio_codec: str
    audio_sample_rate: int
    size_bytes: int

    def to_dict(self) -> dict:
        return asdict(self)


def _parse_rate(rate_str: str) -> float:
    """Parse an ffprobe rational string like '30000/1001' into float."""
    if not rate_str or rate_str == "0/0":
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        den_f = float(den)
        return float(num) / den_f if den_f else 0.0
    return float(rate_str)


def probe_video(video_path: str | Path, ffprobe_exe: str = "ffprobe") -> VideoMeta:
    """Inspect video/audio streams using ffprobe with OpenCV fallback for frame count."""
    p = Path(video_path)
    if not p.is_file():
        raise FileNotFoundError(f"Input video not found: {p}")

    cmd = [
        ffprobe_exe,
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(p),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {p}:\n{res.stderr}")

    data = json.loads(res.stdout or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if vstream is None:
        raise RuntimeError(f"No video stream found in {p}")
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    r_rate = vstream.get("r_frame_rate") or vstream.get("avg_frame_rate") or "30/1"
    fps = _parse_rate(r_rate) or _parse_rate(vstream.get("avg_frame_rate", "")) or 30.0

    nb_frames_raw = vstream.get("nb_frames")
    if nb_frames_raw and str(nb_frames_raw).isdigit():
        nb_frames = int(nb_frames_raw)
    else:
        cap = cv2.VideoCapture(str(p))
        nb_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        cap.release()

    duration = float(vstream.get("duration") or fmt.get("duration") or (nb_frames / fps if fps else 0.0))

    return VideoMeta(
        path=str(p),
        width=int(vstream["width"]),
        height=int(vstream["height"]),
        r_frame_rate=r_rate,
        fps=fps,
        nb_frames=nb_frames,
        duration=duration,
        pix_fmt=vstream.get("pix_fmt") or "yuv420p",
        color_range=vstream.get("color_range") or "",
        color_space=vstream.get("color_space") or "",
        color_transfer=vstream.get("color_transfer") or "",
        color_primaries=vstream.get("color_primaries") or "",
        has_audio=astream is not None,
        audio_codec=(astream or {}).get("codec_name") or "",
        audio_sample_rate=int((astream or {}).get("sample_rate") or 0),
        size_bytes=p.stat().st_size,
    )
