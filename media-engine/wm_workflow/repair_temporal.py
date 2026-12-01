"""Stage 3A: Hybrid temporal watermark repair (Homography + DIS flow + Harmonic bias + LaMa fallback)."""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

import cv2
import numpy as np

from .detector import WatermarkAnalysis
from .probe import VideoMeta
from .repair_lama import get_lama_inpainter

log = logging.getLogger(__name__)


def _harmonic_bias_correct(
    warped_pad: np.ndarray,
    dst_pad: np.ndarray,
    clean_pad_mask: np.ndarray,
) -> np.ndarray:
    """Smoothly transfer local exposure/illumination differences from clean border pixels."""
    if not clean_pad_mask.any():
        return warped_pad
    diff = dst_pad - warped_pad
    valid_f = clean_pad_mask.astype(np.float32)[..., None]
    b_num = cv2.GaussianBlur(diff * valid_f, (41, 41), 12.0)
    b_den = cv2.GaussianBlur(valid_f, (41, 41), 12.0)
    if b_den.ndim == 2:
        b_den = b_den[..., None]
    return np.clip(warped_pad + b_num / np.maximum(b_den, 1e-4), 0.0, 255.0)


def _is_valid_similarity(m: np.ndarray, min_scale: float = 0.96, max_scale: float = 1.04, max_deg: float = 3.5) -> bool:
    """Verify a 2x3 affine matrix is a near-rigid translation/scale without wild skew or rotation."""
    if m is None or m.shape != (2, 3) or not np.all(np.isfinite(m)):
        return False
    sx = float(np.hypot(m[0, 0], m[1, 0]))
    sy = float(np.hypot(m[0, 1], m[1, 1]))
    if not (min_scale <= sx <= max_scale and min_scale <= sy <= max_scale and abs(sx - sy) <= 0.025):
        return False
    ang = abs(float(np.degrees(np.arctan2(m[1, 0], m[0, 0]))))
    return ang <= max_deg


def _compute_motion_chain(
    grays: list[np.ndarray],
    clean_mask_strip: np.ndarray,
) -> tuple[list[np.ndarray], list[np.ndarray], np.ndarray, np.ndarray, np.ndarray]:
    """Build shot-segmented per-frame affine motion chain in strip coordinates and cumulative trajectory."""
    n = len(grays)
    sh, sw = grays[0].shape[:2]
    clean_bool = clean_mask_strip > 0
    shot_ids = np.zeros(n, dtype=np.int32)
    h_step = [np.eye(3, dtype=np.float32)]
    cur_shot = 0

    for k in range(1, n):
        g_prev = grays[k - 1]
        g_cur = grays[k]
        diff_abs = np.abs(g_cur[clean_bool].astype(np.float32) - g_prev[clean_bool].astype(np.float32))
        mean_diff = float(np.mean(diff_abs)) if diff_abs.size else 0.0
        p90_diff = float(np.percentile(diff_abs, 90)) if diff_abs.size else 0.0
        luma_jump = abs(float(g_cur[clean_bool].mean()) - float(g_prev[clean_bool].mean())) if diff_abs.size else 0.0

        # Hard-reject unmistakable flash/scene cuts; verify moderate diffs via motion-compensated residual
        is_cut = (luma_jump > 18.0) or (mean_diff > 32.0)
        h = np.eye(3, dtype=np.float32)
        matched = False
        if not is_cut:
            pts1 = cv2.goodFeaturesToTrack(g_prev, 240, 0.01, 12, mask=clean_mask_strip)
            if pts1 is not None and len(pts1) >= 14:
                pts2, st, _ = cv2.calcOpticalFlowPyrLK(g_prev, g_cur, pts1, None, winSize=(21, 21), maxLevel=3)
                good = st.ravel() == 1
                if good.sum() >= 12:
                    m, inl = cv2.estimateAffinePartial2D(
                        pts1[good], pts2[good], method=cv2.RANSAC, ransacReprojThreshold=1.8
                    )
                    if m is not None and inl is not None and int(inl.sum()) >= 10 and _is_valid_similarity(m):
                        w_gp = cv2.warpAffine(g_prev, m, (sw, sh))
                        w_mk = cv2.warpAffine(clean_mask_strip, m, (sw, sh), flags=cv2.INTER_NEAREST) > 0
                        ov = w_mk & clean_bool
                        aligned_mae = (
                            float(np.mean(np.abs(g_cur[ov].astype(np.float32) - w_gp[ov].astype(np.float32))))
                            if int(ov.sum()) >= 200
                            else mean_diff
                        )
                        if aligned_mae < 5.5 and luma_jump <= 12.0:
                            h[:2, :] = m
                            matched = True
                        else:
                            is_cut = True
        if not is_cut and not matched:
            is_cut = (mean_diff > 9.5) or (p90_diff > 24.0 and mean_diff > 6.5) or (luma_jump > 6.0)
        if is_cut:
            cur_shot += 1
            h = np.eye(3, dtype=np.float32)
        shot_ids[k] = cur_shot
        h_step.append(h)

    h_from_0 = [np.eye(3, dtype=np.float64)]
    for k in range(1, n):
        if shot_ids[k] != shot_ids[k - 1]:
            h_from_0.append(np.eye(3, dtype=np.float64))
        else:
            h_from_0.append(h_step[k].astype(np.float64) @ h_from_0[-1])

    h_to_0: list[np.ndarray] = []
    for h in h_from_0:
        try:
            h_to_0.append(np.linalg.inv(h))
        except np.linalg.LinAlgError:
            h_to_0.append(np.linalg.pinv(h))

    center = np.array([sw * 0.5, sh * 0.5, 1.0], dtype=np.float64)
    traj_x = np.zeros(n, dtype=np.float64)
    traj_y = np.zeros(n, dtype=np.float64)
    for k in range(n):
        p = h_to_0[k] @ center
        w = p[2] if abs(p[2]) > 1e-6 else 1.0
        traj_x[k] = p[0] / w
        traj_y[k] = p[1] / w

    return h_from_0, h_to_0, traj_x, traj_y, shot_ids


def _pick_candidates(
    t: int,
    n: int,
    traj_x: np.ndarray,
    traj_y: np.ndarray,
    shot_ids: np.ndarray,
    max_candidates: int,
    min_disp: float = 12.0,
) -> list[tuple[int, int]]:
    """Select neighbor frame indices strictly within the same shot that have sufficient camera displacement."""
    selected: list[tuple[int, int]] = []
    used: set[int] = {t}
    target_shot = int(shot_ids[t])
    lo_disp = max(7.5, float(min_disp))

    # First grab close offsets within the same shot that moved enough
    for step in (3, 6, 9, 12, 16):
        for direction in (-1, 1):
            j = t + direction * step
            if 0 <= j < n and j not in used and int(shot_ids[j]) == target_shot:
                dist = float(np.hypot(traj_x[j] - traj_x[t], traj_y[j] - traj_y[t]))
                if lo_disp <= dist <= 160.0:
                    selected.append((step, j))
                    used.add(j)
                    if len(selected) >= 3:
                        break
        if len(selected) >= 3:
            break

    # Displacement buckets within the same shot ensure coverage over slower pans
    bins = ((lo_disp, 22.0), (22.0, 48.0), (48.0, 105.0), (105.0, 195.0), (195.0, 340.0))
    max_step = min(n, 260)
    for bmin, bmax in bins:
        if bmax <= bmin:
            continue
        for direction in (-1, 1):
            for step in range(3, max_step, 3):
                j = t + direction * step
                if j < 0 or j >= n or j in used or int(shot_ids[j]) != target_shot:
                    continue
                dist = float(np.hypot(traj_x[j] - traj_x[t], traj_y[j] - traj_y[t]))
                if bmin <= dist < bmax:
                    selected.append((step, j))
                    used.add(j)
                    break

    return selected[: max_candidates + 4]


def repair_video_temporal(
    meta: VideoMeta,
    analysis: WatermarkAnalysis,
    cfg: dict[str, Any],
    frame_callback: Callable[[int, np.ndarray], None],
    progress_cb: Callable[[str, int, int], None] | None = None,
) -> dict[str, Any]:
    """Repair a video with moving camera using multi-pass temporal alignment + LaMa fallback."""
    t_start = time.time()
    tcfg = cfg["temporal"]
    sx, sy, sw, sh = analysis.strip_box
    px, py, pw, ph = analysis.pad_box
    py0, py1 = py - sy, py - sy + ph
    px0, px1 = px - sx, px - sx + pw

    assert analysis.wm_mask_pad is not None
    wm_dil = analysis.wm_mask_pad.copy()
    wm_mask_strip = np.zeros((sh, sw), dtype=bool)
    wm_mask_strip[py0:py1, px0:px1] = wm_dil
    clean_mask_strip = np.where(wm_mask_strip, 0, 255).astype(np.uint8)

    # Validation ring surrounding pad_box inside strip
    val_roi = np.zeros((sh, sw), dtype=bool)
    vy0, vy1 = max(3, py0 - 34), min(sh - 3, py1 + 34)
    vx0, vx1 = max(3, px0 - 34), min(sw - 3, px1 + 34)
    val_roi[vy0:vy1, vx0:vx1] = True
    val_roi &= ~wm_mask_strip

    # 1. Load strips into memory (much lighter than full frames)
    cap = cv2.VideoCapture(meta.path)
    if not cap.isOpened():
        raise RuntimeError(f"Failed to open video: {meta.path}")
    strips: list[np.ndarray] = []
    while True:
        ok, f = cap.read()
        if not ok:
            break
        strips.append(f[sy:sy + sh, sx:sx + sw].copy())
    cap.release()
    n = len(strips)
    if n == 0:
        raise RuntimeError(f"Video has 0 frames: {meta.path}")

    grays = [cv2.cvtColor(s, cv2.COLOR_BGR2GRAY) for s in strips]
    h_from_0, h_to_0, traj_x, traj_y, shot_ids = _compute_motion_chain(grays, clean_mask_strip)

    # Adaptive minimum displacement based on real watermark stroke thickness
    dist_tf = cv2.distanceTransform(wm_dil.astype(np.uint8), cv2.DIST_L2, 3)
    stroke_diam = float(np.percentile(dist_tf[wm_dil], 85) * 2.0) if wm_dil.any() else 6.0
    min_disp = float(np.clip(stroke_diam * 1.6, 8.0, 14.0))

    # Precompute tight-stroke Telea pads and (for semi-transparent watermarks) texture-preserving
    # unblend optical-flow guides so DIS locks onto real background texture instead of flat blur.
    wm_dil_u8 = wm_dil.astype(np.uint8) * 255
    use_ub_guide = (
        bool(tcfg.get("use_unblend_guide", True))
        and analysis.is_semitransparent
        and analysis.alpha_pad is not None
        and analysis.wm_color_vec is not None
        and analysis.median_core_alpha <= 0.80
        and analysis.alpha_pad.shape == (ph, pw)
    )
    if use_ub_guide:
        alpha_g = np.clip(analysis.alpha_pad.astype(np.float32), 0.0, 0.88)
        alpha_w_g = alpha_g[..., None] * analysis.wm_color_vec.astype(np.float32)[None, None, :]
        denom_g = np.maximum(1.0 - alpha_g[..., None], 0.22)
        te_mix_g = np.clip((alpha_g - 0.55) / 0.25, 0.0, 1.0)[..., None]

    guide_grays: list[np.ndarray] = []
    telea_pads: list[np.ndarray] = []
    for t in range(n):
        raw_pad = strips[t][py0:py1, px0:px1]
        inp = cv2.inpaint(raw_pad, wm_dil_u8, 2.5, cv2.INPAINT_TELEA)
        telea_pads.append(inp)
        g_strip = strips[t].copy()
        if use_ub_guide:
            obs_f = raw_pad.astype(np.float32)
            rec_f = np.clip((obs_f - alpha_w_g) / denom_g, 0.0, 255.0)
            g_pad = np.where(wm_dil[..., None], (1.0 - te_mix_g) * rec_f + te_mix_g * inp.astype(np.float32), obs_f)
            g_strip[py0:py1, px0:px1] = np.clip(g_pad, 0, 255).astype(np.uint8)
        else:
            g_strip[py0:py1, px0:px1] = inp
        guide_grays.append(cv2.cvtColor(g_strip, cv2.COLOR_BGR2GRAY))

    blend_m = cv2.GaussianBlur(wm_dil.astype(np.float32), (3, 3), 0.7)
    blend_m = np.maximum(blend_m, wm_dil.astype(np.float32))[..., None]
    erode_k = np.ones((3, 3), np.uint8)
    yy, xx = np.mgrid[0:sh, 0:sw].astype(np.float32)
    pad_cx = float(px0 + pw * 0.5)
    pad_cy = float(py0 + ph * 0.5)
    min_inpad_clean = max(120, int((~wm_dil).sum() * 0.42))

    dis_preset = (
        cv2.DISOPTICAL_FLOW_PRESET_MEDIUM
        if str(tcfg.get("dis_preset", "fast")).lower() == "medium"
        else cv2.DISOPTICAL_FLOW_PRESET_FAST
    )
    tls = threading.local()

    def get_dis():
        obj = getattr(tls, "dis", None)
        if obj is None:
            obj = cv2.DISOpticalFlow_create(dis_preset)
            tls.dis = obj
        return obj

    max_cands = int(tcfg["max_candidates"])
    max_mae = float(tcfg["max_mae"])

    state_num = [np.zeros((ph, pw, 3), dtype=np.float32) for _ in range(n)]
    state_den = [np.zeros((ph, pw, 1), dtype=np.float32) for _ in range(n)]
    state_cov = [np.zeros((ph, pw, 1), dtype=np.float32) for _ in range(n)]

    repaired_strips = [s.copy() for s in strips]
    repaired_valid = [clean_mask_strip.copy() for _ in range(n)]
    covs = np.zeros(n, dtype=np.float32)

    def repair_single_frame(
        t: int,
        src_strips: list[np.ndarray],
        src_grays: list[np.ndarray],
        src_masks: list[np.ndarray],
        offsets: list[int] | None,
        mae_limit: float,
    ) -> float:
        if offsets is None:
            cand_pairs = _pick_candidates(t, n, traj_x, traj_y, shot_ids, max_cands, min_disp=min_disp)
        else:
            t_shot = int(shot_ids[t])
            cand_pairs = [
                (abs(dd), t + dd)
                for dd in offsets
                if 0 <= t + dd < n
                and int(shot_ids[t + dd]) == t_shot
                and float(np.hypot(traj_x[t + dd] - traj_x[t], traj_y[t + dd] - traj_y[t])) >= min_disp
            ]
        if not cand_pairs:
            return float((state_cov[t][wm_dil, 0] > 0.5).mean()) if wm_dil.any() else 1.0

        dst_c = strips[t].astype(np.float32)
        dg_gray = guide_grays[t]
        pts_dst = cv2.goodFeaturesToTrack(grays[t], 320, 0.008, 10, mask=clean_mask_strip)
        if pts_dst is None or len(pts_dst) < 12:
            return float((state_cov[t][wm_dil, 0] > 0.5).mean()) if wm_dil.any() else 1.0

        p95_limit = max(10.5, mae_limit * 2.5)
        cands = []
        for dd, s in cand_pairs:
            src_mask = src_masks[s]
            src_img = src_strips[s]
            src_gray = src_grays[s]

            h_tries = [(h_from_0[t] @ h_to_0[s]).astype(np.float32)]
            if dd <= 16:
                pts_s, st, _ = cv2.calcOpticalFlowPyrLK(grays[t], src_gray, pts_dst, None, winSize=(31, 31), maxLevel=5)
                good = st.ravel() == 1
                if good.sum() >= 14:
                    p_t = pts_dst[good].reshape(-1, 2)
                    p_s = pts_s[good].reshape(-1, 2)
                    md, inld = cv2.estimateAffinePartial2D(p_s, p_t, method=cv2.RANSAC, ransacReprojThreshold=2.0)
                    if md is not None and inld is not None and int(inld.sum()) >= 12 and _is_valid_similarity(md):
                        hd = np.eye(3, dtype=np.float32)
                        hd[:2, :] = md.astype(np.float32)
                        h_tries.append(hd)

            best_h = None
            for h_try in h_tries:
                if not _is_valid_similarity(h_try[:2, :]):
                    continue
                w_chk = cv2.warpPerspective(src_mask, h_try, (sw, sh), flags=cv2.INTER_NEAREST)
                if wm_dil.any() and (w_chk[py0:py1, px0:px1][wm_dil] > 240).mean() < 0.15:
                    continue
                wg0 = cv2.warpPerspective(src_gray, h_try, (sw, sh))
                pts_w, st, _ = cv2.calcOpticalFlowPyrLK(grays[t], wg0, pts_dst, None, winSize=(21, 21), maxLevel=4)
                good = st.ravel() == 1
                h_fin = h_try
                if good.sum() >= 12:
                    m_res, inl = cv2.estimateAffinePartial2D(
                        pts_w[good].reshape(-1, 2), pts_dst[good].reshape(-1, 2), method=cv2.RANSAC, ransacReprojThreshold=1.8
                    )
                    if m_res is not None and inl is not None and int(inl.sum()) >= 12 and _is_valid_similarity(m_res):
                        h_res = np.eye(3, dtype=np.float32)
                        h_res[:2, :] = m_res.astype(np.float32)
                        cand_fin = h_res @ h_try
                        if _is_valid_similarity(cand_fin[:2, :]):
                            h_fin = cand_fin

                # Verify real displacement at pad center so stationary frames never warp own halo
                tx = float(h_fin[0, 0] * pad_cx + h_fin[0, 1] * pad_cy + h_fin[0, 2] - pad_cx)
                ty = float(h_fin[1, 0] * pad_cx + h_fin[1, 1] * pad_cy + h_fin[1, 2] - pad_cy)
                if float(np.hypot(tx, ty)) < min_disp:
                    continue

                warped = cv2.warpPerspective(src_img, h_fin, (sw, sh), flags=cv2.INTER_CUBIC).astype(np.float32)
                w_clean = cv2.warpPerspective(src_mask, h_fin, (sw, sh), flags=cv2.INTER_NEAREST)
                v = val_roi & (w_clean > 240)
                if v.sum() < 500:
                    continue
                bias = np.median(dst_c[v] - warped[v], axis=0)
                warped_b = np.clip(warped + bias[None, None, :], 0.0, 255.0)
                ring_diff = np.abs(warped_b[v] - dst_c[v])
                adj_mae = float(np.mean(ring_diff))
                if adj_mae >= 10.0 or float(np.percentile(ring_diff, 95)) >= p95_limit * 1.35:
                    continue

                # Also verify clean pixels inside pad_box itself (between character strokes)
                in_cln = (~wm_dil) & (w_clean[py0:py1, px0:px1] > 240)
                if int(in_cln.sum()) < min_inpad_clean:
                    continue
                pad_diff = np.abs(warped_b[py0:py1, px0:px1][in_cln] - dst_c[py0:py1, px0:px1][in_cln])
                pad_mae = float(np.mean(pad_diff))
                pad_p95 = float(np.percentile(pad_diff, 95))
                score_mae = max(adj_mae, pad_mae)
                if score_mae < 9.5 and pad_p95 < p95_limit and (best_h is None or score_mae < best_h[0]):
                    best_h = (score_mae, dd, s, warped_b, w_clean)

            if best_h is not None:
                cands.append(best_h)
                if len(cands) >= max_cands and sum(1 for c in cands if c[0] < 3.2) >= 2:
                    break

        cands.sort(key=lambda x: x[0])
        acc_num = state_num[t]
        acc_den = state_den[t]
        cov_mask = state_cov[t]
        dis = get_dis()

        for adj_mae, dd, s, warped_b, w_clean in cands[:max_cands]:
            wg_adj = cv2.cvtColor(np.clip(warped_b, 0, 255).astype(np.uint8), cv2.COLOR_BGR2GRAY)
            if (w_clean <= 240).any():
                wg_adj[w_clean <= 240] = dg_gray[w_clean <= 240]
            flow = dis.calc(dg_gray, wg_adj, None)
            mx, my = xx + flow[..., 0], yy + flow[..., 1]
            warped_d = cv2.remap(warped_b, mx, my, cv2.INTER_CUBIC)
            wclean_d = cv2.remap(w_clean, mx, my, cv2.INTER_NEAREST)
            vd = val_roi & (wclean_d > 240)
            in_cln_d = (~wm_dil) & (wclean_d[py0:py1, px0:px1] > 240)
            if vd.sum() > 450 and int(in_cln_d.sum()) >= min_inpad_clean:
                p_diff_d = np.abs(warped_d[py0:py1, px0:px1][in_cln_d] - dst_c[py0:py1, px0:px1][in_cln_d])
                dis_p95 = float(np.percentile(p_diff_d, 95))
                dis_mae = max(float(np.mean(np.abs(warped_d[vd] - dst_c[vd]))), float(np.mean(p_diff_d)))
                if dis_p95 >= p95_limit:
                    dis_mae = 999.0
            else:
                dis_mae = 999.0
            use_mae = min(adj_mae, dis_mae)
            use_img = warped_d if dis_mae <= adj_mae else warped_b
            use_cln = wclean_d if dis_mae <= adj_mae else w_clean
            if use_mae < mae_limit:
                cln_pad = use_cln[py0:py1, px0:px1] > 240
                use_pad = _harmonic_bias_correct(
                    use_img[py0:py1, px0:px1], dst_c[py0:py1, px0:px1], cln_pad & (~wm_dil)
                )
                cln_er = cv2.erode(cln_pad.astype(np.uint8), erode_k).astype(np.float32)
                cln_soft = cv2.GaussianBlur(cln_er, (3, 3), 0) * cln_er
                wt = np.exp(-use_mae * 1.4) * cln_soft[..., None]
                acc_num += wt * use_pad
                acc_den += wt
                cov_mask[:] = np.maximum(cov_mask, cln_soft[..., None])
                if wm_dil.any() and (cov_mask[wm_dil, 0] > 0.95).mean() > 0.996:
                    break

        return float((cov_mask[wm_dil, 0] > 0.5).mean()) if wm_dil.any() else 1.0

    def apply_frame_state(t: int) -> None:
        dst_pad = strips[t][py0:py1, px0:px1].astype(np.float32)
        fb_pad = telea_pads[t].astype(np.float32)
        acc_num = state_num[t]
        acc_den = state_den[t]
        cov_mask = state_cov[t]
        # Avoid baking low-coverage partial warps into repaired_strips (prevents patchwork seams on static shots)
        if covs[t] < 0.72:
            out_pad = blend_m * fb_pad + (1.0 - blend_m) * dst_pad
            repaired_strips[t][py0:py1, px0:px1] = np.clip(out_pad, 0, 255).astype(np.uint8)
            return
        warp_pad = np.where(acc_den > 1e-8, acc_num / np.maximum(acc_den, 1e-8), fb_pad)
        fused_pad = cov_mask * warp_pad + (1.0 - cov_mask) * fb_pad
        out_pad = blend_m * fused_pad + (1.0 - blend_m) * dst_pad
        repaired_strips[t][py0:py1, px0:px1] = np.clip(out_pad, 0, 255).astype(np.uint8)
        solid = cov_mask[:, :, 0] > 0.85
        repaired_valid[t][py0:py1, px0:px1][solid] = 255
        grays[t] = cv2.cvtColor(repaired_strips[t], cv2.COLOR_BGR2GRAY)
        guide_grays[t] = grays[t]

    # Pass 1: Parallel repair strictly from unmasked neighbor pixels within the same shot
    prev_cv_threads = cv2.getNumThreads()
    cv2.setNumThreads(1)
    try:
        workers = min(8, max(2, (os.cpu_count() or 8) // 2))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for idx, cov in enumerate(
                ex.map(lambda t: repair_single_frame(t, strips, guide_grays, [clean_mask_strip] * n, None, max_mae), range(n))
            ):
                covs[idx] = cov
                if progress_cb and ((idx + 1) % 50 == 0 or idx + 1 == n):
                    progress_cb("temporal_pass1", idx + 1, n)
    finally:
        cv2.setNumThreads(prev_cv_threads)

    for t in range(n):
        apply_frame_state(t)

    p1_mean = float(covs.mean())
    log.info("Temporal Pass 1 done in %.1fs | mean_cov=%.4f, <0.985 count=%d", time.time() - t_start, p1_mean, int((covs < 0.985).sum()))

    # Pass 2: Parallel wavefront propagation within the same shot from high-coverage neighbors
    if tcfg.get("enable_pass2", True) and int((covs >= 0.72).sum()) > 0:
        p2_offsets = [-4, 4, -8, 8, -14, 14, -22, 22, -34, 34]
        n_sweeps = int(tcfg.get("pass2_sweeps", 3))
        prev_cv_threads = cv2.getNumThreads()
        cv2.setNumThreads(1)
        try:
            workers = min(8, max(2, (os.cpu_count() or 8) // 2))
            for sweep in range(n_sweeps):
                low_t = [
                    t for t in range(n)
                    if covs[t] < 0.995
                    and any(
                        0 <= t + dd < n and int(shot_ids[t + dd]) == int(shot_ids[t]) and covs[t + dd] >= 0.72
                        for dd in p2_offsets
                    )
                ]
                if not low_t:
                    break
                snap_strips = [s.copy() for s in repaired_strips]
                snap_grays = [g.copy() for g in grays]
                snap_valid = [m.copy() for m in repaired_valid]

                def _p2_one(t_idx: int) -> tuple[int, float]:
                    return t_idx, repair_single_frame(
                        t_idx, snap_strips, snap_grays, snap_valid, p2_offsets, max_mae + 0.3
                    )

                updated = 0
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    for t_idx, nc in ex.map(_p2_one, low_t):
                        if nc > covs[t_idx] and nc >= 0.72:
                            covs[t_idx] = nc
                            apply_frame_state(t_idx)
                            updated += 1
                if progress_cb:
                    progress_cb("temporal_pass2", sweep + 1, n_sweeps)
                if (covs < 0.99).sum() == 0 or updated == 0:
                    break
        finally:
            cv2.setNumThreads(prev_cv_threads)

    # Pass 2.5: LaMa semantic fallback with static + motion-compensated anchor propagation within shots
    lama_thr = float(tcfg.get("lama_fallback_cov", 0.985))
    lama_model = cfg["tools"].get("lama_model_resolved")
    lama_used_frames = 0
    if lama_model:
        low_frames = [
            t for t in range(n)
            if covs[t] < 0.72 or float((state_cov[t][wm_dil, 0] > 0.85).mean()) < lama_thr
        ]
        if low_frames:
            # Estimate per-shot baseline noise floor on clean validation ring (for noise-aware reuse gating)
            shot_noise: dict[int, float] = {}
            val_u8 = val_roi
            for sid in np.unique(shot_ids):
                s_idx = np.where(shot_ids == sid)[0]
                if len(s_idx) < 2 or not val_u8.any():
                    shot_noise[int(sid)] = 0.9
                    continue
                step_stride = max(1, len(s_idx) // 16)
                diffs_s: list[float] = []
                for k_i in range(0, len(s_idx) - 1, step_stride):
                    a, b = int(s_idx[k_i]), int(s_idx[k_i + 1])
                    if b - a != 1:
                        continue
                    h_ab = (h_from_0[b] @ h_to_0[a]).astype(np.float32)
                    if not _is_valid_similarity(h_ab[:2, :]):
                        continue
                    wa = cv2.warpPerspective(strips[a], h_ab, (sw, sh), flags=cv2.INTER_LINEAR).astype(np.float32)
                    wm_ab = cv2.warpPerspective(clean_mask_strip, h_ab, (sw, sh), flags=cv2.INTER_NEAREST) > 240
                    vv = val_u8 & wm_ab
                    if int(vv.sum()) >= 300:
                        d_ab = float(np.mean(np.abs(strips[b].astype(np.float32)[vv] - wa[vv])))
                        if d_ab < 6.0:
                            diffs_s.append(d_ab)
                shot_noise[int(sid)] = float(np.clip(np.median(diffs_s), 0.6, 2.4)) if diffs_s else 0.9

            inpainter = None
            dis_lama = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
            anc_t: int | None = None
            anc_shot: int = -1
            anc_mask: np.ndarray | None = None
            anc_src_pad: np.ndarray | None = None
            anc_pred_pad: np.ndarray | None = None
            anc_strip_src: np.ndarray | None = None
            anc_strip_pred: np.ndarray | None = None
            anc_valid_strip: np.ndarray | None = None
            obs_clean_pad = (~wm_dil).astype(np.float32)
            den_clean_pad = np.maximum(cv2.GaussianBlur(obs_clean_pad, (0, 0), 10.0)[..., None], 1e-4)
            dil_val = (cv2.dilate(wm_dil.astype(np.uint8), np.ones((9, 9), np.uint8)) > 0) & (~wm_dil)

            def _try_warped_lama_anchor(t_idx: int, tgt_mask: np.ndarray, mae_lim: float, p95_lim: float) -> np.ndarray | None:
                if (
                    anc_t is None
                    or anc_strip_src is None
                    or anc_strip_pred is None
                    or anc_valid_strip is None
                    or abs(t_idx - anc_t) > 18
                ):
                    return None
                h_rel = (h_from_0[t_idx] @ h_to_0[anc_t]).astype(np.float32)
                if not _is_valid_similarity(h_rel[:2, :]):
                    return None
                tx = float(h_rel[0, 0] * pad_cx + h_rel[0, 1] * pad_cy + h_rel[0, 2] - pad_cx)
                ty = float(h_rel[1, 0] * pad_cx + h_rel[1, 1] * pad_cy + h_rel[1, 2] - pad_cy)
                if float(np.hypot(tx, ty)) > 42.0:
                    return None

                w_valid = cv2.warpPerspective(anc_valid_strip, h_rel, (sw, sh), flags=cv2.INTER_NEAREST)
                if (tgt_mask & (w_valid[py0:py1, px0:px1] <= 240)).any():
                    return None

                w_clean = cv2.warpPerspective(clean_mask_strip, h_rel, (sw, sh), flags=cv2.INTER_NEAREST)
                v = val_roi & (w_clean > 240)
                in_cln = (~wm_dil) & (w_clean[py0:py1, px0:px1] > 240)
                if int(v.sum()) < 450 or int(in_cln.sum()) < min_inpad_clean:
                    return None

                w_src = cv2.warpPerspective(anc_strip_src, h_rel, (sw, sh), flags=cv2.INTER_CUBIC)
                w_pred = cv2.warpPerspective(anc_strip_pred, h_rel, (sw, sh), flags=cv2.INTER_CUBIC)
                dst_strip_f = strips[t_idx].astype(np.float32)
                dst_pad_f = dst_strip_f[py0:py1, px0:px1]

                def _eval_pair(src_w: np.ndarray, pred_w: np.ndarray, cln_w: np.ndarray):
                    vv = val_roi & (cln_w > 240)
                    ic = (~wm_dil) & (cln_w[py0:py1, px0:px1] > 240)
                    if int(vv.sum()) < 450 or int(ic.sum()) < min_inpad_clean:
                        return 999.0, 999.0, None
                    bias_v = np.median(dst_strip_f[vv] - src_w[vv], axis=0)
                    ring_mae = float(np.mean(np.abs(np.clip(src_w[vv] + bias_v, 0.0, 255.0) - dst_strip_f[vv])))
                    sp = src_w[py0:py1, px0:px1]
                    pp = pred_w[py0:py1, px0:px1]
                    ic_f = ic.astype(np.float32)[..., None]
                    b_num = cv2.GaussianBlur((dst_pad_f - sp) * ic_f, (41, 41), 12.0)
                    b_den = cv2.GaussianBlur(ic_f, (41, 41), 12.0)
                    if b_den.ndim == 2:
                        b_den = b_den[..., None]
                    bfield = b_num / np.maximum(b_den, 1e-4)
                    sp_adj = np.clip(sp + bfield, 0.0, 255.0)
                    pad_diff = np.abs(sp_adj[ic] - dst_pad_f[ic])
                    p_mae = float(np.mean(pad_diff))
                    p_p95 = float(np.percentile(pad_diff, 95))
                    return max(ring_mae, p_mae), p_p95, np.clip(pp + bfield, 0.0, 255.0)

                best_mae, best_p95, best_pred = _eval_pair(w_src, w_pred, w_clean)

                # Optional fast DIS refinement when homography residual is moderate
                if 1.1 < best_mae < 5.5:
                    wg = cv2.cvtColor(np.clip(w_src, 0, 255).astype(np.uint8), cv2.COLOR_BGR2GRAY)
                    if (w_clean <= 240).any():
                        wg[w_clean <= 240] = guide_grays[t_idx][w_clean <= 240]
                    flow = dis_lama.calc(guide_grays[t_idx], wg, None)
                    mx_f, my_f = xx + flow[..., 0], yy + flow[..., 1]
                    w_val_d = cv2.remap(w_valid, mx_f, my_f, cv2.INTER_NEAREST)
                    if not (tgt_mask & (w_val_d[py0:py1, px0:px1] <= 240)).any():
                        w_cln_d = cv2.remap(w_clean, mx_f, my_f, cv2.INTER_NEAREST)
                        w_src_d = cv2.remap(w_src, mx_f, my_f, cv2.INTER_CUBIC)
                        w_pred_d = cv2.remap(w_pred, mx_f, my_f, cv2.INTER_CUBIC)
                        d_mae, d_p95, d_pred = _eval_pair(w_src_d, w_pred_d, w_cln_d)
                        if d_pred is not None and d_mae < best_mae:
                            best_mae, best_p95, best_pred = d_mae, d_p95, d_pred

                if best_pred is not None and best_mae < mae_lim and best_p95 < p95_lim:
                    return best_pred.astype(np.uint8)
                return None

            for idx, t in enumerate(low_frames):
                full_lama = covs[t] < 0.72
                target_mask = wm_dil if full_lama else (wm_dil & (state_cov[t][:, :, 0] < 0.85))
                if not target_mask.any():
                    continue

                t_shot = int(shot_ids[t])
                noise_s = shot_noise.get(t_shot, 0.9)
                stat_mae_lim = max(1.3, min(2.4, noise_s * 1.4))
                stat_p95_lim = max(3.6, min(6.8, noise_s * 3.2))
                warp_mae_lim = max(1.8, min(2.8, noise_s * 1.55))
                warp_p95_lim = max(5.0, min(8.0, noise_s * 3.5))

                cur_src_pad = strips[t][py0:py1, px0:px1].astype(np.float32)
                lama_pad: np.ndarray | None = None

                # Fast path 1: zero-motion normalized-convolution reuse within same shot
                if (
                    anc_t is not None
                    and anc_shot == t_shot
                    and abs(t - anc_t) <= 16
                    and anc_mask is not None
                    and not (target_mask & (~anc_mask)).any()
                    and anc_src_pad is not None
                    and anc_pred_pad is not None
                    and dil_val.any()
                ):
                    diff_c = (cur_src_pad - anc_src_pad) * obs_clean_pad[..., None]
                    field = cv2.GaussianBlur(diff_c, (0, 0), 10.0) / den_clean_pad
                    res = np.abs(cur_src_pad[dil_val] - (anc_src_pad[dil_val] + field[dil_val]))
                    if float(np.mean(res)) < stat_mae_lim and float(np.percentile(res, 95)) < stat_p95_lim:
                        lama_pad = np.clip(anc_pred_pad + field, 0.0, 255.0).astype(np.uint8)

                # Fast path 2: motion-compensated anchor warp reuse within same shot
                if lama_pad is None and anc_t is not None and anc_shot == t_shot:
                    lama_pad = _try_warped_lama_anchor(t, target_mask, warp_mae_lim, warp_p95_lim)

                fresh_inferred = False
                if lama_pad is None:
                    if inpainter is None:
                        inpainter = get_lama_inpainter(lama_model, threads=int(cfg["lama"]["ort_threads"]))
                    # Prepare clean strip input for LaMa (pre-filled with tight-stroke Telea on target_mask)
                    s_in = repaired_strips[t].copy()
                    if full_lama:
                        s_in[py0:py1, px0:px1] = telea_pads[t]
                    lama_pad = inpainter.inpaint_pad_in_strip(
                        s_in, (px0, py0, pw, ph), target_mask, feather_sigma=1.0
                    )
                    fresh_inferred = True
                    lama_used_frames += 1

                if full_lama:
                    combined = lama_pad.astype(np.float32)
                else:
                    cov_w = np.clip((state_cov[t][:, :, 0] - 0.50) / 0.40, 0.0, 1.0)[..., None]
                    cur_pad = np.where(
                        state_den[t] > 1e-8,
                        state_num[t] / np.maximum(state_den[t], 1e-8),
                        lama_pad.astype(np.float32),
                    )
                    combined = cov_w * cur_pad + (1.0 - cov_w) * lama_pad.astype(np.float32)

                out_pad = blend_m * combined + (1.0 - blend_m) * cur_src_pad
                repaired_strips[t][py0:py1, px0:px1] = np.clip(out_pad, 0, 255).astype(np.uint8)
                repaired_valid[t][py0:py1, px0:px1][wm_dil] = 255
                grays[t] = cv2.cvtColor(repaired_strips[t], cv2.COLOR_BGR2GRAY)

                if fresh_inferred:
                    anc_t = t
                    anc_shot = t_shot
                    anc_mask = wm_dil.copy()
                    anc_src_pad = cur_src_pad.copy()
                    anc_pred_pad = np.clip(out_pad, 0, 255).astype(np.float32)
                    anc_strip_src = strips[t].astype(np.float32)
                    anc_strip_pred = repaired_strips[t].astype(np.float32)
                    anc_valid_strip = clean_mask_strip.copy()
                    anc_valid_strip[py0:py1, px0:px1][wm_dil] = 255

                if progress_cb and ((idx + 1) % 25 == 0 or idx + 1 == len(low_frames)):
                    progress_cb("lama_fallback", idx + 1, len(low_frames))

    # Pass 3: Parallel 3-frame temporal polish strictly within the same shot to suppress subtle micro-flicker
    polished_pads: list[np.ndarray] = []
    if tcfg.get("enable_pass3_polish", True):
        def _polish_one(t: int) -> np.ndarray:
            dis = get_dis()
            cur_c = repaired_strips[t].astype(np.float32)
            acc = 0.68 * cur_c[py0:py1, px0:px1]
            wsum = np.full((ph, pw, 1), 0.68, dtype=np.float32)
            t_shot = int(shot_ids[t])
            for dd in (-1, 1):
                s = t + dd
                if s < 0 or s >= n or int(shot_ids[s]) != t_shot:
                    continue
                h_init = (h_from_0[t] @ h_to_0[s]).astype(np.float32)
                if not _is_valid_similarity(h_init[:2, :]):
                    continue
                warped = cv2.warpPerspective(repaired_strips[s], h_init, (sw, sh), flags=cv2.INTER_CUBIC).astype(np.float32)
                wval = cv2.warpPerspective(repaired_valid[s], h_init, (sw, sh), flags=cv2.INTER_NEAREST)
                wg = cv2.cvtColor(np.clip(warped, 0, 255).astype(np.uint8), cv2.COLOR_BGR2GRAY)
                flow = dis.calc(grays[t], wg, None)
                mx, my = xx + flow[..., 0], yy + flow[..., 1]
                warped_d = cv2.remap(warped, mx, my, cv2.INTER_CUBIC)
                wval_d = cv2.remap(wval, mx, my, cv2.INTER_NEAREST)
                v = val_roi & (wval_d > 240)
                in_cln = (~wm_dil) & (wval_d[py0:py1, px0:px1] > 240)
                if v.sum() < 400 or int(in_cln.sum()) < min_inpad_clean:
                    continue
                mae = float(np.mean(np.abs(warped_d[v] - cur_c[v])))
                p95_in = float(np.percentile(np.abs(warped_d[py0:py1, px0:px1][in_cln] - cur_c[py0:py1, px0:px1][in_cln]), 95))
                if mae < 2.5 and p95_in < 7.5:
                    vm = (wval_d[py0:py1, px0:px1] > 240).astype(np.float32)[..., None] * 0.16
                    warped_pad = _harmonic_bias_correct(
                        warped_d[py0:py1, px0:px1], cur_c[py0:py1, px0:px1], ~wm_dil
                    )
                    acc += vm * warped_pad
                    wsum += vm
            avg_pad = acc / wsum
            final_pad = blend_m * avg_pad + (1.0 - blend_m) * strips[t][py0:py1, px0:px1].astype(np.float32)
            return np.clip(final_pad, 0, 255).astype(np.uint8)

        prev_cv_threads = cv2.getNumThreads()
        cv2.setNumThreads(1)
        try:
            workers = min(8, max(2, (os.cpu_count() or 8) // 2))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for t, pad_u8 in enumerate(ex.map(_polish_one, range(n))):
                    polished_pads.append(pad_u8)
                    if progress_cb and ((t + 1) % 100 == 0 or t + 1 == n):
                        progress_cb("temporal_polish", t + 1, n)
        finally:
            cv2.setNumThreads(prev_cv_threads)
    else:
        polished_pads = [repaired_strips[t][py0:py1, px0:px1].copy() for t in range(n)]

    # Stream original frames, replace only pad_box, and emit to exporter
    cap = cv2.VideoCapture(meta.path)
    if not cap.isOpened():
        raise RuntimeError(f"Failed to reopen video for export: {meta.path}")
    for t in range(n):
        ok, frame = cap.read()
        if not ok:
            break
        frame[py:py + ph, px:px + pw] = polished_pads[t]
        frame_callback(t, frame)
        if progress_cb and ((t + 1) % 100 == 0 or t + 1 == n):
            progress_cb("exporting", t + 1, n)
    cap.release()

    return {
        "frames_processed": n,
        "pass1_mean_cov": round(p1_mean, 4),
        "post_pass2_mean_cov": round(float(covs.mean()), 4),
        "lama_fallback_frames": lama_used_frames,
        "elapsed_sec": round(time.time() - t_start, 2),
    }
