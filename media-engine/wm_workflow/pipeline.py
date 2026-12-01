"""End-to-end orchestrator connecting Probe -> Detect/Route -> Repair -> Export -> QA."""

from __future__ import annotations

import json
import logging
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np

from .config import PROJECT_ROOT, load_config
from .detector import WatermarkAnalysis, analyze_watermark
from .exporter import FFmpegVideoWriter, verify_exported_video
from .probe import VideoMeta, probe_video
from .qa import QAReport, run_qa
from .repair_lama import repair_frames_lama
from .repair_temporal import repair_video_temporal

log = logging.getLogger(__name__)
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}


@dataclass
class RunResult:
    """Structured result for one processed video."""

    input_path: str
    output_path: str
    status: str                  # "repaired" | "skipped_no_watermark" | "copied"
    route_used: str
    meta: dict[str, Any]
    analysis: dict[str, Any]
    repair_stats: dict[str, Any]
    output_meta: dict[str, Any] | None
    qa: dict[str, Any] | None
    run_dir: str
    elapsed_sec: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def default_output_path(input_path: Path, output_dir: Path | None, suffix: str) -> Path:
    """Compute output path avoiding overwrite of input video."""
    stem = input_path.stem
    if not stem.endswith(suffix):
        out_name = f"{stem}{suffix}.mp4"
    else:
        out_name = f"{stem}_clean.mp4"
    parent = output_dir if output_dir is not None else input_path.parent
    return parent / out_name


def _repair_unblend_only(
    meta: VideoMeta,
    analysis: WatermarkAnalysis,
    frame_callback: Callable[[int, np.ndarray], None],
    progress_cb: Callable[[str, int, int], None] | None = None,
) -> dict[str, Any]:
    """Fast CPU-only alpha unblending + chroma inpaint fallback route."""
    t0 = time.time()
    px, py, pw, ph = analysis.pad_box
    alpha = analysis.alpha_pad if analysis.alpha_pad is not None else np.zeros((ph, pw), np.float32)
    w_vec = analysis.wm_color_vec if analysis.wm_color_vec is not None else np.array([250, 250, 250], np.float32)
    alpha_w = alpha[:, :, None] * w_vec[None, None, :]
    denom = np.maximum(1.0 - alpha[:, :, None], 0.14)
    cmask = (alpha > 0.06).astype(np.uint8) * 255
    wc = np.clip(alpha * 2.0, 0.0, 1.0)
    wy = np.clip((alpha - 0.35) / 0.5, 0.0, 1.0) * 0.65

    cap = cv2.VideoCapture(meta.path)
    total = meta.nb_frames or int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    idx = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        obs = frame[py:py + ph, px:px + pw].astype(np.float32)
        rec = np.clip((obs - alpha_w) / denom, 0, 255).astype(np.uint8)
        ycrcb = cv2.cvtColor(rec, cv2.COLOR_BGR2YCrCb)
        if cmask.any():
            cr_inp = cv2.inpaint(ycrcb[:, :, 1], cmask, 5, cv2.INPAINT_TELEA)
            cb_inp = cv2.inpaint(ycrcb[:, :, 2], cmask, 5, cv2.INPAINT_TELEA)
            ycrcb[:, :, 1] = np.clip((1.0 - wc) * ycrcb[:, :, 1] + wc * cr_inp, 0, 255).astype(np.uint8)
            ycrcb[:, :, 2] = np.clip((1.0 - wc) * ycrcb[:, :, 2] + wc * cb_inp, 0, 255).astype(np.uint8)
        y_c = ycrcb[:, :, 0]
        y_den = cv2.bilateralFilter(y_c, 5, 16, 4)
        ycrcb[:, :, 0] = np.clip((1.0 - wy) * y_c + wy * y_den, 0, 255).astype(np.uint8)
        frame[py:py + ph, px:px + pw] = cv2.cvtColor(ycrcb, cv2.COLOR_YCrCb2BGR)
        frame_callback(idx, frame)
        idx += 1
        if progress_cb and (idx % 50 == 0 or idx == total):
            progress_cb("unblend", idx, total)
    cap.release()
    return {"frames_processed": idx, "elapsed_sec": round(time.time() - t0, 2)}


def run_video_pipeline(
    input_path: str | Path,
    output_path: str | Path | None = None,
    config_path: str | Path | None = None,
    mode: str | None = None,
    manual_box: tuple[int, int, int, int] | None = None,
    template_path: str | Path | None = None,
    crf: int | None = None,
    preset: str | None = None,
    run_qa_check: bool = True,
    copy_if_clean: bool = False,
    progress_cb: Callable[[str, int, int], None] | None = None,
) -> RunResult:
    """Execute the full 5-stage watermark removal pipeline on a single video."""
    t0 = time.time()
    cfg = load_config(config_path)
    if mode:
        cfg["routing"]["mode"] = mode
    if crf is not None:
        cfg["export"]["crf"] = int(crf)
    if preset:
        cfg["export"]["preset"] = preset

    in_p = Path(input_path).resolve()
    out_p = Path(output_path).resolve() if output_path else default_output_path(in_p, None, cfg["export"]["suffix"])
    stamp = time.strftime("%Y%m%d_%H%M%S")
    run_dir = PROJECT_ROOT / "runs" / f"{in_p.stem}_{stamp}"
    run_dir.mkdir(parents=True, exist_ok=True)

    # Stage 1: Probe
    meta = probe_video(in_p, cfg["tools"]["ffprobe_resolved"])
    if progress_cb:
        progress_cb("probe", 1, 1)

    # Stage 2: Detect & Route
    analysis = analyze_watermark(meta, cfg, manual_box=manual_box, template_path=template_path)
    if progress_cb:
        progress_cb("detect", 1, 1)

    if not analysis.detected:
        status = "skipped_no_watermark"
        if copy_if_clean:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(in_p, out_p)
            status = "copied"
        res = RunResult(
            input_path=str(in_p),
            output_path=str(out_p) if copy_if_clean else "",
            status=status,
            route_used="none",
            meta=meta.to_dict(),
            analysis=analysis.summary_dict(),
            repair_stats={},
            output_meta=None,
            qa=None,
            run_dir=str(run_dir),
            elapsed_sec=round(time.time() - t0, 2),
        )
        _save_manifest(run_dir, res)
        return res

    route = analysis.recommended_route
    if route == "lama" and not cfg["tools"].get("lama_model_resolved"):
        if analysis.is_semitransparent:
            log.warning("LaMa model missing; falling back to unblend route.")
            route = "unblend"
        else:
            raise FileNotFoundError("LaMa model (lama_fp32.onnx) is required for static/opaque watermarks.")

    # Save diagnostic mask snapshot
    if analysis.wm_mask_pad is not None:
        cv2.imwrite(str(run_dir / "detected_mask.png"), analysis.wm_mask_pad.astype(np.uint8) * 255)
    if analysis.alpha_pad is not None:
        cv2.imwrite(str(run_dir / "detected_alpha.png"), np.clip(analysis.alpha_pad * 255, 0, 255).astype(np.uint8))

    # Stage 3 & 4: Repair + Deadlock-free FFmpeg Export
    repair_stats: dict[str, Any] = {}
    with FFmpegVideoWriter(meta, out_p, cfg) as writer:
        def on_frame(_idx: int, frame: np.ndarray) -> None:
            writer.write(frame)

        if route == "temporal":
            repair_stats = repair_video_temporal(meta, analysis, cfg, on_frame, progress_cb=progress_cb)
        elif route == "lama":
            t_lama = time.time()
            n_lama = repair_frames_lama(
                meta,
                analysis,
                cfg,
                on_frame,
                progress_cb=(lambda i, tot: progress_cb("lama", i, tot)) if progress_cb else None,
            )
            repair_stats = {"frames_processed": n_lama, "elapsed_sec": round(time.time() - t_lama, 2)}
        elif route == "unblend":
            repair_stats = _repair_unblend_only(meta, analysis, on_frame, progress_cb=progress_cb)
        else:
            raise ValueError(f"Unsupported route: {route}")

    out_meta = verify_exported_video(meta, out_p, cfg["tools"]["ffprobe_resolved"])

    # Stage 5: QA
    qa_report: QAReport | None = None
    if run_qa_check:
        qa_report = run_qa(in_p, out_p, analysis, run_dir, cfg)
        if progress_cb:
            progress_cb("qa", 1, 1)

    res = RunResult(
        input_path=str(in_p),
        output_path=str(out_p),
        status="repaired",
        route_used=route,
        meta=meta.to_dict(),
        analysis=analysis.summary_dict(),
        repair_stats=repair_stats,
        output_meta=out_meta.to_dict(),
        qa=qa_report.to_dict() if qa_report else None,
        run_dir=str(run_dir),
        elapsed_sec=round(time.time() - t0, 2),
    )
    _save_manifest(run_dir, res)
    return res


def run_batch_pipeline(
    input_dir: str | Path,
    output_dir: str | Path | None = None,
    recursive: bool = False,
    **kwargs: Any,
) -> list[RunResult]:
    """Process all videos in a folder sequentially and save a batch summary."""
    in_root = Path(input_dir).resolve()
    if not in_root.is_dir():
        raise NotADirectoryError(f"Input directory not found: {in_root}")

    cfg = load_config(kwargs.get("config_path"))
    suffix = cfg["export"]["suffix"]
    out_root = Path(output_dir).resolve() if output_dir else (in_root / "cleaned")
    out_root.mkdir(parents=True, exist_ok=True)

    iterator = in_root.rglob("*") if recursive else in_root.glob("*")
    videos = sorted(
        p for p in iterator
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS and suffix not in p.stem
    )

    results: list[RunResult] = []
    for vid in videos:
        rel = vid.relative_to(in_root)
        target_dir = out_root / rel.parent
        out_p = default_output_path(vid, target_dir, suffix)
        res = run_video_pipeline(vid, out_p, **kwargs)
        results.append(res)

    summary_path = out_root / "batch_summary.json"
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump([r.to_dict() for r in results], f, ensure_ascii=False, indent=2)
    return results


def _save_manifest(run_dir: Path, res: RunResult) -> None:
    with open(run_dir / "manifest.json", "w", encoding="utf-8") as f:
        json.dump(res.to_dict(), f, ensure_ascii=False, indent=2)
