"""Automated quality inspection (true sharpness, stereo L/R, motion, OCR, 3-stage crop) & smart slicing."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .analyzers import (
    check_low_key_tone,
    detect_scene_cuts,
    extract_ocr_variants,
    pick_best_cut_window,
    pick_best_feature_window,
    sample_1hz_features,
)
from .config import BUCKET_ORDER, DURATION_BUCKETS, GLOBAL_AI_EXCLUDE_TERMS, PREVIEW_DIR, ensure_shared_imports
from .rules import CategoryRule

ensure_shared_imports()

from wm_workflow.config import load_config  # noqa: E402
from wm_workflow.detector import analyze_watermark  # noqa: E402
from wm_workflow.probe import VideoMeta, probe_video  # noqa: E402

log = logging.getLogger(__name__)

_OCR_LOCK = threading.Lock()
_OCR_INSTANCE = None
_CHANNEL_RE = re.compile(r"Channel:\s*(\d+)")
_RMS_RE = re.compile(r"RMS level dB:\s*([^\s]+)")
_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9.]+)")


@dataclass
class InspectionReport:
    """Full automated inspection and smart-slice recommendation for one candidate video."""

    qa_passed: bool
    reject_reason: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    duration_sec: float = 0.0
    audio_channels: int = 0
    left_rms_db: float = -120.0
    right_rms_db: float = -120.0
    stereo_ok: bool = False
    sharpness_p25: float = 0.0
    sharpness_p90: float = 0.0
    moving_ratio: float = 0.0
    cut_count: int = 0
    ai_corner_text: str = ""
    crop_box: list[int] | None = None
    has_watermark: bool = False
    wm_corner: str = ""
    wm_box: list[int] | None = None
    wm_route: str = "auto"
    suggested_start: float = 0.0
    suggested_end: float = 0.0
    duration_bucket: str = "10-20s"
    phash: str = ""
    preview_path: str = ""
    warnings: list[str] = field(default_factory=list)

    def to_metrics_dict(self) -> dict[str, Any]:
        return asdict(self)


def _get_ocr():
    global _OCR_INSTANCE
    with _OCR_LOCK:
        if _OCR_INSTANCE is None:
            try:
                import ddddocr

                _OCR_INSTANCE = ddddocr.DdddOcr(show_ad=False)
            except Exception:
                _OCR_INSTANCE = False
        return _OCR_INSTANCE if _OCR_INSTANCE is not False else None


def check_audio_stereo(video_path: Path, meta: VideoMeta, ffmpeg_exe: str) -> tuple[bool, float, float, str]:
    """Measure per-channel RMS levels to detect mono and fake-stereo one-ear tracks."""
    if not meta.has_audio:
        return False, -120.0, -120.0, "缺少音轨（仅声音可视化类目除外）"

    # Fast ffprobe check on exact channel count
    cmd_ch = [
        ffmpeg_exe.replace("ffmpeg.EXE", "ffprobe.EXE").replace("ffmpeg.exe", "ffprobe.exe"),
        "-v",
        "error",
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=channels",
        "-of",
        "default=nk=1:nw=1",
        str(video_path),
    ]
    kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        p_ch = subprocess.run(cmd_ch, capture_output=True, text=True, timeout=15, **kw)
        channels = int((p_ch.stdout or "0").strip() or 0)
    except Exception:
        channels = 2

    if channels == 1:
        return False, -120.0, -120.0, "单声道音频 (1ch，仅单边可闻)"

    cmd = [
        ffmpeg_exe,
        "-t",
        "60",
        "-i",
        str(video_path),
        "-af",
        "astats=metadata=1:reset=0",
        "-f",
        "null",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40, **kw)
    ch_rms: dict[int, float] = {}
    cur_ch: int | None = None
    for line in res.stderr.splitlines():
        mc = _CHANNEL_RE.search(line)
        if mc:
            cur_ch = int(mc.group(1))
            continue
        mr = _RMS_RE.search(line)
        if mr and cur_ch in (1, 2):
            raw_v = mr.group(1).strip().lower()
            try:
                val = -120.0 if "inf" in raw_v else float(raw_v)
            except ValueError:
                val = -120.0
            ch_rms.setdefault(cur_ch, round(val, 1))
            cur_ch = None

    l_db = ch_rms.get(1, -120.0)
    r_db = ch_rms.get(2, -120.0)
    if max(l_db, r_db) < -60.0:
        return False, l_db, r_db, f"音频近似静音 (L={l_db}dB, R={r_db}dB)"
    if (max(l_db, r_db) > -48.0 and min(l_db, r_db) < -62.0) or abs(l_db - r_db) > 16.0:
        return False, l_db, r_db, f"疑似偏耳/单声道废片 (L={l_db}dB, R={r_db}dB)"
    return True, l_db, r_db, ""


def _read_pair_windows(video_path: str, total_frames: int, fps: float, n_windows: int = 8) -> list[tuple[int, np.ndarray, np.ndarray]]:
    """Sample (frame[i], frame[i+step]) pairs across the video timeline using fast grab()."""
    if total_frames < 10:
        return []
    step = max(2, min(8, int(round((fps or 30.0) * 0.16))))
    usable_end = max(step + 1, total_frames - step - 2)
    margin = min(int((fps or 30.0) * 1.5), usable_end // 6)
    targets = np.linspace(margin, max(margin + 1, usable_end - margin), num=n_windows, dtype=int)
    wanted: set[int] = set()
    pairs: list[tuple[int, int]] = []
    for t in targets:
        a = int(t)
        b = min(total_frames - 1, a + step)
        if b > a:
            wanted.add(a)
            wanted.add(b)
            pairs.append((a, b))

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return []
    frames: dict[int, np.ndarray] = {}
    max_idx = max(wanted) if wanted else 0
    idx = 0
    while idx <= max_idx:
        if not cap.grab():
            break
        if idx in wanted:
            ok, img = cap.retrieve()
            if ok and img is not None:
                frames[idx] = img
        idx += 1
    cap.release()
    return [(a, frames[a], frames[b]) for a, b in pairs if a in frames and b in frames]


def _compute_block_sharpness(gray_center: np.ndarray) -> tuple[float, float]:
    """Compute local 32x32 patch Laplacian variance on edge-active blocks to avoid minimalist false rejects."""
    h, w = gray_center.shape
    gh = (h // 32) * 32
    gw = (w // 32) * 32
    if gh < 64 or gw < 64:
        val = float(cv2.Laplacian(gray_center, cv2.CV_32F).var())
        return val, val
    gray_crop = gray_center[:gh, :gw]
    lap = cv2.Laplacian(gray_crop, cv2.CV_32F)
    g_blocks = gray_crop.reshape(gh // 32, 32, gw // 32, 32).transpose(0, 2, 1, 3)
    ptp_b = (g_blocks.max(axis=(2, 3)).astype(np.int16) - g_blocks.min(axis=(2, 3)).astype(np.int16)).ravel()
    l_blocks = lap.reshape(gh // 32, 32, gw // 32, 32).transpose(0, 2, 1, 3)
    vars_b = np.var(l_blocks, axis=(2, 3)).ravel()
    active = vars_b[ptp_b >= 25]
    pool = active if active.size >= 3 else vars_b
    return float(np.percentile(pool, 25)), float(np.percentile(pool, 85))


def _compute_dhash_hex(frames: list[np.ndarray]) -> str:
    """Compute a 64-bit multi-zone structural fingerprint (global dHash + 4x4 grid contrast)."""
    if not frames:
        return ""
    acc_d = np.zeros((4, 9), dtype=np.float32)
    acc_g = np.zeros((4, 8), dtype=np.float32)
    n = min(3, len(frames))
    for f in frames[:n]:
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
        acc_d += cv2.resize(g, (9, 4), interpolation=cv2.INTER_AREA).astype(np.float32)
        acc_g += cv2.resize(g, (8, 4), interpolation=cv2.INTER_AREA).astype(np.float32)
    acc_d /= float(n)
    acc_g /= float(n)
    bits_hi = (acc_d[:, 1:] > acc_d[:, :-1]).ravel()
    med_g = float(np.median(acc_g))
    bits_lo = (acc_g > med_g).ravel()
    val = 0
    for bit in np.concatenate([bits_hi, bits_lo]):
        val = (val << 1) | int(bool(bit))
    return f"{val:016x}"


def check_corner_ai_text(frames: list[np.ndarray]) -> str:
    """Run enhanced OCR variants across top-left, bottom-left, and top-right corner bands."""
    ocr = _get_ocr()
    if ocr is None or not frames:
        return ""
    sample_f = [frames[0], frames[len(frames) // 2], frames[-1]]
    ai_hits = ("ai生成", "aigc", "仅供娱乐", "作者声明", "即梦", "可灵", "由ai")
    for f in sample_f:
        h, w = f.shape[:2]
        crops = [
            f[0:max(56, int(h * 0.16)), 0:max(140, int(w * 0.44))],
            f[min(h - 56, int(h * 0.76)):h, 0:max(150, int(w * 0.50))],
            f[0:max(56, int(h * 0.16)), min(w - 140, int(w * 0.56)):w],
        ]
        for crop in crops:
            for variant in extract_ocr_variants(crop):
                ok, buf = cv2.imencode(".png", variant)
                if not ok:
                    continue
                try:
                    txt = str(ocr.classification(buf.tobytes()) or "").lower().strip()
                except Exception:
                    continue
                if any(k in txt for k in ai_hits) or ("ai" in txt and ("生成" in txt or "娱乐" in txt or "创作" in txt)):
                    return txt
    return ""


def _largest_content_span(mask_1d: np.ndarray, motion_1d: np.ndarray, min_len: int) -> tuple[int, int] | None:
    """Find the dominant contiguous span in a 1D activity mask that contains real temporal motion."""
    spans: list[tuple[int, int]] = []
    start = -1
    gap = 0
    for i, val in enumerate(mask_1d):
        if val:
            if start < 0:
                start = i
            gap = 0
        elif start >= 0:
            gap += 1
            if gap > 8:
                spans.append((start, i - gap + 1))
                start = -1
                gap = 0
    if start >= 0:
        spans.append((start, len(mask_1d) - gap))
    valid = [
        (a, b) for a, b in spans
        if (b - a) >= min_len and float(motion_1d[a:b].max()) > 1.8
    ]
    if not valid:
        return None
    return max(valid, key=lambda ab: ab[1] - ab[0])


def detect_three_stage_crop(frames: list[np.ndarray]) -> list[int] | None:
    """Detect static top/bottom/side letterbox bars (e.g. 3-stage vertical layout) returning [x, y, w, h]."""
    if len(frames) < 4:
        return None
    h, w = frames[0].shape[:2]
    grays = np.stack([cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32) for f in frames[:6]], axis=0)
    t_std = np.std(grays, axis=0)
    row_motion = t_std.mean(axis=1)
    row_luma = grays.mean(axis=(0, 2))
    row_sstd = np.std(grays[0], axis=1)
    row_active = (row_motion > 1.8) | ((row_luma > 20.0) & (row_sstd > 10.0))
    yspan = _largest_content_span(row_active, row_motion, min_len=int(h * 0.25))
    if yspan is None:
        return None
    y0, y1 = yspan

    sub = grays[:, y0:y1, :]
    sub_std = t_std[y0:y1, :]
    col_motion = sub_std.mean(axis=0)
    col_luma = sub.mean(axis=(0, 1))
    col_sstd = np.std(sub[0], axis=0)
    col_active = (col_motion > 1.5) | ((col_luma > 18.0) & (col_sstd > 10.0))
    xspan = _largest_content_span(col_active, col_motion, min_len=int(w * 0.35))
    x0, x1 = xspan if xspan is not None else (0, w)

    cw = (x1 - x0) & ~1
    ch = (y1 - y0) & ~1
    x0 = x0 & ~1
    y0 = y0 & ~1
    if ch >= int(h * 0.25) and cw >= int(w * 0.35) and (cw * ch) <= int(w * h * 0.86):
        return [x0, y0, cw, ch]
    return None


def _scan_clean_bounds(video_path: str, meta: VideoMeta) -> tuple[float, float]:
    """Skip frozen cover frames / pure black frames at video head and black tail."""
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return 0.0, meta.duration
    fps = meta.fps or 30.0
    total_f = meta.nb_frames or int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    step = max(1, int(round(fps * 0.12)))

    # Head: read up to first 3.0s
    head_max = min(total_f, int(round(fps * 3.0)))
    head_frames: list[tuple[int, np.ndarray]] = []
    idx = 0
    while idx < head_max:
        if not cap.grab():
            break
        if idx % step == 0:
            ok, f = cap.retrieve()
            if ok and f is not None:
                small = cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (160, 90), interpolation=cv2.INTER_AREA)
                head_frames.append((idx, small))
        idx += 1

    clean_start = 0.0
    if len(head_frames) >= 3:
        # Advance past leading near-black frames
        k0 = 0
        while k0 < len(head_frames) - 1 and float(head_frames[k0][1].mean()) < 14.0:
            k0 += 1
        # Advance past frozen initial cover frame where adjacent samples change by < 0.7
        ref = head_frames[k0][1].astype(np.float32)
        for k in range(k0 + 1, len(head_frames)):
            diff = float(np.mean(np.abs(head_frames[k][1].astype(np.float32) - ref)))
            if diff >= 0.9:
                clean_start = max(0.0, (head_frames[k][0] / fps) - 0.05)
                break
        else:
            clean_start = min(0.5, head_frames[k0][0] / fps)

    clean_end = meta.duration
    # Tail: check last 2.0s for pure black ending
    if total_f > int(fps * 3.0):
        tail_start_f = max(0, total_f - int(round(fps * 2.0)))
        cap.set(cv2.CAP_PROP_POS_FRAMES, tail_start_f)
        tail_samples: list[tuple[int, float]] = []
        fidx = tail_start_f
        while fidx < total_f:
            ok, f = cap.read()
            if not ok:
                break
            if (fidx - tail_start_f) % step == 0:
                tail_samples.append((fidx, float(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).mean())))
            fidx += 1
        for tf, luma in reversed(tail_samples):
            if luma >= 14.0:
                clean_end = min(meta.duration, (tf / fps) + 0.12)
                break

    cap.release()
    if clean_end - clean_start < 3.5:
        return 0.0, meta.duration
    return round(clean_start, 2), round(clean_end, 2)


def _detect_speech_pauses(video_path: str, ffmpeg_exe: str, duration: float, sub_cues: list[dict[str, Any]] | None = None) -> list[float]:
    """Return candidate pause timestamps (end-of-sentence points) from CC subtitles or silencedetect."""
    pauses: list[float] = []
    if sub_cues:
        for i, c in enumerate(sub_cues):
            t_end = float(c.get("to", 0.0))
            if 2.0 < t_end < duration - 0.5:
                nxt_from = float(sub_cues[i + 1].get("from", t_end + 1.0)) if i + 1 < len(sub_cues) else t_end + 1.0
                if nxt_from - t_end >= 0.12 or c.get("content", "").endswith(("。", "！", "？", ".", "!", "?")):
                    pauses.append(round(t_end + 0.08, 2))
    if pauses:
        return sorted(set(pauses))

    cmd = [
        ffmpeg_exe,
        "-t",
        f"{min(duration, 180.0):.1f}",
        "-i",
        video_path,
        "-af",
        "silencedetect=n=-32dB:d=0.25",
        "-f",
        "null",
        "-",
    ]
    kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=35, **kw)
        starts: list[float] = []
        for line in res.stderr.splitlines():
            ms = _SILENCE_START_RE.search(line)
            if ms:
                starts.append(float(ms.group(1)))
            me = _SILENCE_END_RE.search(line)
            if me and starts:
                st = starts.pop(0)
                ed = float(me.group(1))
                pauses.append(round(0.5 * (st + ed), 2))
    except Exception:
        pass
    return sorted(set(pauses))


def _choose_bucket(clean_dur: float, target_bucket: str | None) -> str:
    if target_bucket in DURATION_BUCKETS:
        bmin, _ = DURATION_BUCKETS[target_bucket]
        if clean_dur >= bmin + 0.3:
            return target_bucket
    # Fallback to longest achievable bucket within available clean span
    for b in reversed(BUCKET_ORDER):
        bmin, _ = DURATION_BUCKETS[b]
        if clean_dur >= bmin + 0.5:
            return b
    return "4-10s"


def plan_smart_slice(
    video_path: str,
    meta: VideoMeta,
    ffmpeg_exe: str,
    rule: CategoryRule,
    target_bucket: str | None = None,
    sub_cues: list[dict[str, Any]] | None = None,
    cuts: list[float] | None = None,
) -> tuple[float, float, str]:
    """Select an anti-rework [start, end] aligned to cuts, motion/color windows, and speech pauses."""
    clean_start, clean_end = _scan_clean_bounds(video_path, meta)
    clean_dur = max(0.0, clean_end - clean_start)
    bucket = _choose_bucket(clean_dur, target_bucket)
    bmin, bmax = DURATION_BUCKETS[bucket]
    ideal_len = min(bmax - 0.6, max(bmin + 0.8, 0.5 * (bmin + bmax)))

    if clean_dur <= bmax - 0.3:
        return round(clean_start, 2), round(clean_end, 2), bucket

    # 1. Cut-density localization for high_cuts / contrast_rhythm categories
    if rule.need_cuts and cuts:
        win_c = pick_best_cut_window(
            cuts,
            clean_start,
            clean_end,
            ideal_len,
            bmin,
            bmax,
            contrast_rhythm=("疏密" in rule.name),
        )
        if win_c is not None:
            return win_c[0], win_c[1], bucket

    # 2. Motion / Color-Tone / Timeline-free Demo localization (when speech alignment isn't dominant)
    if not rule.need_speech and clean_dur >= bmin + 2.5:
        feats = sample_1hz_features(video_path, clean_start, min(clean_end, clean_start + 55.0))
        win_f = pick_best_feature_window(
            feats,
            rule.name,
            rule.slice_policy,
            clean_start,
            min(clean_end, clean_start + 55.0),
            ideal_len,
            bmin,
        )
        if win_f is not None:
            return win_f[0], win_f[1], bucket

    pauses = _detect_speech_pauses(video_path, ffmpeg_exe, clean_end, sub_cues=sub_cues)
    if rule.slice_policy == "middle_segment" and clean_dur > ideal_len * 1.6:
        base_s = clean_start + (clean_dur - ideal_len) * 0.45
    elif rule.slice_policy == "finished_demo" and clean_dur > ideal_len * 1.4:
        base_s = clean_start + min(clean_dur - ideal_len, max(0.0, clean_dur * 0.18))
    else:
        base_s = clean_start + min(2.0, max(0.0, (clean_dur - ideal_len) * 0.15))

    start_cands = [p for p in pauses if clean_start <= p <= clean_end - bmin - 0.5 and abs(p - base_s) <= 3.5]
    best_s = min(start_cands, key=lambda p: abs(p - base_s)) if start_cands else base_s

    target_e = min(clean_end, best_s + ideal_len)
    end_cands = [
        p
        for p in pauses
        if (bmin + 0.4) <= (p - best_s) <= (bmax - 0.3) and p <= clean_end
    ]
    best_e = min(end_cands, key=lambda p: abs(p - target_e)) if end_cands else target_e
    return round(best_s, 2), round(best_e, 2), bucket


def regenerate_preview_strip(
    video_path: Path | str,
    preview_id: str,
    start_s: float,
    end_s: float,
    bucket: str = "",
) -> str:
    """Re-render 2x3 review preview image after user adjusts [start_s, end_s]."""
    cfg = load_config()
    meta = probe_video(video_path, cfg["tools"]["ffprobe_resolved"])
    banner = f"[{bucket or 'manual'}] {start_s:.1f}s - {end_s:.1f}s | {meta.width}x{meta.height}"
    return _save_preview_strip(str(video_path), PREVIEW_DIR / f"{preview_id}.jpg", start_s, end_s, meta, banner)


def _save_preview_strip(video_path: str, out_path: Path, start_s: float, end_s: float, meta: VideoMeta, title_line: str) -> str:
    """Render a 2x3 visual review contact sheet covering the proposed slice interval."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fps = meta.fps or 30.0
    total = meta.nb_frames or int(fps * meta.duration)
    s_f = max(0, int(round(start_s * fps)))
    e_f = min(max(s_f + 1, total - 1), int(round(end_s * fps)))
    targets = np.linspace(s_f, e_f, num=6, dtype=int)
    wanted = set(int(x) for x in targets)

    cap = cv2.VideoCapture(video_path)
    imgs: list[tuple[int, np.ndarray]] = []
    if cap.isOpened():
        idx = 0
        max_f = max(wanted)
        while idx <= max_f:
            if not cap.grab():
                break
            if idx in wanted:
                ok, f = cap.retrieve()
                if ok and f is not None:
                    imgs.append((idx, f))
            idx += 1
        cap.release()
    if not imgs:
        return ""

    cell_w, cell_h = 320, 180
    tiles: list[np.ndarray] = []
    for fidx, im in imgs[:6]:
        ih, iw = im.shape[:2]
        scale = min(cell_w / iw, cell_h / ih)
        nw, nh = max(2, int(iw * scale)), max(2, int(ih * scale))
        resized = cv2.resize(im, (nw, nh), interpolation=cv2.INTER_AREA)
        canvas = np.zeros((cell_h, cell_w, 3), dtype=np.uint8)
        yoff, xoff = (cell_h - nh) // 2, (cell_w - nw) // 2
        canvas[yoff:yoff + nh, xoff:xoff + nw] = resized
        t_sec = fidx / fps
        cv2.rectangle(canvas, (4, 4), (92, 26), (0, 0, 0), -1)
        cv2.putText(canvas, f"{t_sec:.1f}s", (10, 21), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (80, 255, 160), 1, cv2.LINE_AA)
        tiles.append(canvas)

    while len(tiles) < 6:
        tiles.append(np.zeros((cell_h, cell_w, 3), dtype=np.uint8))

    grid = np.vstack([np.hstack(tiles[:3]), np.hstack(tiles[3:6])])
    bar = np.zeros((30, grid.shape[1], 3), dtype=np.uint8)
    cv2.putText(bar, title_line[:85], (10, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (235, 240, 250), 1, cv2.LINE_AA)
    sheet = np.vstack([bar, grid])
    cv2.imwrite(str(out_path), sheet, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
    return str(out_path)


def inspect_candidate(
    video_path: Path | str,
    rule: CategoryRule,
    target_bucket: str | None = None,
    sub_cues: list[dict[str, Any]] | None = None,
    preview_id: str | None = None,
) -> InspectionReport:
    """Run complete hard-QA checks, watermark inspection, 3-stage border check, and smart slicing."""
    cfg = load_config()
    ffmpeg_exe = cfg["tools"]["ffmpeg_resolved"]
    ffprobe_exe = cfg["tools"]["ffprobe_resolved"]
    vpath = Path(video_path)
    meta = probe_video(vpath, ffprobe_exe)

    rep = InspectionReport(
        qa_passed=False,
        width=meta.width,
        height=meta.height,
        fps=round(meta.fps, 2),
        duration_sec=round(meta.duration, 2),
    )

    if meta.duration < 4.0:
        rep.reject_reason = f"视频总时长不足 4s ({meta.duration:.1f}s)"
        return rep

    if min(meta.width, meta.height) < rule.min_resolution:
        rep.reject_reason = f"分辨率不达标 ({meta.width}x{meta.height} < {rule.min_resolution}p)"
        return rep

    stereo_ok, l_db, r_db, audio_err = check_audio_stereo(vpath, meta, ffmpeg_exe)
    rep.left_rms_db = l_db
    rep.right_rms_db = r_db
    rep.stereo_ok = stereo_ok
    if not stereo_ok:
        rep.reject_reason = audio_err
        return rep

    pairs = _read_pair_windows(str(vpath), meta.nb_frames or int(meta.fps * meta.duration), meta.fps, n_windows=8)
    if len(pairs) < 3:
        rep.reject_reason = "抽帧读取失败或视频帧数过少"
        return rep

    sampled_a = [p[1] for p in pairs]
    h, w = sampled_a[0].shape[:2]
    cy0, cy1 = int(h * 0.15), int(h * 0.85)
    cx0, cx1 = int(w * 0.15), int(w * 0.85)

    p25_list, p90_list, pair_diffs = [], [], []
    for _, fa, fb in pairs:
        ga = cv2.cvtColor(fa, cv2.COLOR_BGR2GRAY)
        gb = cv2.cvtColor(fb, cv2.COLOR_BGR2GRAY)
        p25, p90 = _compute_block_sharpness(ga[cy0:cy1, cx0:cx1])
        p25_list.append(p25)
        p90_list.append(p90)
        pair_diffs.append(float(np.mean(np.abs(fa.astype(np.float32) - fb.astype(np.float32)))))

    rep.sharpness_p25 = round(float(np.median(p25_list)), 1)
    rep.sharpness_p90 = round(float(np.median(p90_list)), 1)
    rep.moving_ratio = round(float(sum(1 for d in pair_diffs if d >= 0.8) / max(len(pair_diffs), 1)), 2)

    if not rule.allow_static_image and not rule.allow_audio_only and not rule.allow_freeze_tail:
        if rep.moving_ratio < 0.25:
            rep.reject_reason = f"疑似静态图片切换/非动态视频 (动态比例={rep.moving_ratio:.0%})"
            return rep

    if not rule.allow_low_fi and rep.sharpness_p90 < 24.0:
        rep.reject_reason = f"真实清晰度过低/疑似低清放大糊片 (p85={rep.sharpness_p90})"
        return rep

    ai_txt = check_corner_ai_text(sampled_a)
    rep.ai_corner_text = ai_txt
    if ai_txt:
        rep.reject_reason = f"画面角落检测到 AI 生成声明: {ai_txt[:30]}"
        return rep

    cuts: list[float] = []
    if rule.need_cuts:
        cuts = detect_scene_cuts(str(vpath), ffmpeg_exe, max_sec=min(meta.duration, 60.0), threshold=14.0)
        rep.cut_count = len(cuts)
        if len(cuts) < 3:
            rep.reject_reason = f"镜头切换过少 ({len(cuts)} 次)，不符合快切/卡点/运镜转场节奏要求"
            return rep

    # Watermark check + 3-stage letterbox detection + smart slice alignment
    crop_box = detect_three_stage_crop(sampled_a)
    rep.crop_box = crop_box
    if crop_box:
        rep.warnings.append(f"检测到三段式静态边栏，已预设自动裁剪框 {crop_box}")

    try:
        ana = analyze_watermark(meta, cfg, quick=True)
        rep.has_watermark = bool(ana.detected)
        rep.wm_corner = ana.corner
        rep.wm_box = list(ana.box) if ana.detected else None
        rep.wm_route = ana.recommended_route if ana.detected else "auto"
    except Exception:
        rep.has_watermark = False

    s_sec, e_sec, bucket = plan_smart_slice(
        str(vpath), meta, ffmpeg_exe, rule, target_bucket=target_bucket, sub_cues=sub_cues, cuts=cuts
    )

    if "低调" in rule.name:
        cap_t = cv2.VideoCapture(str(vpath))
        slice_frames: list[np.ndarray] = []
        if cap_t.isOpened():
            fps_t = meta.fps or 30.0
            for t_val in np.linspace(s_sec, max(s_sec + 0.5, e_sec - 0.1), num=10):
                cap_t.set(cv2.CAP_PROP_POS_FRAMES, max(0, int(round(float(t_val) * fps_t))))
                ok_f, fr = cap_t.read()
                if ok_f and fr is not None:
                    slice_frames.append(fr)
            cap_t.release()
        tone_ok, tone_stats, tone_err = check_low_key_tone(slice_frames, crop_box=crop_box)
        if not tone_ok:
            rep.reject_reason = tone_err
            return rep
        rep.warnings.append(
            f"低调检验通过: 暗部占比={tone_stats['dark_ratio']:.0%}, p50={tone_stats['luma_p50']}, p95={tone_stats['luma_p95']}"
        )

    rep.suggested_start = s_sec
    rep.suggested_end = e_sec
    rep.duration_bucket = bucket
    rep.phash = _compute_dhash_hex(sampled_a)

    pid = preview_id or uuid.uuid4().hex[:10]
    p_out = PREVIEW_DIR / f"{pid}.jpg"
    banner = f"[{bucket}] {s_sec:.1f}s - {e_sec:.1f}s | {w}x{h} | p90={rep.sharpness_p90} | L/R={l_db}/{r_db}dB"
    rep.preview_path = _save_preview_strip(str(vpath), p_out, s_sec, e_sec, meta, banner)
    rep.qa_passed = True
    return rep
