#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bridge between 魔王工作台去水印界面 and wm_workflow (lazy AI imports for Method 3)."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
DEFAULT_WORKFLOW_ROOT = HERE.parent
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".flv", ".ts"}


def _ensure_workflow_on_path() -> Path:
    root = Path(os.environ.get("WM_WORKFLOW_ROOT") or DEFAULT_WORKFLOW_ROOT)
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    ai_site = root / "ai_site"
    if ai_site.is_dir() and str(ai_site) not in sys.path:
        sys.path.insert(0, str(ai_site))
    local_model = root / "models" / "lama_fp32.onnx"
    if not os.environ.get("LAMA_MODEL_PATH") and local_model.is_file():
        os.environ["LAMA_MODEL_PATH"] = str(local_model)
    return root


WORKFLOW_ROOT = _ensure_workflow_on_path()

from wm_workflow.config import load_config, resolve_executable, resolve_lama_model  # noqa: E402


def ai_missing_reason() -> str:
    missing: list[str] = []
    for mod in ("cv2", "numpy", "scipy", "onnxruntime"):
        if importlib.util.find_spec(mod) is None:
            missing.append(mod)
    if not resolve_lama_model():
        missing.append("models/lama_fp32.onnx")
    try:
        resolve_executable("ffprobe")
    except FileNotFoundError:
        missing.append("ffprobe")
    if not missing:
        return ""
    return (
        "未安装 AI 去水印扩展包（缺少: "
        + ", ".join(missing)
        + "）。请检查程序目录 media-engine 内的 AI 依赖组件是否完整后重启。"
    )


def is_ai_available() -> bool:
    return ai_missing_reason() == ""


def _require_ai():
    reason = ai_missing_reason()
    if reason:
        raise RuntimeError(reason)
    from wm_workflow.detector import analyze_watermark
    from wm_workflow.pipeline import RunResult, default_output_path as _dop, run_video_pipeline
    from wm_workflow.probe import probe_video as _pv
    return analyze_watermark, RunResult, _dop, run_video_pipeline, _pv


def default_output_path(input_path: str | Path, output_dir: str | Path | None = None, suffix: str = "_无水印") -> Path:
    src = Path(input_path)
    out_dir = Path(output_dir) if output_dir else src.parent
    return out_dir / f"{src.stem}{suffix}.mp4"


def get_ffmpeg_exe() -> str:
    return resolve_executable("ffmpeg")


def get_ffprobe_exe() -> str:
    return resolve_executable("ffprobe")


def get_runs_root() -> Path:
    return (WORKFLOW_ROOT / "runs").resolve()


def probe_video(video_path: str | Path, ffprobe_exe: str | None = None):
    _, _, _, _, _pv = _require_ai()
    exe = ffprobe_exe or get_ffprobe_exe()
    return _pv(video_path, exe)


def list_videos_in_dir(input_dir: str | Path, recursive: bool = False) -> list[Path]:
    """List candidate video files in a directory, excluding already-cleaned outputs."""
    cfg = load_config()
    suffix = cfg["export"]["suffix"]
    in_root = Path(input_dir).resolve()
    if not in_root.is_dir():
        raise NotADirectoryError(f"目录不存在: {in_root}")
    iterator = in_root.rglob("*") if recursive else in_root.glob("*")
    return sorted(
        p for p in iterator
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS and suffix not in p.stem and not p.stem.endswith("_clean")
    )


def inspect_video(
    video_path: str | Path,
    box: tuple[int, int, int, int] | None = None,
    template_path: str | Path | None = None,
    quick: bool = False,
) -> dict[str, Any]:
    """Probe metadata and detect watermark + recommended repair route without modifying video."""
    analyze_watermark, _, _, _, _pv = _require_ai()
    cfg = load_config()
    meta = _pv(video_path, cfg["tools"]["ffprobe_resolved"])
    ana = analyze_watermark(meta, cfg, manual_box=box, template_path=template_path, quick=quick)
    return {"meta": meta.to_dict(), "analysis": ana.summary_dict()}


def run_watermark_workflow(
    input_path: str | Path,
    output_path: str | Path | None = None,
    mode: str = "auto",
    box: tuple[int, int, int, int] | None = None,
    template_path: str | Path | None = None,
    crf: int = 17,
    preset: str = "medium",
    run_qa_check: bool = True,
    copy_if_clean: bool = False,
    progress_cb: Callable[[str, int, int], None] | None = None,
):
    """Run full probe -> detect/route -> repair -> export -> QA pipeline on one video."""
    _, _, _, run_video_pipeline, _ = _require_ai()
    return run_video_pipeline(
        input_path=input_path,
        output_path=output_path,
        mode=mode,
        manual_box=box,
        template_path=template_path,
        crf=crf,
        preset=preset,
        run_qa_check=run_qa_check,
        copy_if_clean=copy_if_clean,
        progress_cb=progress_cb,
    )


def run_batch_watermark_workflow(
    input_dir: str | Path,
    output_dir: str | Path | None = None,
    recursive: bool = False,
    mode: str = "auto",
    box: tuple[int, int, int, int] | None = None,
    template_path: str | Path | None = None,
    crf: int = 17,
    preset: str = "medium",
    run_qa_check: bool = True,
    copy_if_clean: bool = False,
    progress_cb: Callable[[int, int, str, str, int, int], None] | None = None,
):
    """Batch-process all videos in input_dir with per-file and per-stage progress reporting."""
    _, _, _dop, run_video_pipeline, _ = _require_ai()
    cfg = load_config()
    suffix = cfg["export"]["suffix"]
    in_root = Path(input_dir).resolve()
    out_root = Path(output_dir).resolve() if output_dir else (in_root / "cleaned")
    out_root.mkdir(parents=True, exist_ok=True)

    videos = list_videos_in_dir(in_root, recursive=recursive)
    results = []
    total_files = len(videos)

    for v_idx, vid in enumerate(videos, 1):
        rel = vid.relative_to(in_root)
        target_dir = out_root / rel.parent
        out_p = _dop(vid, target_dir, suffix)

        def _inner_cb(stage: str, cur: int, total: int, _vi=v_idx, _name=vid.name) -> None:
            if progress_cb:
                progress_cb(_vi, total_files, _name, stage, cur, total)

        res = run_video_pipeline(
            input_path=vid,
            output_path=out_p,
            mode=mode,
            manual_box=box,
            template_path=template_path,
            crf=crf,
            preset=preset,
            run_qa_check=run_qa_check,
            copy_if_clean=copy_if_clean,
            progress_cb=_inner_cb,
        )
        results.append(res)

    summary_path = out_root / "batch_summary.json"
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump([r.to_dict() for r in results], f, ensure_ascii=False, indent=2)
    return results, summary_path
