#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
studio_server.py
Flask HTTP + SSE Server for Demon Studio Canvas (port 8765).
Serves the infinite node canvas frontend, DAG execution APIs,
conversational multimodal Agent, local downloaded media browser,
and live Gemini / OpenAI-compatible API settings modal.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import queue
import shutil
import sys
import time
import uuid

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory

import studio_api
import studio_canvas
import studio_settings
from runtime_env import WORKFLOW_DIR, load_local_dotenv

load_local_dotenv()

UI_DIR = WORKFLOW_DIR / "studio_ui"
app = Flask(__name__, static_folder=None)


@app.after_request
def _cors(resp):
    resp.headers.setdefault("Access-Control-Allow-Origin", "*")
    resp.headers.setdefault("Access-Control-Allow-Headers", "Content-Type")
    resp.headers.setdefault("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
    return resp


@app.get("/")
def index():
    return send_from_directory(str(UI_DIR), "index.html")


@app.get("/studio_ui/<path:filename>")
def static_ui(filename: str):
    return send_from_directory(str(UI_DIR), filename)


@app.get("/api/studio/health")
def api_health():
    st = studio_settings.load_public_settings()
    env_media = (os.environ.get("STUDIO_MEDIA_DIR") or "").strip()
    media_dir = env_media if env_media else str(WORKFLOW_DIR.parent / "下载")
    return jsonify(
        ok=True,
        service="demon-studio",
        has_gemini_key=st["gemini"]["has_key"],
        has_openai_key=st["openai_compat"]["has_key"],
        video_model=st["gemini"]["video_model"],
        image_model=st["gemini"]["image_model"],
        ffmpeg=studio_api.FFMPEG_BIN,
        data_dir=str(studio_settings.get_studio_data_dir()),
        media_dir=media_dir,
        shared_media_dirs=[str(d) for d in studio_canvas.get_shared_media_dirs()],
        voices=studio_canvas.VOICE_PRESETS,
    )


# ─────────────────────────── API Settings ───────────────────────────
@app.get("/api/studio/settings")
def api_get_settings():
    return jsonify(studio_settings.load_public_settings())


@app.post("/api/studio/settings")
def api_save_settings():
    body = request.get_json(silent=True) or {}
    try:
        pub = studio_settings.save_settings(body)
        return jsonify(ok=True, settings=pub)
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 400


@app.post("/api/studio/settings/test")
def api_test_settings():
    body = request.get_json(silent=True) or {}
    target = (body.get("target") or "gemini").strip()
    # Allow testing unsaved input from the modal by merging with stored settings
    cfg = studio_settings.load_settings(resolve_env_fallback=True)
    for sec in ("gemini", "openai_compat"):
        if isinstance(body.get(sec), dict):
            for k, v in body[sec].items():
                if k == "api_key" and (not v or "••••" in str(v)):
                    continue
                if v is not None and str(v).strip() != "":
                    cfg[sec][k] = str(v).strip()
    res = studio_api.test_api_connection(cfg, target=target)
    return jsonify(res)


# ─────────────────────────── Projects & Canvas CRUD ───────────────────────────
@app.get("/api/studio/projects")
def api_list_projects():
    projs = studio_canvas.list_projects()
    if not projs:
        first = studio_canvas.create_project("我的第一个 AI 视频创作")
        projs = studio_canvas.list_projects()
        return jsonify(projects=projs, active=first)
    return jsonify(projects=projs)


@app.post("/api/studio/projects")
def api_create_project():
    body = request.get_json(silent=True) or {}
    canvas = studio_canvas.create_project(
        title=body.get("title") or "未命名创作",
        global_style=body.get("global_style") or "",
        aspect_ratio=body.get("aspect_ratio") or "",
    )
    return jsonify(canvas)


@app.get("/api/studio/projects/<pid>")
def api_get_project(pid: str):
    try:
        return jsonify(studio_canvas.load_canvas(pid))
    except FileNotFoundError:
        return jsonify(error="项目不存在"), 404


@app.put("/api/studio/projects/<pid>")
def api_save_project(pid: str):
    body = request.get_json(silent=True) or {}
    try:
        cur = studio_canvas.load_canvas(pid)
        for k in ("title", "global_style", "aspect_ratio", "resolution", "video_backend", "nodes", "edges"):
            if k in body:
                cur[k] = body[k]
        saved = studio_canvas.save_canvas(cur)
        return jsonify(saved)
    except Exception as e:
        return jsonify(error=str(e)), 400


@app.delete("/api/studio/projects/<pid>")
def api_delete_project(pid: str):
    studio_canvas.delete_project(pid)
    return jsonify(ok=True)


# ─────────────────────────── DAG Execution & Agent ───────────────────────────
@app.post("/api/studio/projects/<pid>/run")
def api_run_nodes(pid: str):
    body = request.get_json(silent=True) or {}
    node_ids = body.get("node_ids")
    downstream = bool(body.get("include_downstream", False))
    try:
        res = studio_canvas.run_nodes_async(pid, node_ids=node_ids, include_downstream=downstream)
        return jsonify(ok=True, **res)
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 400


@app.post("/api/studio/projects/<pid>/agent")
def api_agent_chat(pid: str):
    body = request.get_json(silent=True) or {}
    msg = (body.get("message") or "").strip()
    if not msg:
        return jsonify(error="请输入创作指令"), 400
    try:
        res = studio_canvas.handle_agent_chat(
            pid=pid,
            message=msg,
            skill=(body.get("skill") or "auto").strip(),
            mentioned_ids=body.get("mentions") or [],
            auto_run=bool(body.get("auto_run", False)),
        )
        return jsonify(ok=True, **res)
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 500


@app.get("/api/studio/projects/<pid>/events")
def api_project_events(pid: str):
    q = studio_canvas.EVENTS.subscribe(pid)

    def _stream():
        try:
            yield "event: connected\ndata: {\"ok\":true}\n\n"
            while True:
                try:
                    msg = q.get(timeout=20)
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'], ensure_ascii=False)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            studio_canvas.EVENTS.unsubscribe(pid, q)

    return Response(_stream(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ─────────────────────────── Assets, Upload & Shared Local Downloads ───────────────────────────
@app.get("/api/studio/projects/<pid>/asset/<path:rel>")
def api_get_asset(pid: str, rel: str):
    p = (studio_canvas.project_dir(pid) / "assets" / rel).resolve()
    root = (studio_canvas.project_dir(pid) / "assets").resolve()
    if root not in p.parents or not p.is_file():
        abort(404)
    return send_file(str(p))


@app.post("/api/studio/projects/<pid>/upload")
def api_upload_asset(pid: str):
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="未选择文件"), 400
    ext = pathlib.Path(f.filename).suffix.lower() or ".png"
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mov", ".mkv", ".webm", ".mp3", ".wav", ".m4a"):
        return jsonify(error=f"不支持的文件格式: {ext}"), 400
    nid = (request.form.get("node_id") or f"media_{uuid.uuid4().hex[:6]}").strip()
    rel = f"{nid}_{uuid.uuid4().hex[:4]}{ext}"
    dst = studio_canvas.project_dir(pid) / "assets" / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    f.save(str(dst))
    url = f"/api/studio/projects/{pid}/asset/{rel}?v={int(time.time()*1000)}"
    return jsonify(ok=True, asset_rel=rel, asset_path=str(dst), asset_url=url, filename=f.filename, ext=ext)


@app.get("/api/studio/local-media")
def api_list_local_media():
    """List recently downloaded / watermark-removed media from Demon Workbench's 下载 folder."""
    exts = {".mp4", ".mov", ".mkv", ".webm", ".png", ".jpg", ".jpeg", ".webp"}
    items = []
    for d in studio_canvas.get_shared_media_dirs():
        try:
            for p in d.rglob("*"):
                if not p.is_file() or p.suffix.lower() not in exts:
                    continue
                if "_norm_" in str(p):
                    continue
                st = p.stat()
                items.append({
                    "name": p.name,
                    "path": str(p),
                    "dir": str(p.parent),
                    "ext": p.suffix.lower(),
                    "size_mb": round(st.st_size / 1048576, 2),
                    "mtime": st.st_mtime,
                })
        except Exception:
            continue
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return jsonify(items=items[:60])


@app.post("/api/studio/projects/<pid>/import-local")
def api_import_local(pid: str):
    body = request.get_json(silent=True) or {}
    src = pathlib.Path(body.get("path") or "")
    if not src.is_file():
        return jsonify(error="本地文件不存在"), 404
    nid = f"local_{uuid.uuid4().hex[:6]}"
    rel = f"{nid}{src.suffix.lower()}"
    dst = studio_canvas.project_dir(pid) / "assets" / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    url = f"/api/studio/projects/{pid}/asset/{rel}?v={int(time.time()*1000)}"

    canvas = studio_canvas.load_canvas(pid)
    nodes = canvas.setdefault("nodes", [])
    y = max((int((n.get("position") or {}).get("y", 0)) for n in nodes), default=40) + (220 if nodes else 0)
    node = {
        "id": nid,
        "type": "local_media",
        "position": {"x": 40, "y": y},
        "data": {
            "label": src.name[:24],
            "asset_rel": rel,
            "asset_path": str(dst),
            "asset_url": url,
            "ext": src.suffix.lower(),
            "status": "done",
            "progress": 100,
            "meta": f"本地导入 · {src.stat().st_size / 1048576:.1f}MB",
        },
    }
    nodes.append(node)
    studio_canvas.save_canvas(canvas)
    studio_canvas.EVENTS.publish(pid, "canvas_sync", canvas)
    return jsonify(ok=True, node=node, canvas=canvas)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("STUDIO_PORT", "8765")))
    a = ap.parse_args()
    print(f"[魔王画布] http://{a.host}:{a.port}", flush=True)
    app.run(host=a.host, port=a.port, threaded=True, debug=False)
