"""Stage 2: Automatic corner watermark detection, alpha calibration and motion profiling."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from scipy.ndimage import distance_transform_edt

from .probe import VideoMeta


@dataclass
class WatermarkAnalysis:
    """Result of watermark localization, alpha calibration and motion routing."""

    detected: bool
    corner: str
    box: tuple[int, int, int, int]          # (x, y, w, h) global coordinates
    pad_box: tuple[int, int, int, int]      # padded repair ROI (x, y, w, h) global
    strip_box: tuple[int, int, int, int]    # wide tracking strip (x, y, w, h) global
    is_semitransparent: bool
    has_motion: bool
    recommended_route: str                  # "temporal" | "lama" | "unblend" | "none"
    polarity: str                           # "bright" | "dark" | "unknown"
    max_alpha: float
    median_core_alpha: float
    wm_color_bgr: list[float]
    pan_range_px: float
    median_step_px: float
    moving_ratio: float
    alpha_pad: np.ndarray | None = None     # float32 (pad_h, pad_w) in [0, 1]
    wm_mask_pad: np.ndarray | None = None   # bool (pad_h, pad_w)
    wm_color_vec: np.ndarray | None = None  # float32 (3,) BGR
    template_score: float = 0.0

    def summary_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("alpha_pad", None)
        d.pop("wm_mask_pad", None)
        d.pop("wm_color_vec", None)
        d["box"] = list(self.box)
        d["pad_box"] = list(self.pad_box)
        d["strip_box"] = list(self.strip_box)
        d["mask_pixels"] = int(self.wm_mask_pad.sum()) if self.wm_mask_pad is not None else 0
        return d


def harmonic_inpaint(img: np.ndarray, mask: np.ndarray, iters: int = 600) -> np.ndarray:
    """Fill masked region smoothly using nearest-boundary init + Laplace relaxation."""
    out = img.astype(np.float32, copy=True)
    m = mask > 0
    if not m.any():
        return out
    _, indices = distance_transform_edt(m, return_indices=True)
    if out.ndim == 3:
        for c in range(out.shape[2]):
            out[:, :, c][m] = out[:, :, c][indices[0][m], indices[1][m]]
    else:
        out[m] = out[indices[0][m], indices[1][m]]
    inner = m[1:-1, 1:-1]
    for _ in range(iters):
        avg = (
            out[:-2, 1:-1] + out[2:, 1:-1] +
            out[1:-1, :-2] + out[1:-1, 2:]
        ) * 0.25
        out[1:-1, 1:-1][inner] = avg[inner]
    return out


def _sample_frame_indices(total: int, count: int) -> list[int]:
    """Return sorted, deduplicated frame indices evenly covering the video."""
    if total <= 0:
        return []
    n = min(total, max(3, count))
    lo = min(total - 1, max(0, int(total * 0.02)))
    hi = max(lo, min(total - 1, int(total * 0.98)))
    idxs = np.linspace(lo, hi, n, dtype=int).tolist()
    return sorted(set(idxs))


def _read_sampled_frames(path: str, indices: list[int]) -> list[np.ndarray]:
    """Read specific frame indices sequentially using grab() on skipped frames for speed."""
    target_set = set(indices)
    max_idx = max(indices) if indices else -1
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        raise RuntimeError(f"Failed to open video: {path}")
    frames: list[np.ndarray] = []
    idx = 0
    while idx <= max_idx:
        if idx in target_set:
            ok, frame = cap.read()
            if not ok:
                break
            frames.append(frame)
        else:
            if not cap.grab():
                break
        idx += 1
    cap.release()
    return frames


def _cluster_boxes(
    boxes: list[tuple[int, int, int, int, int]],
    gap_x: int,
    gap_y: int,
) -> list[list[tuple[int, int, int, int, int]]]:
    """Group bounding boxes that lie within (gap_x, gap_y) of each other."""
    clusters: list[list[tuple[int, int, int, int, int]]] = []
    for box in boxes:
        bx, by, bw, bh, area = box
        matched: list[int] = []
        for ci, cl in enumerate(clusters):
            cx0 = min(b[0] for b in cl)
            cy0 = min(b[1] for b in cl)
            cx1 = max(b[0] + b[2] for b in cl)
            cy1 = max(b[1] + b[3] for b in cl)
            if not (bx + bw + gap_x < cx0 or cx1 + gap_x < bx or by + bh + gap_y < cy0 or cy1 + gap_y < by):
                matched.append(ci)
        if not matched:
            clusters.append([box])
        else:
            merged = [box]
            for ci in sorted(matched, reverse=True):
                merged.extend(clusters.pop(ci))
            clusters.append(merged)
    return clusters


def _detect_periodic_grid(gray_f: np.ndarray) -> bool:
    """Return True when coherent periodic scanlines/mesh (e.g. CRT screen photo) exist, ignoring random grain."""
    if gray_f.ndim != 2 or gray_f.shape[0] < 16 or gray_f.shape[1] < 16:
        return False
    g = gray_f.astype(np.float32)
    blur = cv2.GaussianBlur(g, (7, 7), 1.8)
    hf = float(np.median(np.abs(g - blur)))
    if hf < 4.0:
        return False
    # Coherent row/column scanlines survive 1D spatial averaging; isotropic random noise cancels out (~1/sqrt(N))
    rp = g.mean(axis=1)
    cp = g.mean(axis=0)
    r_hp = float(np.median(np.abs(rp - cv2.GaussianBlur(rp.reshape(-1, 1), (1, 9), 2.0).ravel())))
    c_hp = float(np.median(np.abs(cp - cv2.GaussianBlur(cp.reshape(1, -1), (9, 1), 2.0).ravel())))
    return max(r_hp, c_hp) >= 2.8


def _detect_corner_box(
    frames: list[np.ndarray],
    width: int,
    height: int,
    cfg: dict[str, Any],
) -> tuple[str, tuple[int, int, int, int], str, np.ndarray] | None:
    """Scan top and bottom bands (corners + top-center) for persistent bright or dark watermark clusters."""
    dcfg = cfg["detection"]
    cw = width
    ch = max(48, int(height * float(dcfg["corner_h_ratio"])))
    thr = int(dcfg["morph_thresh"])
    stable_ratio = float(dcfg["stable_ratio"])

    corners = {
        "TOP": (0, 0),
        "BOT": (0, height - ch),
    }

    ksz = max(13, int(min(width, height) * 0.025) | 1)
    kern = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ksz, ksz))
    ksz_grid = max(ksz, 31)
    kern_grid = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ksz_grid, ksz_grid))

    probe_idxs = sorted({len(frames) // 4, len(frames) // 2, (3 * len(frames)) // 4}) if frames else []
    band_is_grid: dict[str, bool] = {}
    for k, (ox, oy) in corners.items():
        grid_hits = 0
        for pi in probe_idxs:
            if 0 <= pi < len(frames):
                g_p = cv2.cvtColor(frames[pi][oy:oy + ch, ox:ox + cw], cv2.COLOR_BGR2GRAY).astype(np.float32)
                if _detect_periodic_grid(g_p):
                    grid_hits += 1
        band_is_grid[k] = grid_hits >= max(1, (len(probe_idxs) + 1) // 2)

    acc_bright = {k: np.zeros((ch, cw), dtype=np.float32) for k in corners}
    acc_dark = {k: np.zeros((ch, cw), dtype=np.float32) for k in corners}
    valid_bright = {k: np.zeros((ch, cw), dtype=np.float32) for k in corners}
    valid_dark = {k: np.zeros((ch, cw), dtype=np.float32) for k in corners}
    hits_bright: dict[str, list[np.ndarray]] = {k: [] for k in corners}
    hits_dark: dict[str, list[np.ndarray]] = {k: [] for k in corners}
    sum_gray = {k: np.zeros((ch, cw), dtype=np.float32) for k in corners}

    for frame in frames:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        for k, (ox, oy) in corners.items():
            roi = gray[oy:oy + ch, ox:ox + cw]
            sum_gray[k] += roi.astype(np.float32)
            if band_is_grid[k]:
                roi_eval = cv2.GaussianBlur(roi, (7, 7), 1.8)
                k_use = kern_grid
            else:
                roi_eval = roi
                k_use = kern
            bg_open = cv2.morphologyEx(roi_eval, cv2.MORPH_OPEN, k_use)
            bg_close = cv2.morphologyEx(roi_eval, cv2.MORPH_CLOSE, k_use)
            hb = (roi_eval.astype(np.int16) - bg_open.astype(np.int16)) > thr
            hd = (bg_close.astype(np.int16) - roi_eval.astype(np.int16)) > thr
            acc_bright[k] += hb
            acc_dark[k] += hd
            valid_bright[k] += (bg_open < 195)
            valid_dark[k] += (bg_close > 60)
            hits_bright[k].append(hb)
            hits_dark[k].append(hd)

    got = len(frames)
    if got < 3:
        return None
    mean_gray = {k: sum_gray[k] / float(got) for k in corners}

    hmin = max(6, int(height * 0.006))
    hmax = int(height * 0.085)
    wmin = max(3, int(width * 0.003))
    gap_x = max(55, int(width * 0.065))
    gap_y = max(25, int(height * 0.022))

    best = None
    for polarity, acc_map, val_map, hits_map in (
        ("bright", acc_bright, valid_bright, hits_bright),
        ("dark", acc_dark, valid_dark, hits_dark),
    ):
        for band_name, (ox, oy) in corners.items():
            eff_got = np.maximum(3.0, val_map[band_name])
            min_abs = max(3.0, got * 0.30)
            stable = ((acc_map[band_name] >= eff_got * stable_ratio) & (acc_map[band_name] >= min_abs)).astype(np.uint8)
            if stable.sum() < 40:
                continue
            stable = cv2.morphologyEx(stable, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
            nlab, _, stats, _ = cv2.connectedComponentsWithStats(stable, 8)
            boxes = []
            for i in range(1, nlab):
                bx, by, bw, bh, area = map(int, stats[i])
                if area < 16 or bh < hmin or bh > hmax or bw < wmin or bw > int(width * 0.45):
                    continue
                boxes.append((bx, by, bw, bh, area))
            if not boxes:
                continue
            for cl in _cluster_boxes(boxes, gap_x, gap_y):
                total_area = sum(b[4] for b in cl)
                if len(cl) < 2 and total_area < 220:
                    continue
                lx0 = min(b[0] for b in cl)
                ly0 = min(b[1] for b in cl)
                lx1 = max(b[0] + b[2] for b in cl)
                ly1 = max(b[1] + b[3] for b in cl)
                gx0, gy0, gw, gh = ox + lx0, oy + ly0, lx1 - lx0, ly1 - ly0
                if gw > int(width * 0.55):
                    continue

                cname = _infer_corner((gx0, gy0, gw, gh), width, height)
                # Reject bottom-center subtitle zones masquerading as BL/BR corner watermarks
                if band_name == "BOT":
                    cx_ratio = (gx0 + gw * 0.5) / max(width, 1)
                    if cname == "BL" and (gx0 > width * 0.22 or cx_ratio > 0.36):
                        continue
                    if cname == "BR" and ((width - (gx0 + gw)) > width * 0.22 or cx_ratio < 0.64):
                        continue

                sub_mask = stable[ly0:ly1, lx0:lx1] > 0
                if not sub_mask.any():
                    continue
                # Verify per-frame template recall across frames where background is not saturated
                recalls = [float(h_arr[ly0:ly1, lx0:lx1][sub_mask].mean()) for h_arr in hits_map[band_name]]
                active_recalls = [r for r in recalls if r >= 0.08]
                pool_recalls = active_recalls if len(active_recalls) >= max(3, int(got * 0.35)) else recalls
                consistent_frac = float(np.mean(np.array(pool_recalls) >= 0.48))
                if consistent_frac < 0.55:
                    continue

                bg_y0, bg_y1 = max(0, ly0 - 18), min(ch, ly1 + 18)
                bg_x0, bg_x1 = max(0, lx0 - 36), min(cw, lx1 + 36)
                bg_patch = mean_gray[band_name][bg_y0:bg_y1, bg_x0:bg_x1]
                bg_st = stable[bg_y0:bg_y1, bg_x0:bg_x1] == 0
                corner_bg_med = float(np.median(bg_patch[bg_st])) if bg_st.any() else float(np.median(mean_gray[band_name]))

                sub_mean = float(np.median(mean_gray[band_name][ly0:ly1, lx0:lx1][sub_mask]))
                contrast = (sub_mean - corner_bg_med) if polarity == "bright" else (corner_bg_med - sub_mean)
                if contrast < 12.0:
                    continue
                eff_area = min(total_area, 12000)
                score = (
                    eff_area
                    * (0.5 + consistent_frac)
                    * (1.0 + 0.08 * min(len(cl), 12))
                    * max(1.0, contrast / 20.0)
                )
                cand = (score, cname, (gx0, gy0, gw, gh), polarity, stable[ly0:ly1, lx0:lx1].copy())
                if best is None or cand[0] > best[0]:
                    best = cand

    if best is None:
        return None
    _, cname, box, polarity, rough_mask = best
    return cname, box, polarity, rough_mask


def _infer_corner(box: tuple[int, int, int, int], width: int, height: int) -> str:
    """Infer nearest corner label for a user-provided bounding box."""
    cx = box[0] + box[2] * 0.5
    cy = box[1] + box[3] * 0.5
    return ("T" if cy < height * 0.5 else "B") + ("L" if cx < width * 0.5 else "R")


def _plan_strip_and_pad(
    box: tuple[int, int, int, int],
    width: int,
    height: int,
    cfg: dict[str, Any],
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
    """Compute tight padded repair ROI (pad_box) and wider motion strip (strip_box)."""
    bx, by, bw, bh = box
    tcfg = cfg["temporal"]
    pm = int(tcfg["pad_margin"])
    px0 = max(0, bx - pm)
    py0 = max(0, by - pm)
    px1 = min(width, bx + bw + pm)
    py1 = min(height, by + bh + pm)

    sx_pad = max(int(tcfg["strip_pad_x"]), int(bw * 1.1))
    sy_pad = max(int(tcfg["strip_pad_y"]), int(bh * 2.4))
    cx = bx + bw * 0.5
    cy = by + bh * 0.5
    if 0.28 * width <= cx <= 0.72 * width:
        half_x = max(sx_pad // 2, int(bw * 0.9), 220)
        sx0 = max(0, px0 - half_x)
        sx1 = min(width, px1 + half_x)
    else:
        sx0 = max(0, px0 - sx_pad) if cx > width * 0.5 else max(0, px0 - 60)
        sx1 = min(width, px1 + 60) if cx > width * 0.5 else min(width, px1 + sx_pad)
    if sx1 - sx0 < min(width, bw + sx_pad):
        sx0 = max(0, min(px0 - sx_pad // 2, width - (bw + sx_pad)))
        sx1 = min(width, sx0 + bw + sx_pad)

    if 0.25 * height <= cy <= 0.75 * height:
        half_y = max(sy_pad // 2, 120)
        sy0 = max(0, py0 - half_y)
        sy1 = min(height, py1 + half_y)
    else:
        sy0 = max(0, py0 - sy_pad) if cy > height * 0.5 else max(0, py0 - 30)
        sy1 = min(height, py1 + 30) if cy > height * 0.5 else min(height, py1 + sy_pad)
    if sy1 - sy0 < min(height, bh + sy_pad):
        sy0 = max(0, min(py0 - sy_pad // 2, height - (bh + sy_pad)))
        sy1 = min(height, sy0 + bh + sy_pad)

    # Guarantee pad_box is strictly inside strip_box
    sx0, sy0 = min(sx0, px0), min(sy0, py0)
    sx1, sy1 = max(sx1, px1), max(sy1, py1)
    return (px0, py0, px1 - px0, py1 - py0), (sx0, sy0, sx1 - sx0, sy1 - sy0)


def _calibrate_alpha_and_motion(
    video_path: str,
    meta: VideoMeta,
    pad_box: tuple[int, int, int, int],
    strip_box: tuple[int, int, int, int],
    rough_mask_in_pad: np.ndarray | None,
    polarity: str,
    cfg: dict[str, Any],
) -> tuple[bool, float, float, np.ndarray, np.ndarray, np.ndarray, float, float, float]:
    """Calibrate per-pixel alpha, watermark color and clean-region camera motion."""
    dcfg = cfg["detection"]
    px, py, pw, ph = pad_box
    sx, sy, sw, sh = strip_box

    n_alpha = min(meta.nb_frames or 300, int(dcfg["alpha_frames_cap"]))
    sample_idx = _sample_frame_indices(meta.nb_frames or n_alpha, n_alpha)
    frames = _read_sampled_frames(video_path, sample_idx)
    if len(frames) < 4:
        empty_m = np.zeros((ph, pw), dtype=bool)
        if rough_mask_in_pad is not None:
            empty_m = rough_mask_in_pad > 0
        return False, 0.0, 0.0, np.zeros((ph, pw), np.float32), empty_m, np.array([250, 250, 250], np.float32), 0.0, 0.0, 0.0

    # Measure motion inside strip outside pad_box
    pad_rel_y0, pad_rel_y1 = py - sy, py + ph - sy
    pad_rel_x0, pad_rel_x1 = px - sx, px + pw - sx
    # Pick largest clean vertical band (below pad if top corner, above pad if bottom corner)
    if pad_rel_y0 <= sh - pad_rel_y1:
        my0, my1 = min(sh - 32, pad_rel_y1 + 6), sh
    else:
        my0, my1 = 0, max(32, pad_rel_y0 - 6)
    mx0, mx1 = 0, sw

    shifts_dx, shifts_dy, step_mags = [0.0], [0.0], []
    prev_g = cv2.cvtColor(frames[0][sy + my0:sy + my1, sx + mx0:sx + mx1], cv2.COLOR_BGR2GRAY).astype(np.float32)
    for f in frames[1:]:
        cur_g = cv2.cvtColor(f[sy + my0:sy + my1, sx + mx0:sx + mx1], cv2.COLOR_BGR2GRAY).astype(np.float32)
        (dx, dy), resp = cv2.phaseCorrelate(prev_g, cur_g)
        if resp < 0.15 or float(np.mean(np.abs(cur_g - prev_g))) > 28.0:
            dx, dy = 0.0, 0.0
        shifts_dx.append(float(dx))
        shifts_dy.append(float(dy))
        step_mags.append(float(np.hypot(dx, dy)))
        prev_g = cur_g

    cum_x = np.cumsum(shifts_dx)
    cum_y = np.cumsum(shifts_dy)
    pan_range = float(max(np.ptp(cum_x), np.ptp(cum_y)))
    med_step = float(np.median(step_mags)) if step_mags else 0.0
    moving_ratio = float(np.mean(np.array(step_mags) > 0.8)) if step_mags else 0.0

    # Statistical alpha + tight stroke extraction inside pad_box
    pad_stack = np.stack([f[py:py + ph, px:px + pw] for f in frames], axis=0).astype(np.float32)
    f_means = pad_stack.mean(axis=(1, 2, 3))
    if polarity == "dark":
        informative = pad_stack[f_means > 65.0] if int((f_means > 65.0).sum()) >= 4 else pad_stack
    else:
        informative = (
            pad_stack[f_means < 125.0]
            if int((f_means < 125.0).sum()) >= 4
            else (pad_stack[f_means < 175.0] if int((f_means < 175.0).sum()) >= 4 else pad_stack)
        )
    med_img = np.median(informative, axis=0).astype(np.float32)
    mean_img = informative.mean(axis=0)
    std_img = pad_stack.std(axis=0)
    del pad_stack, informative

    med_gray = med_img.mean(axis=2)
    is_grid = _detect_periodic_grid(med_gray)
    kmorph = max(13, min(41, (min(pw, ph) // 4) | 1))
    if is_grid and min(pw, ph) >= 60:
        kmorph = max(kmorph, 31)
    kern_m = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kmorph, kmorph))
    med_bg_src = cv2.GaussianBlur(med_img, (7, 7), 1.8) if is_grid else cv2.GaussianBlur(med_img, (5, 5), 1.0)
    med_fg_src = cv2.GaussianBlur(med_img, (7, 7), 1.8) if is_grid else med_img
    bg_open = np.stack([cv2.morphologyEx(med_bg_src[:, :, c], cv2.MORPH_OPEN, kern_m) for c in range(3)], axis=2)
    bg_close = np.stack([cv2.morphologyEx(med_bg_src[:, :, c], cv2.MORPH_CLOSE, kern_m) for c in range(3)], axis=2)
    res_b = np.maximum(0.0, (med_fg_src - bg_open).mean(axis=2))
    res_d = np.maximum(0.0, (bg_close - med_fg_src).mean(axis=2))
    if polarity == "dark":
        morph_res = res_d
    elif polarity == "bright":
        morph_res = res_b
    else:
        morph_res = res_b if float(res_b.max()) >= float(res_d.max()) else res_d

    kblur = max(31, (min(pw, ph) // 3) | 1)
    std_blur = cv2.GaussianBlur(std_img, (kblur, kblur), 0)
    bg_has_variance = float(np.median(std_blur)) > 6.5 and pan_range >= 18.0

    p98 = float(np.percentile(morph_res, 98)) if morph_res.size else 0.0
    stroke_thr = max(4.2, min(9.5, p98 * 0.13))
    morph_core = (morph_res >= stroke_thr).astype(np.uint8)
    if is_grid:
        std_g = std_img.mean(axis=2)
        std_bg_val = float(np.percentile(std_g, 75)) if std_g.size else 0.0
        if std_bg_val > 15.0:
            low_var = np.clip(1.0 - std_g / max(std_bg_val, 1.0), 0.0, 1.0)
            grid_thr = max(stroke_thr, p98 * 0.25)
            grid_core = ((morph_res >= grid_thr) & (low_var >= 0.16)).astype(np.uint8)
            if int(grid_core.sum()) >= 25:
                morph_core = grid_core

    if rough_mask_in_pad is not None:
        gate = cv2.dilate((rough_mask_in_pad > 0).astype(np.uint8), np.ones((7, 7), np.uint8))
        gated = (morph_core & gate).astype(np.uint8)
        if int(gated.sum()) >= 20:
            stat_core = gated
        else:
            stat_core = (rough_mask_in_pad > 0).astype(np.uint8)
    else:
        stat_core = morph_core.copy()
        stat_core[:3, :] = 0
        stat_core[-3:, :] = 0
        stat_core[:, :3] = 0
        stat_core[:, -3:] = 0

    nlab, labels, stats, _ = cv2.connectedComponentsWithStats(stat_core)
    clean_core = np.zeros_like(stat_core)
    for i in range(1, nlab):
        if stats[i, cv2.CC_STAT_AREA] >= 6:
            clean_core[labels == i] = 1

    if not clean_core.any() and rough_mask_in_pad is not None:
        clean_core = (rough_mask_in_pad > 0).astype(np.uint8)

    mask_aa = cv2.dilate(clean_core, np.ones((3, 3), np.uint8), iterations=1)
    mask_bg_hole = cv2.dilate(clean_core, np.ones((5, 5), np.uint8), iterations=1)

    if not bg_has_variance:
        wm_mask = mask_aa > 0
        alpha = np.clip(morph_res / max(p98, 25.0), 0.0, 0.88).astype(np.float32) * wm_mask.astype(np.float32)
        if float(alpha.max()) < 0.25:
            alpha = wm_mask.astype(np.float32) * 0.80
        w_vec = np.array([250.0, 250.0, 250.0], dtype=np.float32)
        return False, float(alpha.max()), 0.80, alpha, wm_mask, w_vec, pan_range, med_step, moving_ratio

    mean_bg = harmonic_inpaint(mean_img, mask_bg_hole, iters=300)
    std_bg = harmonic_inpaint(std_img, mask_bg_hole, iters=300)
    alpha_std = 1.0 - np.clip(std_img.mean(axis=2) / (std_bg.mean(axis=2) + 1e-5), 0.05, 1.0)

    high_a = (alpha_std > 0.42) & (clean_core > 0)
    if high_a.sum() < 20:
        high_a = (alpha_std > 0.22) & (mask_aa > 0)

    if high_a.sum() >= 10:
        alpha_w_raw = mean_img - (1.0 - alpha_std[:, :, None]) * mean_bg
        w_vec = np.median(alpha_w_raw[high_a] / alpha_std[high_a, None], axis=0).astype(np.float32)
        w_vec = np.clip(w_vec, 0.0, 255.0)
        denom = w_vec[None, None, :] - mean_bg
        safe_denom = np.where(np.abs(denom) < 20.0, np.where(denom >= 0, 20.0, -20.0), denom)
        alpha = np.mean((mean_img - mean_bg) / safe_denom, axis=2)
        alpha = np.clip(alpha, 0.0, 0.95) * (mask_aa > 0).astype(np.float32)
        alpha[alpha < 0.025] = 0.0
    else:
        w_vec = np.array([250.0, 250.0, 250.0], dtype=np.float32)
        alpha = (mask_aa > 0).astype(np.float32) * 0.7

    base_stroke = ((alpha >= 0.035) & (clean_core > 0)).astype(np.uint8) | clean_core
    wm_mask = cv2.dilate(base_stroke, np.ones((3, 3), np.uint8), iterations=1) > 0

    core_vals = alpha_std[(alpha > 0.30) & (mask_aa > 0)]
    med_core_a = float(np.median(core_vals)) if core_vals.size else float(alpha.max())
    is_semi = bool(med_core_a < 0.93 and (alpha > 0.10).sum() >= 20)
    return is_semi, float(alpha.max()), med_core_a, alpha.astype(np.float32), wm_mask, w_vec, pan_range, med_step, moving_ratio


def _load_image_unicode(path: str | Path) -> np.ndarray | None:
    buf = np.fromfile(str(path), dtype=np.uint8)
    if buf.size == 0:
        return None
    return cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)


def _highpass(gray: np.ndarray, ksize: int = 31) -> np.ndarray:
    k = max(9, int(ksize) | 1)
    g = gray.astype(np.float32)
    return g - cv2.GaussianBlur(g, (k, k), 0)


def _grad_mag(gray: np.ndarray) -> np.ndarray:
    gx = cv2.Sobel(gray.astype(np.float32), cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray.astype(np.float32), cv2.CV_32F, 0, 1, ksize=3)
    return cv2.magnitude(gx, gy)


def _extract_local_glyph_mask(
    grays: list[np.ndarray],
    rx0: int,
    ry0: int,
    rw: int,
    rh: int,
    width: int,
    height: int,
    cfg: dict[str, Any],
) -> tuple[str, tuple[int, int, int, int], np.ndarray] | None:
    """Refine tight watermark glyph strokes inside an already-localized ROI."""
    if rw < 8 or rh < 8 or not grays:
        return None
    stack = np.stack([g[ry0:ry0 + rh, rx0:rx0 + rw].astype(np.float32) for g in grays], axis=0)
    med_g = np.median(stack, axis=0)
    std_g = np.std(stack, axis=0)
    is_grid = _detect_periodic_grid(med_g)

    if is_grid:
        med_s = cv2.GaussianBlur(med_g, (9, 9), 2.2)
        ksz_loc = max(21, min(41, (min(rw, rh) // 3) | 1))
        kern_loc = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ksz_loc, ksz_loc))
        res_b = np.maximum(0.0, med_s - cv2.morphologyEx(med_s, cv2.MORPH_OPEN, kern_loc))
        res_d = np.maximum(0.0, cv2.morphologyEx(med_s, cv2.MORPH_CLOSE, kern_loc) - med_s)
        std_bg = float(np.percentile(std_g, 75)) if std_g.size else 0.0
        low_var = np.clip(1.0 - std_g / max(std_bg, 1.0), 0.0, 1.0) if std_bg > 15.0 else np.ones_like(med_g)
        roi_bg = float(np.median(med_s))
        refined = None
        for pol, res in (("bright", res_b), ("dark", res_d)):
            p98 = float(np.percentile(res, 98)) if res.size else 0.0
            thr = max(14.0, p98 * 0.28)
            st_raw = ((res >= thr) & (low_var >= 0.18)).astype(np.uint8)
            nlab, labels, stats, _ = cv2.connectedComponentsWithStats(st_raw, 8)
            st = np.zeros_like(st_raw)
            for i in range(1, nlab):
                if stats[i, cv2.CC_STAT_AREA] >= 18:
                    st[labels == i] = 1
            st = cv2.morphologyEx(st, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
            if int(st.sum()) < 30:
                continue
            ys, xs = np.where(st > 0)
            sub_mean = float(np.median(med_s[st > 0]))
            con = (sub_mean - roi_bg) if pol == "bright" else (roi_bg - sub_mean)
            if con < 8.0 and refined is not None:
                continue
            lx0, ly0, lx1, ly1 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
            cand = (con * np.sqrt(float(st.sum())), pol, (rx0 + lx0, ry0 + ly0, lx1 - lx0, ly1 - ly0), st[ly0:ly1, lx0:lx1].copy())
            if refined is None or cand[0] > refined[0]:
                refined = cand
        if refined is not None:
            _, polarity, box, rough_local = refined
            return polarity, box, rough_local

    ksz = max(13, int(min(width, height) * 0.025) | 1)
    kern = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ksz, ksz))
    thr_local = max(12, int(cfg["detection"]["morph_thresh"]) - 6)
    acc_b = np.zeros((rh, rw), dtype=np.float32)
    acc_d = np.zeros((rh, rw), dtype=np.float32)
    val_b = np.zeros((rh, rw), dtype=np.float32)
    val_d = np.zeros((rh, rw), dtype=np.float32)
    sum_roi = np.zeros((rh, rw), dtype=np.float32)
    for g in grays:
        roi = g[ry0:ry0 + rh, rx0:rx0 + rw]
        sum_roi += roi.astype(np.float32)
        bg_o = cv2.morphologyEx(roi, cv2.MORPH_OPEN, kern)
        bg_c = cv2.morphologyEx(roi, cv2.MORPH_CLOSE, kern)
        acc_b += ((roi.astype(np.int16) - bg_o.astype(np.int16)) > thr_local)
        acc_d += ((bg_c.astype(np.int16) - roi.astype(np.int16)) > thr_local)
        val_b += (bg_o < 195)
        val_d += (bg_c > 60)

    ng = len(grays)
    roi_mean = sum_roi / float(ng)
    roi_bg = float(np.median(roi_mean))
    refined = None
    for pol, acc, vmap in (("bright", acc_b, val_b), ("dark", acc_d, val_d)):
        eff_ng = np.maximum(3.0, vmap)
        min_abs = max(3.0, ng * 0.30)
        st = ((acc >= eff_ng * 0.60) & (acc >= min_abs)).astype(np.uint8)
        st = cv2.morphologyEx(st, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        if st.sum() < 25:
            continue
        ys, xs = np.where(st > 0)
        sub_mean = float(np.median(roi_mean[st > 0]))
        con = (sub_mean - roi_bg) if pol == "bright" else (roi_bg - sub_mean)
        if con < 6.0 and refined is not None:
            continue
        lx0, ly0, lx1, ly1 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
        cand = (con, pol, (rx0 + lx0, ry0 + ly0, lx1 - lx0, ly1 - ly0), st[ly0:ly1, lx0:lx1].copy())
        if refined is None or cand[0] > refined[0]:
            refined = cand

    if refined is None:
        return None
    _, polarity, box, rough_local = refined
    return polarity, box, rough_local


def locate_box_from_template(
    video_path: str | Path,
    template_path: str | Path,
    meta: VideoMeta,
    cfg: dict[str, Any],
    min_score: float = 0.25,
    return_frames: bool = False,
):
    """Locate watermark box in video by multi-scale high-pass matching against a user image."""
    raw = _load_image_unicode(template_path)
    if raw is None:
        raise ValueError(f"无法读取水印图片: {template_path}")
    if raw.ndim == 2:
        tpl_gray = raw.astype(np.float32)
    elif raw.shape[2] == 4:
        alpha_ch = raw[:, :, 3].astype(np.float32) / 255.0
        bgr_f = raw[:, :, :3].astype(np.float32)
        if alpha_ch.min() < 0.99 and alpha_ch.max() > 0.05:
            # Composite transparent PNG onto neutral gray so glyph contrast stays strong
            comp = bgr_f * alpha_ch[:, :, None] + 128.0 * (1.0 - alpha_ch[:, :, None])
            tpl_gray = cv2.cvtColor(np.clip(comp, 0, 255).astype(np.uint8), cv2.COLOR_BGR2GRAY).astype(np.float32)
        else:
            tpl_gray = cv2.cvtColor(raw[:, :, :3], cv2.COLOR_BGR2GRAY).astype(np.float32)
    else:
        tpl_gray = cv2.cvtColor(raw, cv2.COLOR_BGR2GRAY).astype(np.float32)

    th, tw = tpl_gray.shape[:2]
    if tw < 8 or th < 8:
        raise ValueError("上传的水印图片尺寸过小")

    n_samp = min(meta.nb_frames or 16, 16)
    sample_idx = _sample_frame_indices(meta.nb_frames or n_samp, n_samp)
    frames = _read_sampled_frames(str(video_path), sample_idx)
    if not frames:
        raise RuntimeError(f"无法读取视频帧: {video_path}")

    grays = [cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in frames]
    mean_g = np.mean([g.astype(np.float32) for g in grays], axis=0)
    mean_hp = _highpass(mean_g, 31)

    coarse_scales = (0.40, 0.48, 0.56, 0.66, 0.76, 0.86, 0.95, 1.0, 1.08, 1.18, 1.30, 1.45, 1.65, 1.85)
    use_ds = max(meta.width, meta.height) > 1000
    ds = 0.5 if use_ds else 1.0
    search_hp = cv2.resize(mean_hp, (0, 0), fx=ds, fy=ds, interpolation=cv2.INTER_AREA) if use_ds else mean_hp

    def _search(field: np.ndarray, tpl_src: np.ndarray, scales: tuple[float, ...], scale_mul: float, hp_mode: bool):
        fh, fw = field.shape[:2]
        best_res = None
        for sc in scales:
            nw = int(round(tw * sc * scale_mul))
            nh = int(round(th * sc * scale_mul))
            if nw < 12 or nh < 10 or nw >= fw or nh >= fh:
                continue
            rtpl = cv2.resize(tpl_src, (nw, nh), interpolation=cv2.INTER_AREA if sc * scale_mul < 1.0 else cv2.INTER_CUBIC)
            feat = _highpass(rtpl, max(9, min(nw, nh) // 2)) if hp_mode else _grad_mag(rtpl)
            if float(feat.std()) < 1e-4:
                continue
            res = cv2.matchTemplate(field, feat, cv2.TM_CCOEFF_NORMED)
            _, mval, _, mloc = cv2.minMaxLoc(res)
            if best_res is None or mval > best_res[0]:
                best_res = (float(mval), sc, mloc[0], mloc[1], nw, nh)
        return best_res

    coarse = _search(search_hp, tpl_gray, coarse_scales, ds, hp_mode=True)
    fine_scales = coarse_scales
    if coarse is not None:
        cs = coarse[1]
        fine_scales = tuple(round(cs + d, 3) for d in (-0.08, -0.05, -0.025, 0.0, 0.025, 0.05, 0.08))
    best = _search(mean_hp, tpl_gray, fine_scales, 1.0, hp_mode=True)

    if best is None or best[0] < min_score:
        mean_grad = _grad_mag(mean_g)
        search_grad = cv2.resize(mean_grad, (0, 0), fx=ds, fy=ds, interpolation=cv2.INTER_AREA) if use_ds else mean_grad
        cg = _search(search_grad, tpl_gray, coarse_scales, ds, hp_mode=False)
        f_scales = tuple(round(cg[1] + d, 3) for d in (-0.06, -0.03, 0.0, 0.03, 0.06)) if cg else coarse_scales
        best_g = _search(mean_grad, tpl_gray, f_scales, 1.0, hp_mode=False)
        if best is None or (best_g is not None and best_g[0] > best[0]):
            best = best_g

    if best is None or best[0] < min_score:
        sc_txt = f"{best[0]:.2f}" if best else "0.00"
        raise ValueError(f"未在视频画面中匹配到上传的水印图（最高相似度 {sc_txt} < {min_score:.2f}）")

    score, _, mx, my, mw, mh = best
    # Refine tight watermark glyph box inside matched template region
    pad = 10
    rx0 = max(0, mx - pad)
    ry0 = max(0, my - pad)
    rx1 = min(meta.width, mx + mw + pad)
    ry1 = min(meta.height, my + mh + pad)
    refined = _extract_local_glyph_mask(grays, rx0, ry0, rx1 - rx0, ry1 - ry0, meta.width, meta.height, cfg)

    if refined is not None:
        polarity, box, rough_local = refined
    else:
        polarity = "unknown"
        box = (mx, my, mw, mh)
        rough_local = None

    cname = _infer_corner(box, meta.width, meta.height)
    if return_frames:
        return cname, box, polarity, rough_local, score, frames
    return cname, box, polarity, rough_local, score


def _estimate_motion_only(
    frames: list[np.ndarray],
    pad_box: tuple[int, int, int, int],
    strip_box: tuple[int, int, int, int],
) -> tuple[float, float, float]:
    """Fast camera-pan estimate over preloaded sampled frames without full alpha stack."""
    if len(frames) < 4:
        return 0.0, 0.0, 0.0
    px, py, pw, ph = pad_box
    sx, sy, sw, sh = strip_box
    pad_rel_y0, pad_rel_y1 = py - sy, py + ph - sy
    if pad_rel_y0 <= sh - pad_rel_y1:
        my0, my1 = min(sh - 32, pad_rel_y1 + 6), sh
    else:
        my0, my1 = 0, max(32, pad_rel_y0 - 6)
    shifts_dx, shifts_dy, step_mags = [0.0], [0.0], []
    prev_g = cv2.cvtColor(frames[0][sy + my0:sy + my1, sx:sx + sw], cv2.COLOR_BGR2GRAY).astype(np.float32)
    for f in frames[1:]:
        cur_g = cv2.cvtColor(f[sy + my0:sy + my1, sx:sx + sw], cv2.COLOR_BGR2GRAY).astype(np.float32)
        (dx, dy), resp = cv2.phaseCorrelate(prev_g, cur_g)
        if resp < 0.15 or float(np.mean(np.abs(cur_g - prev_g))) > 28.0:
            dx, dy = 0.0, 0.0
        shifts_dx.append(float(dx))
        shifts_dy.append(float(dy))
        step_mags.append(float(np.hypot(dx, dy)))
        prev_g = cur_g
    cum_x, cum_y = np.cumsum(shifts_dx), np.cumsum(shifts_dy)
    return (
        float(max(np.ptp(cum_x), np.ptp(cum_y))),
        float(np.median(step_mags)) if step_mags else 0.0,
        float(np.mean(np.array(step_mags) > 0.8)) if step_mags else 0.0,
    )


def analyze_watermark(
    meta: VideoMeta,
    cfg: dict[str, Any],
    manual_box: tuple[int, int, int, int] | None = None,
    template_path: str | Path | None = None,
    quick: bool = False,
) -> WatermarkAnalysis:
    """Detect watermark region (unless manual_box/template_path is supplied), calibrate alpha and pick route."""
    dcfg = cfg["detection"]
    rcfg = cfg["routing"]
    template_score = 0.0
    pre_frames: list[np.ndarray] | None = None

    if manual_box is not None:
        box = manual_box
        corner = _infer_corner(box, meta.width, meta.height)
        polarity = "unknown"
        rough_local = None
        # Refine stroke mask inside manual_box so clean pixels between glyphs stay untouched
        bx, by, bw, bh = box
        n_samp = min(meta.nb_frames or 12, 12)
        s_idx = _sample_frame_indices(meta.nb_frames or n_samp, n_samp)
        s_frames = _read_sampled_frames(meta.path, s_idx)
        if s_frames:
            s_grays = [cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in s_frames]
            rx0 = max(0, bx)
            ry0 = max(0, by)
            rx1 = min(meta.width, bx + bw)
            ry1 = min(meta.height, by + bh)
            refined = _extract_local_glyph_mask(
                s_grays, rx0, ry0, rx1 - rx0, ry1 - ry0, meta.width, meta.height, cfg
            )
            if refined is not None:
                polarity, rbox, rough_local = refined
                # Only tighten manual_box if extracted glyphs span a substantial share of the box
                if rbox[2] >= max(16, int(bw * 0.45)) and rbox[3] >= max(10, int(bh * 0.35)):
                    box = rbox
                else:
                    rough_local = None
            if quick:
                pre_frames = s_frames
    elif template_path is not None:
        res_tpl = locate_box_from_template(
            meta.path, template_path, meta, cfg, return_frames=quick
        )
        if quick:
            corner, box, polarity, rough_local, template_score, pre_frames = res_tpl
        else:
            corner, box, polarity, rough_local, template_score = res_tpl
    else:
        sample_idx = _sample_frame_indices(meta.nb_frames or 24, int(dcfg["sample_frames"]))
        sample_frames = _read_sampled_frames(meta.path, sample_idx)
        found = _detect_corner_box(sample_frames, meta.width, meta.height, cfg)
        if found is None:
            return WatermarkAnalysis(
                detected=False,
                corner="",
                box=(0, 0, 0, 0),
                pad_box=(0, 0, 0, 0),
                strip_box=(0, 0, 0, 0),
                is_semitransparent=False,
                has_motion=False,
                recommended_route="none",
                polarity="none",
                max_alpha=0.0,
                median_core_alpha=0.0,
                wm_color_bgr=[0.0, 0.0, 0.0],
                pan_range_px=0.0,
                median_step_px=0.0,
                moving_ratio=0.0,
            )
        corner, box, polarity, rough_local = found
        if quick:
            pre_frames = sample_frames

    pad_box, strip_box = _plan_strip_and_pad(box, meta.width, meta.height, cfg)
    bx, by, bw, bh = box
    px, py, pw, ph = pad_box
    rough_in_pad = None
    if rough_local is not None:
        rough_in_pad = np.zeros((ph, pw), dtype=np.uint8)
        ry0, rx0 = by - py, bx - px
        rough_in_pad[ry0:ry0 + bh, rx0:rx0 + bw] = rough_local
    elif manual_box is not None or template_path is not None:
        rough_in_pad = np.zeros((ph, pw), dtype=np.uint8)
        rough_in_pad[by - py:by - py + bh, bx - px:bx - px + bw] = 1

    if quick and pre_frames is not None:
        pan_range, med_step, moving_ratio = _estimate_motion_only(pre_frames, pad_box, strip_box)
        is_semi = True
        max_a, med_a = 0.75, 0.70
        alpha_pad = np.zeros((ph, pw), np.float32)
        wm_mask_pad = (rough_in_pad > 0) if rough_in_pad is not None else np.zeros((ph, pw), bool)
        w_vec = np.array([245.0, 245.0, 245.0], np.float32)
    else:
        is_semi, max_a, med_a, alpha_pad, wm_mask_pad, w_vec, pan_range, med_step, moving_ratio = _calibrate_alpha_and_motion(
            meta.path, meta, pad_box, strip_box, rough_in_pad, polarity, cfg
        )

    has_motion = pan_range >= float(dcfg["min_pan_px"]) and moving_ratio >= 0.15
    mode = (rcfg.get("mode") or "auto").lower()
    if mode in ("temporal", "lama", "unblend"):
        route = mode
    else:
        route = "temporal" if has_motion else "lama"

    return WatermarkAnalysis(
        detected=True,
        corner=corner,
        box=box,
        pad_box=pad_box,
        strip_box=strip_box,
        is_semitransparent=is_semi,
        has_motion=has_motion,
        recommended_route=route,
        polarity=polarity,
        max_alpha=max_a,
        median_core_alpha=med_a,
        wm_color_bgr=[round(float(c), 1) for c in w_vec],
        pan_range_px=round(pan_range, 2),
        median_step_px=round(med_step, 3),
        moving_ratio=round(moving_ratio, 3),
        alpha_pad=alpha_pad,
        wm_mask_pad=wm_mask_pad,
        wm_color_vec=w_vec,
        template_score=round(float(template_score), 3),
    )
