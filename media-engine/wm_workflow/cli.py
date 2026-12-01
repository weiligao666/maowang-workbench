"""Command-line interface for the video watermark removal workflow."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import load_config
from .detector import analyze_watermark
from .pipeline import run_batch_pipeline, run_video_pipeline
from .probe import probe_video


def _print_progress(stage: str, cur: int, total: int) -> None:
    print(f"  [{stage}] {cur}/{total}", flush=True)


def cmd_inspect(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    meta = probe_video(args.input, cfg["tools"]["ffprobe_resolved"])
    box = tuple(args.box) if args.box else None
    ana = analyze_watermark(meta, cfg, manual_box=box)
    print(json.dumps({"meta": meta.to_dict(), "analysis": ana.summary_dict()}, ensure_ascii=False, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    box = tuple(args.box) if args.box else None
    res = run_video_pipeline(
        input_path=args.input,
        output_path=args.output,
        config_path=args.config,
        mode=args.mode,
        manual_box=box,
        crf=args.crf,
        preset=args.preset,
        run_qa_check=not args.no_qa,
        copy_if_clean=args.copy_if_clean,
        progress_cb=_print_progress,
    )
    print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_batch(args: argparse.Namespace) -> int:
    results = run_batch_pipeline(
        input_dir=args.input_dir,
        output_dir=args.output_dir,
        recursive=args.recursive,
        config_path=args.config,
        mode=args.mode,
        crf=args.crf,
        preset=args.preset,
        run_qa_check=not args.no_qa,
        copy_if_clean=args.copy_if_clean,
        progress_cb=_print_progress,
    )
    print(f"Batch finished: {len(results)} video(s) processed.")
    for r in results:
        print(f"  - {Path(r.input_path).name}: {r.status} ({r.route_used}) -> {r.output_path} [{r.elapsed_sec}s]")
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    from web.app import run_server

    run_server(host=args.host, port=args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="wm-workflow",
        description="Automated video watermark detection, hybrid Temporal+LaMa repair, FFmpeg export and QA workflow",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    def add_common_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("-c", "--config", default=None, help="Path to custom YAML config")
        p.add_argument("--mode", choices=["auto", "temporal", "lama", "unblend"], default=None, help="Override routing strategy")
        p.add_argument("--crf", type=int, default=None, help="x264 CRF quality (default 16)")
        p.add_argument("--preset", default=None, help="x264 preset (default medium)")
        p.add_argument("--no-qa", action="store_true", help="Skip automated QA report & verify sheet")
        p.add_argument("--copy-if-clean", action="store_true", help="Copy file to output if no watermark detected")

    p_ins = sub.add_parser("inspect", help="Probe metadata and detect watermark + recommended route without modifying video")
    p_ins.add_argument("input", help="Input video file")
    p_ins.add_argument("-c", "--config", default=None)
    p_ins.add_argument("--box", nargs=4, type=int, default=None, metavar=("X", "Y", "W", "H"))
    p_ins.set_defaults(func=cmd_inspect)

    p_run = sub.add_parser("run", help="Run full watermark removal + export + QA on a single video")
    p_run.add_argument("input", help="Input video file")
    p_run.add_argument("-o", "--output", default=None, help="Output MP4 path (default: <stem>_无水印.mp4)")
    p_run.add_argument("--box", nargs=4, type=int, default=None, metavar=("X", "Y", "W", "H"))
    add_common_flags(p_run)
    p_run.set_defaults(func=cmd_run)

    p_bat = sub.add_parser("batch", help="Batch-process all videos in a directory")
    p_bat.add_argument("input_dir", help="Directory containing input videos")
    p_bat.add_argument("-o", "--output-dir", default=None, help="Output directory (default: <input_dir>/cleaned)")
    p_bat.add_argument("-r", "--recursive", action="store_true", help="Recurse into subdirectories")
    add_common_flags(p_bat)
    p_bat.set_defaults(func=cmd_batch)

    p_web = sub.add_parser("web", help="Launch local Web UI for visual job execution & QA inspection")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, default=8860)
    p_web.set_defaults(func=cmd_web)

    return ap


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
