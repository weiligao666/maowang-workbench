"""Stage 4: Deadlock-free FFmpeg video encoding, audio stream copying and output verification."""

from __future__ import annotations

import collections
import os
import subprocess
import threading
from pathlib import Path
from typing import Any

import numpy as np

from .probe import VideoMeta, probe_video


class FFmpegVideoWriter:
    """Context-managed rawvideo -> H.264/MP4 FFmpeg pipe writer with async stderr draining."""

    def __init__(self, meta: VideoMeta, dst_path: str | Path, cfg: dict[str, Any]) -> None:
        self.meta = meta
        self.dst = Path(dst_path)
        self.dst.parent.mkdir(parents=True, exist_ok=True)
        self.tmp_dst = self.dst.with_name(f".tmp_{self.dst.stem}_{os.getpid()}{self.dst.suffix}")
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self._stderr_lines: collections.deque[str] = collections.deque(maxlen=250)
        self._stderr_thread: threading.Thread | None = None
        self.frames_written = 0

    def _build_cmd(self) -> list[str]:
        ecfg = self.cfg["export"]
        ffmpeg_exe = self.cfg["tools"]["ffmpeg_resolved"]

        cmd = [
            ffmpeg_exe,
            "-y",
            "-loglevel", "warning",
            "-f", "rawvideo",
            "-vcodec", "rawvideo",
            "-pix_fmt", "bgr24",
            "-s", f"{self.meta.width}x{self.meta.height}",
            "-r", self.meta.r_frame_rate or f"{self.meta.fps}",
            "-i", "-",
        ]

        has_audio = self.meta.has_audio
        if has_audio:
            cmd += ["-i", self.meta.path]

        cmd += ["-map", "0:v:0"]
        if has_audio:
            cmd += ["-map", "1:a:0?"]

        cmd += [
            "-c:v", "libx264",
            "-crf", str(ecfg["crf"]),
            "-preset", str(ecfg["preset"]),
            "-pix_fmt", str(ecfg["pix_fmt"]),
        ]

        if ecfg.get("preserve_color", True):
            if self.meta.color_range:
                cmd += ["-color_range", self.meta.color_range]
            if self.meta.color_space:
                cmd += ["-colorspace", self.meta.color_space]
            if self.meta.color_transfer:
                cmd += ["-color_trc", self.meta.color_transfer]
            if self.meta.color_primaries:
                cmd += ["-color_primaries", self.meta.color_primaries]
            if self.meta.color_primaries == "bt709":
                fullrange = "on" if self.meta.color_range == "pc" else "off"
                cmd += ["-x264-params", f"colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange={fullrange}"]

        if has_audio:
            cmd += ["-c:a", "copy" if ecfg.get("audio_copy", True) else "aac"]
        if ecfg.get("faststart", True):
            cmd += ["-movflags", "+faststart"]

        cmd.append(str(self.tmp_dst))
        return cmd

    def _drain_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for raw in iter(self.proc.stderr.readline, b""):
            line = raw.decode("utf-8", errors="replace").rstrip()
            if line:
                self._stderr_lines.append(line)

    def __enter__(self) -> "FFmpegVideoWriter":
        cmd = self._build_cmd()
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()
        return self

    def write(self, frame_bgr: np.ndarray) -> None:
        if self.proc is None or self.proc.stdin is None:
            raise RuntimeError("FFmpegVideoWriter is not opened.")
        if frame_bgr.shape[1] != self.meta.width or frame_bgr.shape[0] != self.meta.height:
            raise ValueError(
                f"Frame shape {frame_bgr.shape[:2]} != expected ({self.meta.height}, {self.meta.width})"
            )
        if not frame_bgr.flags["C_CONTIGUOUS"]:
            frame_bgr = np.ascontiguousarray(frame_bgr)
        try:
            self.proc.stdin.write(frame_bgr.tobytes())
            self.frames_written += 1
        except (BrokenPipeError, OSError) as exc:
            err_tail = self._collect_error()
            self._cleanup_tmp()
            raise RuntimeError(
                f"FFmpeg pipe closed at frame {self.frames_written}: {exc}\n"
                f"FFmpeg stderr:\n{err_tail}"
            ) from exc

    def _close_proc_pipes(self) -> None:
        if self.proc is not None:
            for pipe in (self.proc.stdin, self.proc.stderr):
                if pipe is not None and not pipe.closed:
                    try:
                        pipe.close()
                    except OSError:
                        pass

    def _collect_error(self) -> str:
        if self.proc is not None:
            try:
                if self.proc.stdin and not self.proc.stdin.closed:
                    self.proc.stdin.close()
            except OSError:
                pass
            self.proc.wait()
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=3.0)
        self._close_proc_pipes()
        return "\n".join(self._stderr_lines)

    def _cleanup_tmp(self) -> None:
        try:
            if self.tmp_dst.exists():
                self.tmp_dst.unlink()
        except OSError:
            pass

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if exc_type is not None:
            if self.proc is not None and self.proc.poll() is None:
                try:
                    self.proc.kill()
                except OSError:
                    pass
            self._collect_error()
            self._cleanup_tmp()
            return

        assert self.proc is not None
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.flush()
                self.proc.stdin.close()
        except OSError as exc:
            err_tail = self._collect_error()
            self._cleanup_tmp()
            raise RuntimeError(f"Failed closing FFmpeg stdin: {exc}\n{err_tail}") from exc

        rc = self.proc.wait()
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=5.0)
        self._close_proc_pipes()
        if rc != 0:
            self._cleanup_tmp()
            err_tail = "\n".join(self._stderr_lines)
            raise RuntimeError(f"FFmpeg exited with code {rc}:\n{err_tail}")

        if not self.tmp_dst.is_file() or self.tmp_dst.stat().st_size == 0:
            self._cleanup_tmp()
            raise RuntimeError("FFmpeg finished without creating a valid output file.")

        os.replace(self.tmp_dst, self.dst)


def verify_exported_video(src_meta: VideoMeta, dst_path: str | Path, ffprobe_exe: str) -> VideoMeta:
    """Probe the exported video and verify frame/dimension/audio integrity."""
    out_meta = probe_video(dst_path, ffprobe_exe)
    if out_meta.width != src_meta.width or out_meta.height != src_meta.height:
        raise RuntimeError(
            f"Exported resolution {out_meta.width}x{out_meta.height} != source {src_meta.width}x{src_meta.height}"
        )
    if src_meta.nb_frames > 0 and abs(out_meta.nb_frames - src_meta.nb_frames) > 1:
        raise RuntimeError(
            f"Exported frame count {out_meta.nb_frames} != source {src_meta.nb_frames}"
        )
    if src_meta.has_audio and not out_meta.has_audio:
        raise RuntimeError("Audio stream missing in exported video.")
    return out_meta
