"""Lightweight local Flask Web UI & REST API for video-watermark-workflow."""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from flask import Flask, Response, abort, jsonify, render_template, request, send_file

from wm_workflow.config import PROJECT_ROOT, load_config
from wm_workflow.detector import analyze_watermark
from wm_workflow.pipeline import run_batch_pipeline, run_video_pipeline
from wm_workflow.probe import probe_video

app = Flask(__name__, template_folder=str(PROJECT_ROOT / "web" / "templates"))
JOBS: dict[str, dict[str, Any]] = {}
_LOCK = threading.Lock()


def _update_job(jid: str, **fields: Any) -> None:
    with _LOCK:
        job = JOBS.get(jid)
        if job is None:
            return
        job.update(fields)


def _append_log(jid: str, msg: str) -> None:
    with _LOCK:
        job = JOBS.get(jid)
        if job is None:
            return
        job["logs"].append(f"{time.strftime('%H:%M:%S')}  {msg}")
        if len(job["logs"]) > 200:
            job["logs"] = job["logs"][-200:]


@app.get("/")
def index() -> str:
    return render_template("index.html")


@app.get("/api/health")
def api_health() -> Response:
    cfg = load_config()
    return jsonify(
        ok=True,
        ffmpeg=cfg["tools"]["ffmpeg_resolved"],
        ffprobe=cfg["tools"]["ffprobe_resolved"],
        lama_available=bool(cfg["tools"].get("lama_model_resolved")),
    )


@app.post("/api/inspect")
def api_inspect() -> tuple[Response, int] | Response:
    data = request.get_json(silent=True) or {}
    path_str = (data.get("path") or "").strip().strip('"')
    if not path_str:
        return jsonify(error="Please provide an input video path."), 400
    p = Path(path_str)
    if not p.is_file():
        return jsonify(error=f"File not found: {p}"), 404

    try:
        cfg = load_config()
        meta = probe_video(p, cfg["tools"]["ffprobe_resolved"])
        box_raw = data.get("box")
        box = tuple(int(x) for x in box_raw) if isinstance(box_raw, list) and len(box_raw) == 4 else None
        ana = analyze_watermark(meta, cfg, manual_box=box)
        return jsonify(meta=meta.to_dict(), analysis=ana.summary_dict())
    except Exception as exc:
        return jsonify(error=str(exc)), 500


@app.post("/api/run")
def api_run() -> tuple[Response, int] | Response:
    data = request.get_json(silent=True) or {}
    path_str = (data.get("path") or "").strip().strip('"')
    out_str = (data.get("output") or "").strip().strip('"') or None
    mode = (data.get("mode") or "auto").strip()
    crf = int(data.get("crf") or 16)
    is_batch = bool(data.get("batch", False))
    box_raw = data.get("box")
    box = tuple(int(x) for x in box_raw) if isinstance(box_raw, list) and len(box_raw) == 4 else None

    if not path_str:
        return jsonify(error="Please provide an input path."), 400
    p = Path(path_str)
    if is_batch and not p.is_dir():
        return jsonify(error=f"Directory not found: {p}"), 404
    if not is_batch and not p.is_file():
        return jsonify(error=f"File not found: {p}"), 404

    jid = uuid.uuid4().hex[:10]
    with _LOCK:
        JOBS[jid] = {
            "id": jid,
            "status": "running",
            "stage": "queued",
            "progress": 0.0,
            "logs": [],
            "result": None,
            "error": None,
        }

    def on_prog(stage: str, cur: int, total: int) -> None:
        pct = round(100.0 * cur / max(total, 1), 1)
        _update_job(jid, stage=stage, progress=pct)
        if cur == total or cur % 50 == 0 or stage in ("probe", "detect", "qa"):
            _append_log(jid, f"{stage}: {cur}/{total}")

    def worker() -> None:
        try:
            _append_log(jid, f"Starting {'batch' if is_batch else 'single'} job: {p}")
            if is_batch:
                res_list = run_batch_pipeline(
                    input_dir=p,
                    output_dir=out_str,
                    mode=mode,
                    crf=crf,
                    progress_cb=on_prog,
                )
                payload = {"batch": [r.to_dict() for r in res_list]}
            else:
                res = run_video_pipeline(
                    input_path=p,
                    output_path=out_str,
                    mode=mode,
                    manual_box=box,
                    crf=crf,
                    progress_cb=on_prog,
                )
                payload = res.to_dict()
            _update_job(jid, status="done", stage="completed", progress=100.0, result=payload)
            _append_log(jid, "Job completed.")
        except Exception as exc:
            logging.exception("Job %s failed", jid)
            _update_job(jid, status="error", stage="failed", error=str(exc))
            _append_log(jid, f"ERROR: {exc}")

    threading.Thread(target=worker, daemon=True).start()
    return jsonify(job_id=jid)


@app.get("/api/job/<jid>")
def api_job(jid: str) -> tuple[Response, int] | Response:
    with _LOCK:
        job = JOBS.get(jid)
        if job is None:
            return jsonify(error="Job not found"), 404
        return jsonify(job)


@app.get("/api/artifact")
def api_artifact() -> Response:
    raw = request.args.get("path", "")
    if not raw:
        abort(400)
    target = Path(raw).resolve()
    runs_root = (PROJECT_ROOT / "runs").resolve()
    if runs_root not in target.parents or not target.is_file():
        abort(403)
    return send_file(str(target))


def run_server(host: str = "127.0.0.1", port: int = 8860) -> None:
    print(f"Video Watermark Workflow Web UI -> http://{host}:{port}", flush=True)
    app.run(host=host, port=port, threaded=True, use_reloader=False)
