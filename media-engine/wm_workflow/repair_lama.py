"""Stage 3B & Fallback: LaMa ONNX semantic inpainting for static/opaque/uncovered regions."""

from __future__ import annotations

import collections
import logging
import os
import threading
from typing import Any, Callable

import cv2
import numpy as np

from .detector import WatermarkAnalysis
from .probe import VideoMeta

log = logging.getLogger(__name__)


def plan_square_crop(
    width: int,
    height: int,
    box: tuple[int, int, int, int],
    margin_ratio: float = 0.42,
    min_size: int = 128,
) -> tuple[int, int, int, int]:
    """Plan a square crop around box (x, y, w, h) containing ample surrounding context."""
    bx, by, bw, bh = box
    need = max(bw * (1.0 + 2.0 * margin_ratio), bh * 3.2, float(min_size))
    side = int(max(min_size, min(need, float(width), float(height))))
    cx = int(np.clip(bx + bw * 0.5 - side * 0.5, 0, max(0, width - side)))
    cy = int(np.clip(by + bh * 0.5 - side * 0.5, 0, max(0, height - side)))
    return cx, cy, side, side


class LamaInpainter:
    """Reusable ONNX Runtime wrapper for 512x512 LaMa semantic inpainting."""

    def __init__(self, model_path: str, threads: int = 8) -> None:
        import onnxruntime as ort

        so = ort.SessionOptions()
        so.intra_op_num_threads = max(1, int(threads))
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        so.add_session_config_entry("session.set_denormal_as_zero", "1")
        avail = ort.get_available_providers()
        providers = ["DmlExecutionProvider", "CPUExecutionProvider"] if "DmlExecutionProvider" in avail else ["CPUExecutionProvider"]
        self.sess = ort.InferenceSession(model_path, so, providers=providers)
        inputs = self.sess.get_inputs()
        self.in_h = int(inputs[0].shape[2] or 512)
        self.in_w = int(inputs[0].shape[3] or 512)

    def inpaint_crop(
        self,
        crop_bgr: np.ndarray,
        mask_bool: np.ndarray,
        feather_sigma: float = 2.0,
    ) -> np.ndarray:
        """Inpaint masked pixels inside an arbitrary crop by scaling to model size."""
        ch, cw = crop_bgr.shape[:2]
        m_u8 = mask_bool.astype(np.uint8)
        if not m_u8.any():
            return crop_bgr.copy()

        m_dil = cv2.dilate(m_u8, np.ones((3, 3), np.uint8), iterations=1)
        # Pre-clean masked strokes with radius-2.5 Telea before resizing to 512x512 so bright/dark
        # watermark edges never bleed into unmasked context pixels during area downsampling.
        pre_clean = cv2.inpaint(crop_bgr, m_dil * 255, 2.5, cv2.INPAINT_TELEA)
        small_img = cv2.resize(pre_clean, (self.in_w, self.in_h), interpolation=cv2.INTER_AREA)
        small_msk = cv2.resize(m_dil, (self.in_w, self.in_h), interpolation=cv2.INTER_NEAREST)
        small_msk = cv2.dilate(small_msk, np.ones((3, 3), np.uint8), iterations=1)

        rgb = cv2.cvtColor(small_img, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        img_t = rgb.transpose(2, 0, 1)[None, ...]
        msk_t = small_msk.astype(np.float32)[None, None, ...]

        out = self.sess.run(None, {"image": img_t, "mask": msk_t})[0]
        pred_rgb = np.clip(out[0].transpose(1, 2, 0), 0, 255).astype(np.uint8)
        pred_bgr_s = cv2.cvtColor(pred_rgb, cv2.COLOR_RGB2BGR)
        pred_bgr = cv2.resize(pred_bgr_s, (cw, ch), interpolation=cv2.INTER_CUBIC)

        if feather_sigma > 0:
            alpha = cv2.GaussianBlur(m_dil.astype(np.float32), (0, 0), feather_sigma)
            alpha = np.maximum(alpha, m_u8.astype(np.float32))[..., None]
        else:
            alpha = m_dil.astype(np.float32)[..., None]

        blended = crop_bgr.astype(np.float32) * (1.0 - alpha) + pred_bgr.astype(np.float32) * alpha
        return np.clip(blended, 0, 255).astype(np.uint8)

    def inpaint_pad_in_strip(
        self,
        strip_bgr: np.ndarray,
        pad_rel: tuple[int, int, int, int],
        uncovered_mask_pad: np.ndarray,
        feather_sigma: float = 1.5,
    ) -> np.ndarray:
        """Inpaint uncovered pixels in a pad using the surrounding strip as context."""
        sh, sw = strip_bgr.shape[:2]
        px, py, pw, ph = pad_rel
        # Center square context window around the pad inside strip bounds
        side = min(sh, sw, max(pw + 160, ph * 3, 256))
        cx = int(np.clip(px + pw * 0.5 - side * 0.5, 0, max(0, sw - side)))
        cy = int(np.clip(py + ph * 0.5 - side * 0.5, 0, max(0, sh - side)))

        win_mask = np.zeros((side, side), dtype=bool)
        ox0, oy0 = max(0, px - cx), max(0, py - cy)
        ox1, oy1 = min(side, px + pw - cx), min(side, py + ph - cy)
        mx0, my0 = ox0 - (px - cx), oy0 - (py - cy)
        mx1, my1 = mx0 + (ox1 - ox0), my0 + (oy1 - oy0)
        if ox1 > ox0 and oy1 > oy0:
            win_mask[oy0:oy1, ox0:ox1] = uncovered_mask_pad[my0:my1, mx0:mx1]

        crop = strip_bgr[cy:cy + side, cx:cx + side]
        repaired_win = self.inpaint_crop(crop, win_mask, feather_sigma=feather_sigma)
        out_strip = strip_bgr.copy()
        out_strip[cy:cy + side, cx:cx + side] = repaired_win
        return out_strip[py:py + ph, px:px + pw].copy()


_INPAINTER_LOCK = threading.Lock()
_INPAINTER_CACHE: dict[tuple[str, int, int], LamaInpainter] = {}


def get_lama_inpainter(model_path: str, threads: int = 8) -> LamaInpainter:
    """Return a cached in-process LamaInpainter session to avoid repeated 20s ORT init."""
    abs_path = os.path.abspath(model_path)
    try:
        mtime_ns = os.stat(abs_path).st_mtime_ns
    except OSError:
        mtime_ns = 0
    key = (abs_path, mtime_ns, max(1, int(threads)))
    with _INPAINTER_LOCK:
        inp = _INPAINTER_CACHE.get(key)
        if inp is None:
            if len(_INPAINTER_CACHE) >= 4:
                _INPAINTER_CACHE.clear()
            inp = LamaInpainter(abs_path, threads=key[2])
            _INPAINTER_CACHE[key] = inp
        return inp


def _compute_highpass_guide(crop_bgr: np.ndarray, m_dil_u8: np.ndarray) -> np.ndarray:
    """Build a TELEA-filled high-pass grayscale guide for windowed phase correlation."""
    gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY)
    guide = cv2.inpaint(gray, m_dil_u8, 3.0, cv2.INPAINT_TELEA).astype(np.float32)
    return guide - cv2.GaussianBlur(guide, (0, 0), 15.0)


def _try_norm_conv_reuse(
    cur_roi: np.ndarray,
    anc_roi: np.ndarray,
    anc_pred_roi: np.ndarray,
    obs_roi: np.ndarray,
    den_roi: np.ndarray,
    val_roi: np.ndarray,
    blend_roi: np.ndarray,
    mae_limit: float = 1.5,
    p95_limit: float = 4.0,
) -> np.ndarray | None:
    """Reuse an anchor prediction via normalized-convolution illumination transfer if ring error stays low."""
    if not val_roi.any() or obs_roi.sum() < 100.0:
        return None
    cur_f = cur_roi.astype(np.float32)
    anc_f = anc_roi.astype(np.float32)
    diff = (cur_f - anc_f) * obs_roi[..., None]
    field = cv2.GaussianBlur(diff, (0, 0), 12.0) / den_roi
    res = np.abs(cur_f[val_roi] - (anc_f[val_roi] + field[val_roi]))
    if float(np.mean(res)) >= mae_limit or float(np.percentile(res, 95)) >= p95_limit:
        return None
    shifted_pred = np.clip(anc_pred_roi.astype(np.float32) + field, 0.0, 255.0)
    blended = cur_f * (1.0 - blend_roi) + shifted_pred * blend_roi
    return np.clip(blended, 0, 255).astype(np.uint8)


def repair_frames_lama(
    meta: VideoMeta,
    analysis: WatermarkAnalysis,
    cfg: dict[str, Any],
    frame_callback: Callable[[int, np.ndarray], None],
    progress_cb: Callable[[int, int], None] | None = None,
) -> int:
    """Stream video frames through LaMa semantic inpainting and emit repaired frames."""
    model_path = cfg["tools"].get("lama_model_resolved")
    if not model_path:
        raise FileNotFoundError("LaMa model (lama_fp32.onnx) not found. Configure tools.lama_model.")

    lcfg = cfg["lama"]
    inpainter = get_lama_inpainter(model_path, threads=int(lcfg["ort_threads"]))
    cx, cy, cw, ch = plan_square_crop(
        meta.width, meta.height, analysis.box, margin_ratio=float(lcfg["margin_ratio"])
    )

    px, py, pw, ph = analysis.pad_box
    crop_mask = np.zeros((ch, cw), dtype=bool)
    ox0, oy0 = max(0, px - cx), max(0, py - cy)
    ox1, oy1 = min(cw, px + pw - cx), min(ch, py + ph - cy)
    mx0, my0 = ox0 - (px - cx), oy0 - (py - cy)
    mx1, my1 = mx0 + (ox1 - ox0), my0 + (oy1 - oy0)
    if analysis.wm_mask_pad is not None and ox1 > ox0 and oy1 > oy0:
        crop_mask[oy0:oy1, ox0:ox1] = analysis.wm_mask_pad[my0:my1, mx0:mx1]
    else:
        bx, by, bw, bh = analysis.box
        bx0, by0 = max(0, bx - cx), max(0, by - cy)
        bx1, by1 = min(cw, bx + bw - cx), min(ch, by + bh - cy)
        crop_mask[by0:by1, bx0:bx1] = True

    cap = cv2.VideoCapture(meta.path)
    if not cap.isOpened():
        raise RuntimeError(f"Failed to open video: {meta.path}")

    feather = float(lcfg["feather_sigma"])
    total = meta.nb_frames or int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    m_u8 = crop_mask.astype(np.uint8)
    m_dil = cv2.dilate(m_u8, np.ones((3, 3), np.uint8), iterations=1)
    dil_9 = cv2.dilate(m_dil, np.ones((9, 9), np.uint8), iterations=1) > 0
    val_ring = dil_9 & (m_dil == 0)
    obs_clean = (~dil_9).astype(np.float32)
    if m_dil.any():
        ys, xs = np.where(m_dil > 0)
        y0, y1 = max(0, int(ys.min()) - 48), min(ch, int(ys.max()) + 49)
        x0, x1 = max(0, int(xs.min()) - 48), min(cw, int(xs.max()) + 49)
    else:
        y0, y1, x0, x1 = 0, ch, 0, cw

    if feather > 0:
        blend_alpha = np.maximum(cv2.GaussianBlur(m_dil.astype(np.float32), (0, 0), feather), m_u8.astype(np.float32))[..., None]
    else:
        blend_alpha = m_dil.astype(np.float32)[..., None]

    obs_roi = obs_clean[y0:y1, x0:x1]
    den_roi = np.maximum(cv2.GaussianBlur(obs_roi, (0, 0), 12.0)[..., None], 1e-4)
    val_roi = val_ring[y0:y1, x0:x1]
    blend_roi = blend_alpha[y0:y1, x0:x1]
    can_reuse = bool(m_dil.any() and val_roi.any() and obs_roi.sum() >= 100.0)
    hann = cv2.createHanningWindow((cw, ch), cv2.CV_32F)

    anchor_crop: np.ndarray | None = None
    anchor_pred: np.ndarray | None = None
    anchor_guide_hp: np.ndarray | None = None
    prev_roi_f: np.ndarray | None = None
    noise_samples: collections.deque[float] = collections.deque(maxlen=24)
    anchor_idx = -100
    reused_count = 0
    inferred_count = 0
    idx = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        crop = frame[cy:cy + ch, cx:cx + cw]
        cur_roi = crop[y0:y1, x0:x1]
        cur_roi_f = cur_roi.astype(np.float32)
        if can_reuse and prev_roi_f is not None:
            step_mae = float(np.mean(np.abs(cur_roi_f[val_roi] - prev_roi_f[val_roi])))
            if step_mae < 6.0:
                noise_samples.append(step_mae)
        prev_roi_f = cur_roi_f
        noise_floor = float(np.median(noise_samples)) if len(noise_samples) >= 3 else 0.9
        eff_mae = max(1.5, min(3.0, noise_floor * 1.45))
        eff_p95 = max(4.0, min(8.5, noise_floor * 3.3))

        repaired_crop = None
        if can_reuse and anchor_pred is not None and (idx - anchor_idx) < 28:
            reused_roi = _try_norm_conv_reuse(
                cur_roi,
                anchor_crop[y0:y1, x0:x1],
                anchor_pred[y0:y1, x0:x1],
                obs_roi,
                den_roi,
                val_roi,
                blend_roi,
                mae_limit=eff_mae,
                p95_limit=eff_p95,
            )
            if reused_roi is None:
                if anchor_guide_hp is None:
                    anchor_guide_hp = _compute_highpass_guide(anchor_crop, m_dil)
                cur_hp = _compute_highpass_guide(crop, m_dil)
                (dx, dy), resp = cv2.phaseCorrelate(anchor_guide_hp, cur_hp, hann)
                if resp >= 0.25 and 0.15 < float(np.hypot(dx, dy)) <= 12.0:
                    mat = np.float32([[1.0, 0.0, dx], [0.0, 1.0, dy]])
                    w_anc = cv2.warpAffine(anchor_crop, mat, (cw, ch), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
                    w_pred = cv2.warpAffine(anchor_pred, mat, (cw, ch), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
                    w_clean = cv2.warpAffine(obs_clean, mat, (cw, ch), flags=cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT, borderValue=0) > 0.5
                    w_mask = w_clean[y0:y1, x0:x1]
                    w_obs = ((obs_roi > 0.5) & w_mask).astype(np.float32)
                    w_den = np.maximum(cv2.GaussianBlur(w_obs, (0, 0), 12.0)[..., None], 1e-4)
                    reused_roi = _try_norm_conv_reuse(
                        cur_roi,
                        w_anc[y0:y1, x0:x1],
                        w_pred[y0:y1, x0:x1],
                        w_obs,
                        w_den,
                        val_roi & w_mask,
                        blend_roi,
                        mae_limit=eff_mae,
                        p95_limit=eff_p95,
                    )

            if reused_roi is not None:
                repaired_crop = crop.copy()
                repaired_crop[y0:y1, x0:x1] = reused_roi
                reused_count += 1

        if repaired_crop is None:
            repaired_crop = inpainter.inpaint_crop(crop, crop_mask, feather_sigma=feather)
            anchor_crop = crop.copy()
            anchor_pred = repaired_crop.copy()
            anchor_guide_hp = None
            anchor_idx = idx
            inferred_count += 1

        frame[cy:cy + ch, cx:cx + cw] = repaired_crop
        frame_callback(idx, frame)
        idx += 1
        if progress_cb and (idx % 10 == 0 or idx == total):
            progress_cb(idx, total)
    cap.release()
    log.info("LaMa repair done: total=%d, inferred=%d, reused=%d", idx, inferred_count, reused_count)
    return idx
