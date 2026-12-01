"""Stage 5: Automated quality assurance metrics and before/after verification sheets."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .detector import WatermarkAnalysis, _sample_frame_indices


@dataclass
class QAReport:
    """Quantitative and visual verification summary for a repaired video."""

    src_path: str
    dst_path: str
    sampled_frames: int
    src_edge_ratio_mean: float
    dst_edge_ratio_mean: float
    dst_edge_ratio_max: float
    src_wm_corr_mean: float
    dst_wm_corr_mean: float
    dst_wm_corr_max: float
    outside_roi_mae_mean: float
    flagged_frames: list[int]
    passed: bool
    verify_sheet_path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_frames_by_indices(path: str, indices: list[int]) -> dict[int, np.ndarray]:
    target = set(indices)
    max_idx = max(indices) if indices else -1
    cap = cv2.VideoCapture(path)
    out: dict[int, np.ndarray] = {}
    i = 0
    while i <= max_idx:
        if i in target:
            ok, f = cap.read()
            if not ok:
                break
            out[i] = f
        else:
            if not cap.grab():
                break
        i += 1
    cap.release()
    return out


def _edge_ratio(gray: np.ndarray, ring: np.ndarray, bg: np.ndarray) -> float:
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    gmag = np.sqrt(gx * gx + gy * gy)
    if not ring.any() or not bg.any():
        return 1.0
    return float(np.mean(gmag[ring]) / (np.mean(gmag[bg]) + 1.0))


def _template_corr(gray: np.ndarray, tmpl_hp: np.ndarray, active_mask: np.ndarray) -> float:
    """High-pass Pearson correlation between image patch and watermark alpha template."""
    if not active_mask.any():
        return 0.0
    k = max(15, (min(gray.shape[:2]) // 3) | 1)
    hp = gray - cv2.GaussianBlur(gray, (k, k), 0)
    a = hp[active_mask] - np.mean(hp[active_mask])
    b = tmpl_hp[active_mask] - np.mean(tmpl_hp[active_mask])
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom < 1e-6:
        return 0.0
    return float(abs(np.dot(a, b) / denom))


def run_qa(
    src_path: str | Path,
    dst_path: str | Path,
    analysis: WatermarkAnalysis,
    artifacts_dir: str | Path,
    cfg: dict[str, Any],
    extra_indices: list[int] | None = None,
) -> QAReport:
    """Evaluate watermark removal quality across sampled frames and save verify sheet."""
    qcfg = cfg["qa"]
    art_dir = Path(artifacts_dir)
    art_dir.mkdir(parents=True, exist_ok=True)

    cap = cv2.VideoCapture(str(dst_path))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    cap.release()

    indices = _sample_frame_indices(total, int(qcfg["sample_count"]))
    if extra_indices:
        indices = sorted(set(indices) | {i for i in extra_indices if 0 <= i < total})

    src_frames = _read_frames_by_indices(str(src_path), indices)
    dst_frames = _read_frames_by_indices(str(dst_path), indices)

    px, py, pw, ph = analysis.pad_box
    if analysis.wm_mask_pad is not None and analysis.wm_mask_pad.any():
        wm = analysis.wm_mask_pad
    else:
        wm = np.zeros((ph, pw), dtype=bool)
        bx, by, bw, bh = analysis.box
        wm[max(0, by - py):min(ph, by + bh - py), max(0, bx - px):min(pw, bx + bw - px)] = True

    wm_u8 = wm.astype(np.uint8)
    ring = (cv2.dilate(wm_u8, np.ones((3, 3), np.uint8)) - cv2.erode(wm_u8, np.ones((3, 3), np.uint8))) > 0
    bg = cv2.dilate(wm_u8, np.ones((7, 7), np.uint8)) == 0
    tmpl = analysis.alpha_pad if analysis.alpha_pad is not None else wm.astype(np.float32)
    k = max(15, (min(ph, pw) // 3) | 1)
    tmpl_hp = tmpl - cv2.GaussianBlur(tmpl, (k, k), 0)
    active_mask = cv2.dilate(wm_u8, np.ones((9, 9), np.uint8)) > 0

    vx0, vy0 = max(0, px - 24), max(0, py - 12)
    vx1, vy1 = min(w, px + pw + 24), min(h, py + ph + 28)
    if (vx1 - vx0) < min(w, 280):
        extra = (min(w, 280) - (vx1 - vx0)) // 2 + 1
        vx0 = max(0, vx0 - extra)
        vx1 = min(w, vx0 + min(w, 280))
        vx0 = max(0, vx1 - min(w, 280))

    src_er_list, dst_er_list = [], []
    src_corr_list, dst_corr_list = [], []
    outside_mae_list = []
    flagged: list[int] = []
    sheet_rows: list[np.ndarray] = []

    edge_warn = float(qcfg["edge_ratio_warn"])
    corr_warn = 0.18

    for idx in indices:
        sf = src_frames.get(idx)
        df = dst_frames.get(idx)
        if sf is None or df is None:
            continue

        sg = cv2.cvtColor(sf[py:py + ph, px:px + pw], cv2.COLOR_BGR2GRAY).astype(np.float32)
        dg = cv2.cvtColor(df[py:py + ph, px:px + pw], cv2.COLOR_BGR2GRAY).astype(np.float32)

        ser = _edge_ratio(sg, ring, bg)
        der = _edge_ratio(dg, ring, bg)
        scorr = _template_corr(sg, tmpl_hp, active_mask)
        dcorr = _template_corr(dg, tmpl_hp, active_mask)

        mask_out = np.ones((h, w), dtype=bool)
        mask_out[py:py + ph, px:px + pw] = False
        omae = float(np.mean(np.abs(sf[mask_out].astype(np.float32) - df[mask_out].astype(np.float32))))

        src_er_list.append(ser)
        dst_er_list.append(der)
        src_corr_list.append(scorr)
        dst_corr_list.append(dcorr)
        outside_mae_list.append(omae)

        if dcorr > corr_warn or (der > edge_warn and der > ser * 0.90):
            flagged.append(idx)

        b_crop = sf[vy0:vy1, vx0:vx1].copy()
        a_crop = df[vy0:vy1, vx0:vx1].copy()
        cv2.putText(b_crop, f"BEFORE f={idx}", (8, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (0, 255, 255), 1, cv2.LINE_AA)
        cv2.putText(
            a_crop,
            f"AFTER f={idx} er={der:.2f} corr={dcorr:.2f}",
            (8, 22),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.52,
            (80, 255, 120),
            1,
            cv2.LINE_AA,
        )
        sheet_rows.append(np.hstack([b_crop, a_crop]))

    verify_path = ""
    if qcfg.get("save_verify_sheet", True) and sheet_rows:
        vp = art_dir / "qa_verify.png"
        cv2.imwrite(str(vp), np.vstack(sheet_rows))
        verify_path = str(vp)

    dst_er_mean = float(np.mean(dst_er_list)) if dst_er_list else 1.0
    dst_er_max = float(np.max(dst_er_list)) if dst_er_list else 1.0
    src_er_mean = float(np.mean(src_er_list)) if src_er_list else 1.0
    src_corr_mean = float(np.mean(src_corr_list)) if src_corr_list else 0.0
    dst_corr_mean = float(np.mean(dst_corr_list)) if dst_corr_list else 0.0
    dst_corr_max = float(np.max(dst_corr_list)) if dst_corr_list else 0.0
    out_mae = float(np.mean(outside_mae_list)) if outside_mae_list else 0.0

    passed = (
        len(flagged) <= max(1, len(indices) // 6)
        and dst_corr_mean <= min(corr_warn, max(0.08, src_corr_mean * 0.45))
    )

    report = QAReport(
        src_path=str(src_path),
        dst_path=str(dst_path),
        sampled_frames=len(dst_er_list),
        src_edge_ratio_mean=round(src_er_mean, 3),
        dst_edge_ratio_mean=round(dst_er_mean, 3),
        dst_edge_ratio_max=round(dst_er_max, 3),
        src_wm_corr_mean=round(src_corr_mean, 3),
        dst_wm_corr_mean=round(dst_corr_mean, 3),
        dst_wm_corr_max=round(dst_corr_max, 3),
        outside_roi_mae_mean=round(out_mae, 2),
        flagged_frames=flagged,
        passed=passed,
        verify_sheet_path=verify_path,
    )
    with open(art_dir / "qa_report.json", "w", encoding="utf-8") as f:
        json.dump(report.to_dict(), f, ensure_ascii=False, indent=2)
    return report
