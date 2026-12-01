"""Specialized Phase-2 video analyzers: scdet cuts, motion windows, color/tone windows, UI timeline & AI OCR."""

from __future__ import annotations

import os
import re
import subprocess
from typing import Any

import cv2
import numpy as np

_SCD_TIME_RE = re.compile(r"lavfi\.scd\.time:\s*([0-9.]+)")


def detect_scene_cuts(video_path: str, ffmpeg_exe: str, max_sec: float = 60.0, threshold: float = 14.0) -> list[float]:
    """Detect real editorial scene cut timestamps using ffmpeg scdet filter."""
    cmd = [
        ffmpeg_exe,
        "-t",
        f"{max_sec:.1f}",
        "-i",
        video_path,
        "-vf",
        f"scdet=threshold={threshold:.1f}:sc_pass=0",
        "-f",
        "null",
        "-",
    ]
    kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    raw_times: list[float] = []
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=35, **kw)
        for line in res.stderr.splitlines():
            m = _SCD_TIME_RE.search(line)
            if m:
                raw_times.append(float(m.group(1)))
    except Exception:
        return []

    # Merge nearby fade/flash detections within 0.25s
    cuts: list[float] = []
    for t in sorted(raw_times):
        if not cuts or (t - cuts[-1]) >= 0.25:
            cuts.append(round(t, 2))
    return cuts


def pick_best_cut_window(
    cuts: list[float],
    clean_start: float,
    clean_end: float,
    ideal_len: float,
    bmin: float,
    bmax: float,
    contrast_rhythm: bool = False,
) -> tuple[float, float] | None:
    """Select [start, end] maximizing high-frequency cuts or slow-vs-fast contrast ('疏密交替')."""
    if len(cuts) < 3 or (clean_end - clean_start) < bmin + 0.4:
        return None

    best_score = -1.0
    best_win: tuple[float, float] | None = None
    step = 0.5
    s = clean_start
    while s + bmin + 0.4 <= clean_end:
        e = min(clean_end, s + ideal_len)
        if e - s < bmin + 0.3 or e - s > bmax - 0.1:
            s += step
            continue
        in_win = [c for c in cuts if s + 0.15 <= c <= e - 0.15]
        if contrast_rhythm:
            mid = 0.5 * (s + e)
            c1 = sum(1 for c in in_win if c < mid)
            c2 = sum(1 for c in in_win if c >= mid)
            # Reward asymmetric burst+hold rhythm while ensuring >= 3 total cuts
            score = abs(c1 - c2) * 2.0 + len(in_win) * 0.5 if len(in_win) >= 3 else 0.0
        else:
            score = float(len(in_win))
        if score > best_score:
            best_score = score
            best_win = (round(s, 2), round(e, 2))
        s += step

    return best_win if best_score > 0 else None


def detect_editing_timeline_ui(frame_bgr: np.ndarray) -> bool:
    """Detect NLE editing software interface (CapCut/PR dark timeline strips at bottom 30%)."""
    h, w = frame_bgr.shape[:2]
    bot = frame_bgr[int(h * 0.68):h, :]
    gray = cv2.cvtColor(bot, cv2.COLOR_BGR2GRAY)
    # Dark UI workspace check + horizontal track edge pattern
    dark_ratio = float((gray < 48).mean())
    if dark_ratio < 0.55:
        return False
    row_means = gray.mean(axis=1)
    # Timeline tracks create alternating slightly lighter teal/blue/gray bars inside dark track area
    row_diffs = np.abs(np.diff(row_means))
    strong_edges = int((row_diffs > 3.5).sum())
    return strong_edges >= 6


def sample_1hz_features(video_path: str, clean_start: float, clean_end: float, max_samples: int = 55) -> list[dict[str, float]]:
    """Sample 1 frame per second across [clean_start, clean_end] for motion/color/UI scoring."""
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return []
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
    span = max(1.0, clean_end - clean_start)
    dt = max(1.0, span / float(max_samples))
    times = np.arange(clean_start, clean_end - 0.1, dt)

    feats: list[dict[str, float]] = []
    prev_small: np.ndarray | None = None
    for t in times:
        cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, int(round(float(t) * fps))))
        ok, frame = cap.read()
        if not ok or frame is None:
            continue
        small = cv2.resize(frame, (192, 108), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV).astype(np.float32)
        bgr = small.astype(np.float32)

        motion_bg = 0.0
        if prev_small is not None:
            # Measure border + global motion to avoid locking onto static talking-head intros
            g1 = cv2.cvtColor(prev_small, cv2.COLOR_BGR2GRAY)
            g2 = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            flow = cv2.calcOpticalFlowFarneback(g1, g2, None, 0.5, 2, 11, 2, 5, 1.1, 0)
            mag = np.hypot(flow[..., 0], flow[..., 1])
            motion_bg = float(np.median(mag))
        prev_small = small

        b_mean, g_mean, r_mean = bgr[:, :, 0].mean(), bgr[:, :, 1].mean(), bgr[:, :, 2].mean()
        sat = float(hsv[:, :, 1].mean())
        val_arr = hsv[:, :, 2]
        gray_arr = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
        val = float(gray_arr.mean())
        dark_ratio = float((gray_arr <= 68.0).mean())
        bright_ratio = float((gray_arr >= 175.0).mean())
        luma_p95 = float(np.percentile(val_arr, 95))
        is_ui = 1.0 if detect_editing_timeline_ui(frame) else 0.0
        feats.append(
            {
                "t": float(t),
                "motion": motion_bg,
                "warmth": float(r_mean - b_mean),
                "sat": sat,
                "luma": val,
                "dark_ratio": dark_ratio,
                "bright_ratio": bright_ratio,
                "luma_p95": luma_p95,
                "ui": is_ui,
            }
        )
    cap.release()
    return feats


def check_low_key_tone(
    frames: list[np.ndarray],
    crop_box: list[int] | None = None,
) -> tuple[bool, dict[str, float], str]:
    """Verify sampled slice frames match Low-Key tone: consistently dark-dominant, low highlights, NOT underexposed."""
    if not frames:
        return False, {}, "无法读取切片帧进行影调检验"
    dark_ratios: list[float] = []
    bright_ratios: list[float] = []
    means: list[float] = []
    medians: list[float] = []
    p95s: list[float] = []
    stds: list[float] = []
    for f in frames:
        h, w = f.shape[:2]
        if crop_box and len(crop_box) == 4:
            cx, cy, cw, ch = crop_box
            x0, y0 = max(0, cx), max(0, cy)
            x1, y1 = min(w, x0 + cw), min(h, y0 + ch)
            roi = f[y0:y1, x0:x1]
        else:
            # Trim outer 5% edge so hairline black/letterbox bars don't skew dark pixel ratio
            roi = f[int(h * 0.05):max(int(h * 0.05) + 1, int(h * 0.95)), int(w * 0.05):max(int(w * 0.05) + 1, int(w * 0.95))]
        if roi.size == 0:
            roi = f
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY).astype(np.float32)
        val = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)[:, :, 2].astype(np.float32)
        # Strip pure black letterbox padding so outer black bars never inflate low-key dark ratio
        active_r = np.where(gray.max(axis=1) >= 16.0)[0]
        if active_r.size >= max(24, int(gray.shape[0] * 0.22)):
            gray = gray[active_r[0]:active_r[-1] + 1, :]
            val = val[active_r[0]:active_r[-1] + 1, :]
        active_c = np.where(gray.max(axis=0) >= 16.0)[0]
        if active_c.size >= max(24, int(gray.shape[1] * 0.25)):
            gray = gray[:, active_c[0]:active_c[-1] + 1]
            val = val[:, active_c[0]:active_c[-1] + 1]
        dark_ratios.append(float((gray <= 68.0).mean()))
        bright_ratios.append(float((gray >= 175.0).mean()))
        means.append(float(gray.mean()))
        medians.append(float(np.median(gray)))
        p95s.append(float(np.percentile(val, 95)))
        stds.append(float(gray.std()))

    med_dark = round(float(np.median(dark_ratios)), 3)
    min_dark = round(float(min(dark_ratios)), 3)
    med_bright = round(float(np.median(bright_ratios)), 3)
    max_bright = round(float(max(bright_ratios)), 3)
    med_mean = round(float(np.median(means)), 1)
    med_p50 = round(float(np.median(medians)), 1)
    max_p50 = round(float(max(medians)), 1)
    med_p95 = round(float(np.median(p95s)), 1)
    med_std = round(float(np.median(stds)), 1)
    stats = {
        "dark_ratio": med_dark,
        "min_dark_ratio": min_dark,
        "bright_ratio": med_bright,
        "max_bright_ratio": max_bright,
        "luma_mean": med_mean,
        "luma_p50": med_p50,
        "max_luma_p50": max_p50,
        "luma_p95": med_p95,
        "luma_std": med_std,
    }
    if med_p95 < 70.0 or med_mean < 12.0 or med_std < 15.0:
        return False, stats, f"疑似整体欠曝死黑，不符合低调标准 (mean={med_mean}, p95={med_p95}, std={med_std})"
    if min(p95s) < 42.0 or min(means) < 8.0:
        return False, stats, f"切片内含纯黑屏或淡入淡出黑场帧 (min_mean={min(means):.1f}, min_p95={min(p95s):.1f})"
    if med_dark < 0.54 or med_p50 > 66.0 or med_bright > 0.25 or med_mean > 76.0:
        return (
            False,
            stats,
            f"非低调暗部主导画面 (暗部占比={med_dark:.0%}, 中位亮度={med_p50}, 均值={med_mean}, 亮部占比={med_bright:.0%})",
        )
    if min_dark < 0.40 or max_p50 > 85.0 or max_bright > 0.38:
        return (
            False,
            stats,
            f"切片内含明亮/白天高调镜头，影调不统一 (最低暗部={min_dark:.0%}, 峰值中位亮度={max_p50}, 峰值亮部={max_bright:.0%})",
        )
    return True, stats, ""


def pick_best_feature_window(
    feats: list[dict[str, float]],
    category_name: str,
    slice_policy: str,
    clean_start: float,
    clean_end: float,
    ideal_len: float,
    bmin: float,
) -> tuple[float, float] | None:
    """Pick the highest-scoring continuous segment matching camera motion, color/tone, or demo UI."""
    if len(feats) < 4 or (clean_end - clean_start) < bmin + 0.5:
        return None

    def score_frame(f: dict[str, float]) -> float | None:
        if "暖色调" in category_name:
            return f["warmth"] * 0.6 + f["sat"] * 0.25
        if "冷色调" in category_name:
            return -f["warmth"] * 0.6 + f["sat"] * 0.2
        if "中性色调" in category_name:
            return -abs(f["warmth"]) - f["sat"] * 0.35
        if "高调" in category_name:
            return f["luma"]
        if "低调" in category_name:
            # Reward consistent dark-area dominance with well-exposed subject highlights; penalize bright daylight & UI slides
            if f["luma_p95"] < 68.0 or f["luma"] < 14.0 or f["dark_ratio"] < 0.45 or f["bright_ratio"] > 0.35:
                return -80.0
            return f["dark_ratio"] * 45.0 - f["bright_ratio"] * 35.0 + min(f["luma_p95"], 205.0) * 0.08 - f["ui"] * 25.0
        if "高饱和" in category_name:
            return f["sat"]
        if "低饱和" in category_name:
            return -f["sat"]
        if "运镜方式" in category_name or "穿梭" in category_name or "子弹时间" in category_name or "希区柯克" in category_name:
            return f["motion"]
        if slice_policy == "finished_demo":
            return (1.0 - f["ui"]) * 10.0 + min(f["motion"], 5.0)
        return None

    # Verify category actually benefits from window scoring
    if score_frame(feats[0]) is None:
        return None

    best_s = -1e9
    best_win: tuple[float, float] | None = None
    for i, f0 in enumerate(feats):
        s_t = f0["t"]
        e_t = min(clean_end, s_t + ideal_len)
        if e_t - s_t < bmin + 0.3:
            break
        in_f = [f for f in feats[i:] if f["t"] <= e_t]
        if not in_f:
            continue
        vals = [score_frame(f) for f in in_f]
        mean_v = float(np.mean([v for v in vals if v is not None]))
        if mean_v > best_s:
            best_s = mean_v
            best_win = (round(s_t, 2), round(e_t, 2))
    return best_win


def extract_ocr_variants(crop_bgr: np.ndarray) -> list[np.ndarray]:
    """Generate high-contrast binary + CLAHE variants to catch faint translucent corner AI badges."""
    gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(gray)
    # Upscale small crops so ddddocr reads clean character glyphs
    h, w = gray.shape
    scale = 2.0 if h < 120 else 1.5
    up_clahe = cv2.resize(clahe, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC)
    # Bright text on dark/dim pill (e.g., Douyin/Bilibili '视频AI生成 仅供娱乐')
    _, white_mask = cv2.threshold(up_clahe, 185, 255, cv2.THRESH_BINARY_INV)
    return [up_clahe, white_mask]
