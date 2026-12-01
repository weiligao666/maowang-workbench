#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
studio_canvas.py
Infinite Canvas DAG Store, Asynchronous Execution Engine, Per-Character TTS/Composer,
and Conversational Multimodal Agent for Demon Studio Canvas.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import pathlib
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

import studio_api
import studio_settings
from runtime_env import WORKFLOW_DIR, resolve_executable

try:
    import edge_tts
except ImportError:
    edge_tts = None

FFMPEG_BIN = studio_api.FFMPEG_BIN
FFPROBE_BIN = resolve_executable(
    ("BILIFETCH_FFPROBE", "FFPROBE_BIN", "FFPROBE_PATH"),
    "ffprobe",
    (
        str(pathlib.Path(__file__).resolve().parent.parent / "media-engine" / "bin" / "ffprobe.exe"),
        r"D:\ffmpeg\bin\ffprobe.exe",
    ),
)

VOICE_PRESETS = [
    {"id": "zh-CN-YunxiNeural", "name": "云希 · 沉稳男主", "gender": "male"},
    {"id": "zh-CN-YunjianNeural", "name": "云健 · 热血解说男", "gender": "male"},
    {"id": "zh-CN-YunyangNeural", "name": "云扬 · 专业播音男", "gender": "male"},
    {"id": "zh-CN-XiaoxiaoNeural", "name": "晓晓 · 温柔女主", "gender": "female"},
    {"id": "zh-CN-XiaoyiNeural", "name": "晓伊 · 灵动少女", "gender": "female"},
    {"id": "zh-CN-liaoning-XiaobeiNeural", "name": "晓北 · 爽朗东北女", "gender": "female"},
]


def get_projects_root() -> pathlib.Path:
    root = studio_settings.get_studio_data_dir() / "projects"
    root.mkdir(parents=True, exist_ok=True)
    return root


def get_shared_media_dirs() -> list[pathlib.Path]:
    dirs: list[pathlib.Path] = []
    env_dir = (os.environ.get("STUDIO_MEDIA_DIR") or "").strip()
    if env_dir and os.path.isdir(env_dir):
        dirs.append(pathlib.Path(env_dir))
    # Demon Workbench sibling 下载 dir
    cand_app_dl = WORKFLOW_DIR.parent / "下载"
    if cand_app_dl.is_dir() and cand_app_dl not in dirs:
        dirs.append(cand_app_dl)
    cand_proj = WORKFLOW_DIR / "projects"
    if cand_proj.is_dir() and cand_proj not in dirs:
        dirs.append(cand_proj)
    return dirs


class EventHub:
    """In-memory per-project SSE pub/sub."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: dict[str, list[queue.Queue]] = {}

    def subscribe(self, pid: str) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            self._subs.setdefault(pid, []).append(q)
        return q

    def unsubscribe(self, pid: str, q: queue.Queue) -> None:
        with self._lock:
            lst = self._subs.get(pid)
            if lst and q in lst:
                lst.remove(q)

    def publish(self, pid: str, event: str, payload: dict[str, Any]) -> None:
        msg = {"event": event, "data": payload, "ts": time.time()}
        with self._lock:
            subs = list(self._subs.get(pid) or [])
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass


EVENTS = EventHub()
_STORE_LOCK = threading.RLock()
_EXEC_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="studio-dag")


def _safe_pid(pid: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_\-]", "", pid or "")
    if not clean:
        raise ValueError("无效的项目 ID")
    return clean


def project_dir(pid: str) -> pathlib.Path:
    return get_projects_root() / _safe_pid(pid)


def _canvas_file(pid: str) -> pathlib.Path:
    return project_dir(pid) / "canvas.json"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def list_projects() -> list[dict[str, Any]]:
    root = get_projects_root()
    out = []
    for item in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        cf = item / "canvas.json"
        if not item.is_dir() or not cf.is_file():
            continue
        try:
            data = json.loads(cf.read_text(encoding="utf-8"))
            nodes = data.get("nodes") or []
            thumb = ""
            for n in nodes:
                u = (n.get("data") or {}).get("asset_url") or ""
                if u and n.get("type") in ("character", "shot_image", "scene"):
                    thumb = u
                    break
            out.append({
                "id": data.get("id") or item.name,
                "title": data.get("title") or "未命名创作",
                "updated_at": data.get("updated_at") or "",
                "node_count": len(nodes),
                "thumb": thumb,
            })
        except Exception:
            continue
    return out


def create_project(title: str = "未命名创作", global_style: str = "", aspect_ratio: str = "") -> dict[str, Any]:
    st = studio_settings.load_settings()
    defaults = st.get("defaults") or {}
    pid = "proj_" + time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
    pdir = project_dir(pid)
    (pdir / "assets").mkdir(parents=True, exist_ok=True)
    canvas = {
        "id": pid,
        "title": title.strip() or "未命名创作",
        "global_style": global_style.strip() or "电影级国风暗黑奇幻质感，细腻皮肤与布料纹理，统一体积光影，4K 高清无水印。",
        "aspect_ratio": aspect_ratio or defaults.get("aspect_ratio", "16:9"),
        "resolution": defaults.get("resolution", "720P"),
        "video_backend": defaults.get("video_backend", "gemini-omni"),
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "nodes": [],
        "edges": [],
        "chat": [
            {
                "id": "welcome",
                "role": "assistant",
                "text": "欢迎进入魔王工作台 · AI 创作画布！\n描述你的视频想法，或点下方技能胶囊，我会先生成角色三视图与场景锚点，再连线生成跨镜头一致的分镜与视频。",
                "ts": _now_iso(),
            }
        ],
    }
    save_canvas(canvas)
    return canvas


def load_canvas(pid: str) -> dict[str, Any]:
    with _STORE_LOCK:
        cf = _canvas_file(pid)
        if not cf.is_file():
            raise FileNotFoundError(f"项目不存在: {pid}")
        return json.loads(cf.read_text(encoding="utf-8"))


def save_canvas(canvas: dict[str, Any]) -> dict[str, Any]:
    with _STORE_LOCK:
        pid = _safe_pid(canvas["id"])
        canvas["updated_at"] = _now_iso()
        cf = _canvas_file(pid)
        cf.parent.mkdir(parents=True, exist_ok=True)
        tmp = cf.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(canvas, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
        os.replace(tmp, cf)
        return canvas


def delete_project(pid: str) -> None:
    with _STORE_LOCK:
        pdir = project_dir(pid)
        if pdir.is_dir():
            shutil.rmtree(pdir, ignore_errors=True)


def _node_by_id(canvas: dict[str, Any], nid: str) -> Optional[dict[str, Any]]:
    for n in canvas.get("nodes") or []:
        if n.get("id") == nid:
            return n
    return None


def _update_node_fields(pid: str, nid: str, patch: dict[str, Any]) -> dict[str, Any]:
    with _STORE_LOCK:
        canvas = load_canvas(pid)
        node = _node_by_id(canvas, nid)
        if not node:
            raise KeyError(f"节点不存在: {nid}")
        node.setdefault("data", {}).update(patch)
        save_canvas(canvas)
        snap = copy.deepcopy(node)
    EVENTS.publish(pid, "node_update", snap)
    return snap


def _asset_url(pid: str, rel_file: str) -> str:
    return f"/api/studio/projects/{pid}/asset/{rel_file}?v={int(time.time() * 1000)}"


def _resolve_node_asset_path(pid: str, node: dict[str, Any]) -> Optional[pathlib.Path]:
    d = node.get("data") or {}
    ap = d.get("asset_path") or ""
    if ap and os.path.isfile(ap):
        return pathlib.Path(ap)
    rel = d.get("asset_rel") or ""
    if rel:
        p = project_dir(pid) / "assets" / rel
        if p.is_file():
            return p
    return None


def _upstream_nodes(canvas: dict[str, Any], target_id: str) -> list[tuple[dict[str, Any], str]]:
    out = []
    nmap = {n["id"]: n for n in canvas.get("nodes") or []}
    for e in canvas.get("edges") or []:
        if e.get("target") == target_id and e.get("source") in nmap:
            out.append((nmap[e["source"]], e.get("kind") or "ref"))
    return out


def _downstream_ids(canvas: dict[str, Any], start_id: str) -> list[str]:
    adj: dict[str, list[str]] = {}
    for e in canvas.get("edges") or []:
        adj.setdefault(e.get("source", ""), []).append(e.get("target", ""))
    visited: list[str] = []
    q = [start_id]
    seen = {start_id}
    while q:
        cur = q.pop(0)
        visited.append(cur)
        for nxt in adj.get(cur, []):
            if nxt and nxt not in seen:
                seen.add(nxt)
                q.append(nxt)
    return visited


def _probe_duration(media_path: pathlib.Path) -> float:
    try:
        r = subprocess.run(
            [FFPROBE_BIN, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(media_path)],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode == 0 and r.stdout.strip():
            return max(0.5, float(r.stdout.strip()))
    except Exception:
        pass
    return 5.0


def _synth_tts(text: str, voice: str, out_mp3: pathlib.Path) -> float:
    if edge_tts is None:
        raise RuntimeError("未安装 edge-tts 依赖，无法合成配音")
    out_mp3.parent.mkdir(parents=True, exist_ok=True)

    async def _run():
        comm = edge_tts.Communicate(text=text.strip(), voice=voice or "zh-CN-YunxiNeural")
        await comm.save(str(out_mp3))

    asyncio.run(_run())
    return _probe_duration(out_mp3)


def execute_node_sync(pid: str, nid: str) -> dict[str, Any]:
    """Execute a single DAG node synchronously (called inside worker pool)."""
    canvas = load_canvas(pid)
    node = _node_by_id(canvas, nid)
    if not node:
        raise KeyError(f"节点不存在: {nid}")
    ntype = node.get("type")
    data = node.get("data") or {}
    if data.get("locked") and _resolve_node_asset_path(pid, node):
        return node

    settings = studio_settings.load_settings()
    defaults = settings.get("defaults") or {}
    aspect = data.get("aspect_ratio") or canvas.get("aspect_ratio") or defaults.get("aspect_ratio", "16:9")
    res = data.get("resolution") or canvas.get("resolution") or defaults.get("resolution", "720P")
    g_style = (canvas.get("global_style") or "").strip()
    assets_dir = project_dir(pid) / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    _update_node_fields(pid, nid, {"status": "running", "progress": 10, "error": ""})

    try:
        ups = _upstream_nodes(canvas, nid)

        if ntype == "character":
            three_view = data.get("three_view", defaults.get("three_view_sheet", True))
            base_p = (data.get("prompt") or data.get("label") or "").strip()
            if not base_p:
                raise ValueError("请填写角色外观描述 Prompt")
            if three_view:
                full_p = (
                    f"{g_style} 角色三视图设定参考表（{data.get('label', '角色')}）：{base_p}。"
                    "16:9 横版标准三视图，从左到右清晰呈现正面全身、侧面全身、背面全身及面部特写，"
                    "纯色简洁棚拍背景，统一均匀光线，人物服装配饰细节完全一致，无文字无水印。"
                )
            else:
                full_p = f"{g_style} 角色高保真设定参考图（{data.get('label', '角色')}）：{base_p}，正面高清肖像，纯色背景，无文字无水印。"
            rel = f"{nid}.png"
            out_p = assets_dir / rel
            ref_paths = [str(p) for (u, _) in ups if (p := _resolve_node_asset_path(pid, u)) and u.get("type") in ("character", "local_media", "shot_image")]
            _update_node_fields(pid, nid, {"progress": 35})
            r = studio_api.generate_image(settings, full_p, out_p, aspect_ratio="16:9" if three_view else aspect, reference_paths=ref_paths)
            return _update_node_fields(pid, nid, {
                "status": "done",
                "progress": 100,
                "asset_rel": rel,
                "asset_path": str(out_p),
                "asset_url": _asset_url(pid, rel),
                "meta": f"{r['model']} · {r['elapsed']}s",
            })

        elif ntype == "scene":
            base_p = (data.get("prompt") or data.get("label") or "").strip()
            if not base_p:
                raise ValueError("请填写场景描述 Prompt")
            full_p = f"{g_style} 电影场景概念设定图（{data.get('label', '场景')}）：{base_p}。空镜环境锚定图，统一建筑结构、色调与光影氛围，无文字无水印。"
            rel = f"{nid}.png"
            out_p = assets_dir / rel
            _update_node_fields(pid, nid, {"progress": 35})
            r = studio_api.generate_image(settings, full_p, out_p, aspect_ratio=aspect)
            return _update_node_fields(pid, nid, {
                "status": "done",
                "progress": 100,
                "asset_rel": rel,
                "asset_path": str(out_p),
                "asset_url": _asset_url(pid, rel),
                "meta": f"{r['model']} · {r['elapsed']}s",
            })

        elif ntype == "shot_image":
            base_p = (data.get("prompt") or data.get("label") or "").strip()
            if not base_p:
                raise ValueError("请填写分镜画面描述 Prompt")
            ref_paths: list[str] = []
            ref_notes: list[str] = []
            cast_names: list[str] = []
            for u, kind in ups:
                p = _resolve_node_asset_path(pid, u)
                if not p:
                    continue
                if u.get("type") == "character":
                    ref_paths.append(str(p))
                    nm = (u.get("data") or {}).get("label") or "主角"
                    cast_names.append(nm)
                    ref_notes.append(f"参考图{len(ref_paths)}为角色「{nm}」三视图，严格保持其五官、发型、体型与服装完全一致")
                elif u.get("type") == "scene":
                    ref_paths.append(str(p))
                    nm = (u.get("data") or {}).get("label") or "场景"
                    ref_notes.append(f"参考图{len(ref_paths)}为场景「{nm}」，严格保持环境结构与光影色调一致")
                elif u.get("type") in ("local_media", "shot_image"):
                    ref_paths.append(str(p))
                    ref_notes.append(f"参考图{len(ref_paths)}为风格与构图参考")

            rel = f"{nid}.png"
            out_p = assets_dir / rel
            enable_qc = bool(defaults.get("enable_qc", True)) and bool(cast_names)
            qc_thresh = int(defaults.get("qc_threshold", 75))
            fix_hint = ""
            best_qc: dict[str, Any] = {}
            attempts = 2 if enable_qc else 1

            for att in range(attempts):
                _update_node_fields(pid, nid, {"progress": 25 + att * 30})
                full_p = " ".join(x for x in [
                    g_style,
                    ("；".join(ref_notes) + "。") if ref_notes else "",
                    base_p,
                    f"Consistency refinement: {fix_hint}" if fix_hint else "",
                    "电影感构图，无字幕无水印。",
                ] if x)
                r = studio_api.generate_image(settings, full_p, out_p, aspect_ratio=aspect, reference_paths=ref_paths[:6])
                if enable_qc:
                    _update_node_fields(pid, nid, {"progress": 65 + att * 20})
                    best_qc = studio_api.qc_check_consistency(settings, str(out_p), ref_paths[:4], cast_names)
                    if best_qc.get("score", 100) >= qc_thresh or att == attempts - 1:
                        break
                    fix_hint = best_qc.get("fix_hint") or best_qc.get("issues") or "Strictly match character face and outfit"

            return _update_node_fields(pid, nid, {
                "status": "done",
                "progress": 100,
                "asset_rel": rel,
                "asset_path": str(out_p),
                "asset_url": _asset_url(pid, rel),
                "qc_score": best_qc.get("score") if best_qc else None,
                "qc_notes": best_qc.get("issues", "") if best_qc else "",
                "refs_count": len(ref_paths),
                "meta": f"{r['model']} · {len(ref_paths)}参考图 · {r['elapsed']}s",
            })

        elif ntype == "audio":
            narration = (data.get("text") or data.get("prompt") or "").strip()
            if not narration:
                raise ValueError("请填写配音台词/旁白文本")
            voice = (data.get("voice_id") or "").strip()
            # Inherit bound voice_id from connected character card if not explicitly overridden
            if not voice:
                for u, _ in ups:
                    if u.get("type") == "character":
                        cv = ((u.get("data") or {}).get("voice_id") or "").strip()
                        if cv:
                            voice = cv
                            break
            voice = voice or defaults.get("default_voice", "zh-CN-YunxiNeural")
            rel = f"{nid}.mp3"
            out_p = assets_dir / rel
            _update_node_fields(pid, nid, {"progress": 45})
            dur = _synth_tts(narration, voice, out_p)
            return _update_node_fields(pid, nid, {
                "status": "done",
                "progress": 100,
                "voice_id": voice,
                "duration": round(dur, 2),
                "asset_rel": rel,
                "asset_path": str(out_p),
                "asset_url": _asset_url(pid, rel),
                "meta": f"{voice.split('-')[-1].replace('Neural','')} · {dur:.1f}s",
            })

        elif ntype == "shot_video":
            base_p = (data.get("prompt") or data.get("label") or "").strip()
            backend = data.get("video_backend") or canvas.get("video_backend") or defaults.get("video_backend", "gemini-omni")
            mode = data.get("mode") or "reference"
            seconds = float(data.get("seconds") or defaults.get("shot_seconds", 5))

            first_frame = None
            last_frame = None
            extra_refs: list[str] = []
            ref_notes: list[str] = []
            for u, kind in ups:
                p = _resolve_node_asset_path(pid, u)
                if u.get("type") == "audio":
                    aud_dur = float((u.get("data") or {}).get("duration") or 0)
                    if aud_dur >= 2.0:
                        seconds = max(3.0, min(15.0, aud_dur + 0.4))
                    continue
                if not p:
                    continue
                if u.get("type") == "shot_image":
                    if kind == "last_frame" and first_frame:
                        last_frame = str(p)
                    elif not first_frame:
                        first_frame = str(p)
                    else:
                        extra_refs.append(str(p))
                elif u.get("type") == "character":
                    extra_refs.append(str(p))
                    nm = (u.get("data") or {}).get("label") or "主角"
                    ref_notes.append(f"严格保持角色「{nm}」的面部与服装与设定参考图一致")
                elif u.get("type") == "scene":
                    extra_refs.append(str(p))
                elif u.get("type") == "local_media" and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                    if not first_frame:
                        first_frame = str(p)
                    else:
                        extra_refs.append(str(p))

            rel = f"{nid}.mp4"
            out_p = assets_dir / rel

            if backend == "kenburns":
                src_img = first_frame or (extra_refs[0] if extra_refs else None)
                if not src_img:
                    raise ValueError("本地运镜模式需要连线一张分镜首帧图")
                _update_node_fields(pid, nid, {"progress": 45})
                r = studio_api.generate_video_kenburns(src_img, out_p, seconds=seconds, aspect_ratio=aspect, effect=data.get("camera_effect") or "zoom_in")
            else:
                full_p = " ".join(x for x in [
                    g_style,
                    ("；".join(ref_notes) + "。") if ref_notes else "",
                    base_p,
                ] if x)
                if mode == "keyframe" and not last_frame:
                    mode = "reference" if extra_refs else "image"
                elif mode == "image" and extra_refs:
                    mode = "reference"

                def _cb(pct: int, msg: str):
                    _update_node_fields(pid, nid, {"progress": pct, "meta": msg})

                r = studio_api.generate_video_omni(
                    settings,
                    prompt=full_p,
                    out_path=out_p,
                    mode=mode,
                    first_frame=first_frame,
                    last_frame=last_frame,
                    reference_paths=extra_refs[:5],
                    aspect_ratio=aspect,
                    resolution=res,
                    seconds=int(round(seconds)),
                    progress_cb=_cb,
                )

            dur = _probe_duration(out_p)
            return _update_node_fields(pid, nid, {
                "status": "done",
                "progress": 100,
                "duration": round(dur, 2),
                "asset_rel": rel,
                "asset_path": str(out_p),
                "asset_url": _asset_url(pid, rel),
                "meta": f"{r['model']} · {dur:.1f}s · {len(extra_refs) + (1 if first_frame else 0)}图锚定",
            })

        elif ntype == "compose":
            # Collect upstream video clips & audio tracks sorted by Y coordinate (or label order)
            clips = []
            audios = []
            for u, _ in ups:
                p = _resolve_node_asset_path(pid, u)
                if not p:
                    continue
                pos_y = (u.get("position") or {}).get("y", 0)
                if u.get("type") in ("shot_video", "local_media") and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm"):
                    clips.append((pos_y, u, p))
                elif u.get("type") == "audio":
                    audios.append((pos_y, u, p))
            clips.sort(key=lambda t: (t[0], t[1].get("id", "")))
            audios.sort(key=lambda t: (t[0], t[1].get("id", "")))
            if not clips:
                raise ValueError("请至少连线 1 个已生成的视频片段卡或本地视频素材到成片合成节点")

            w, h = (1080, 1920) if aspect == "9:16" else (1920, 1080)
            norm_dir = assets_dir / f"_norm_{nid}"
            if norm_dir.exists():
                shutil.rmtree(norm_dir, ignore_errors=True)
            norm_dir.mkdir(parents=True, exist_ok=True)

            norm_files = []
            for idx, (_, u, vp) in enumerate(clips):
                _update_node_fields(pid, nid, {"progress": 15 + int(45 * idx / max(len(clips), 1))})
                nf = norm_dir / f"c_{idx:03d}.mp4"
                vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,fps=30,format=yuv420p"
                cmd = [
                    FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(vp),
                    "-vf", vf,
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                    "-an", str(nf),
                ]
                r_ff = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
                if r_ff.returncode != 0:
                    raise RuntimeError(f"标准化片段 {idx+1} 失败: {r_ff.stderr[:240]}")
                norm_files.append(nf)

            concat_txt = norm_dir / "concat.txt"
            concat_txt.write_text("\n".join(f"file '{f.as_posix()}'" for f in norm_files), encoding="utf-8")
            merged_v = norm_dir / "merged_v.mp4"
            r_cat = subprocess.run(
                [FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(merged_v)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if r_cat.returncode != 0:
                raise RuntimeError(f"拼接视频失败: {r_cat.stderr[:240]}")

            rel = f"{nid}_final.mp4"
            out_p = assets_dir / rel
            _update_node_fields(pid, nid, {"progress": 75})

            if audios:
                a_txt = norm_dir / "audio_concat.txt"
                a_txt.write_text("\n".join(f"file '{ap.as_posix()}'" for (_, _, ap) in audios), encoding="utf-8")
                merged_a = norm_dir / "merged_a.m4a"
                subprocess.run(
                    [FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(a_txt), "-c:a", "aac", "-b:a", "192k", str(merged_a)],
                    check=True, capture_output=True,
                )
                r_mux = subprocess.run(
                    [
                        FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(merged_v), "-i", str(merged_a),
                        "-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "copy", "-c:a", "aac", "-shortest", "-movflags", "+faststart",
                        str(out_p),
                    ],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                if r_mux.returncode != 0:
                    raise RuntimeError(f"音视频封装失败: {r_mux.stderr[:240]}")
            else:
                shutil.copy2(merged_v, out_p)

            shutil.rmtree(norm_dir, ignore_errors=True)
            dur = _probe_duration(out_p)
            return _update_node_fields(pid, nid, {
                "status": "done",
                "progress": 100,
                "duration": round(dur, 2),
                "asset_rel": rel,
                "asset_path": str(out_p),
                "asset_url": _asset_url(pid, rel),
                "meta": f"{len(clips)} 镜合成 · {dur:.1f}s · {out_p.stat().st_size / 1048576:.1f}MB",
            })

        else:
            # script / local_media nodes are passive assets
            return _update_node_fields(pid, nid, {"status": "done", "progress": 100})

    except Exception as e:
        _update_node_fields(pid, nid, {"status": "error", "progress": 0, "error": str(e)})
        raise


def _topo_waves(canvas: dict[str, Any], subset_ids: Optional[set[str]] = None) -> list[list[str]]:
    nodes = [n for n in canvas.get("nodes") or [] if (subset_ids is None or n["id"] in subset_ids)]
    id_set = {n["id"] for n in nodes}
    indeg = {nid: 0 for nid in id_set}
    adj: dict[str, list[str]] = {nid: [] for nid in id_set}
    for e in canvas.get("edges") or []:
        s, t = e.get("source"), e.get("target")
        if s in id_set and t in id_set:
            adj[s].append(t)
            indeg[t] += 1
    waves = []
    ready = [nid for nid, d in indeg.items() if d == 0]
    while ready:
        waves.append(sorted(ready))
        nxt = []
        for u in ready:
            for v in adj[u]:
                indeg[v] -= 1
                if indeg[v] == 0:
                    nxt.append(v)
        ready = nxt
    return waves


def run_nodes_async(pid: str, node_ids: Optional[list[str]] = None, include_downstream: bool = False) -> dict[str, Any]:
    """Schedule topological execution of selected nodes (or entire canvas) in background."""
    canvas = load_canvas(pid)
    if node_ids:
        target_set: set[str] = set()
        for nid in node_ids:
            if include_downstream:
                target_set.update(_downstream_ids(canvas, nid))
            else:
                target_set.add(nid)
    else:
        target_set = {n["id"] for n in canvas.get("nodes") or [] if n.get("type") not in ("script", "local_media")}

    waves = _topo_waves(canvas, target_set)
    runnable = [nid for w in waves for nid in w if (_node_by_id(canvas, nid) or {}).get("type") not in ("script", "local_media")]

    def _worker():
        EVENTS.publish(pid, "run_start", {"nodes": runnable})
        try:
            for wave in waves:
                active = [nid for nid in wave if (_node_by_id(load_canvas(pid), nid) or {}).get("type") not in ("script", "local_media")]
                if not active:
                    continue
                futs = [_EXEC_POOL.submit(execute_node_sync, pid, nid) for nid in active]
                for f in futs:
                    try:
                        f.result()
                    except Exception:
                        pass
        finally:
            EVENTS.publish(pid, "run_done", {"nodes": runnable})

    threading.Thread(target=_worker, daemon=True, name=f"dag-run-{pid[:8]}").start()
    return {"scheduled": runnable, "waves": waves}


def _build_graph_from_plan(canvas: dict[str, Any], plan: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Convert structured LLM story/character plan into clean layered canvas nodes + edges."""
    if plan.get("title"):
        canvas["title"] = str(plan["title"])[:40]
    if plan.get("global_style"):
        canvas["global_style"] = str(plan["global_style"])

    nodes = canvas.setdefault("nodes", [])
    edges = canvas.setdefault("edges", [])
    existing_ids = {n["id"] for n in nodes}
    created_ids: list[str] = []

    def _add_node(nid: str, ntype: str, x: int, y: int, data: dict[str, Any]) -> str:
        base = nid
        k = 1
        while nid in existing_ids:
            nid = f"{base}_{k}"
            k += 1
        existing_ids.add(nid)
        nodes.append({"id": nid, "type": ntype, "position": {"x": x, "y": y}, "data": data})
        created_ids.append(nid)
        return nid

    def _add_edge(src: str, dst: str, kind: str) -> None:
        eid = f"e_{src}__{dst}"
        if any(e.get("id") == eid for e in edges):
            return
        edges.append({"id": eid, "source": src, "target": dst, "kind": kind})

    # Offset below existing nodes if canvas isn't empty
    y_base = 40
    if nodes:
        y_base = max(int((n.get("position") or {}).get("y", 0)) for n in nodes) + 260

    # Column 1 (x=40): Characters & Scenes
    cast_node_map: dict[str, str] = {}
    scene_node_map: dict[str, str] = {}
    cur_y = y_base
    for idx, ch in enumerate(plan.get("characters") or []):
        cid = ch.get("id") or f"char_{idx+1}"
        voice = ch.get("voice_id") or VOICE_PRESETS[idx % len(VOICE_PRESETS)]["id"]
        nid = _add_node(f"char_{cid}", "character", 40, cur_y, {
            "label": ch.get("name") or f"角色 {idx+1}",
            "cast_id": cid,
            "prompt": ch.get("prompt") or "",
            "voice_id": voice,
            "three_view": True,
            "status": "idle",
            "progress": 0,
        })
        cast_node_map[cid] = nid
        cur_y += 250

    for idx, sc in enumerate(plan.get("scenes") or []):
        sid = sc.get("id") or f"scene_{idx+1}"
        nid = _add_node(f"scene_{sid}", "scene", 40, cur_y, {
            "label": sc.get("name") or f"场景 {idx+1}",
            "scene_id": sid,
            "prompt": sc.get("prompt") or "",
            "status": "idle",
            "progress": 0,
        })
        scene_node_map[sid] = nid
        cur_y += 230

    # Column 2 (x=370): Shot Keyframe Images
    # Column 3 (x=700): Per-shot Audio + Video Clips
    shots = plan.get("shots") or []
    vid_ids = []
    aud_ids = []
    for idx, sh in enumerate(shots):
        sy = y_base + idx * 260
        sid = sh.get("id") or f"s{idx+1:02d}"
        img_nid = _add_node(f"img_{sid}", "shot_image", 370, sy, {
            "label": f"分镜 {idx+1} · {sh.get('title') or sid}",
            "prompt": sh.get("image_prompt") or sh.get("video_prompt") or "",
            "status": "idle",
            "progress": 0,
        })
        for cid in sh.get("cast_ids") or []:
            if cid in cast_node_map:
                _add_edge(cast_node_map[cid], img_nid, "ref_cast")
        sc_id = sh.get("scene_id") or ""
        if sc_id in scene_node_map:
            _add_edge(scene_node_map[sc_id], img_nid, "ref_scene")

        narration = (sh.get("narration") or "").strip()
        aud_nid = None
        if narration:
            speaker_cid = (sh.get("speaker_cast_id") or ((sh.get("cast_ids") or [""])[0]))
            voice = ""
            if speaker_cid in cast_node_map:
                cn = _node_by_id(canvas, cast_node_map[speaker_cid])
                voice = (cn.get("data") or {}).get("voice_id", "") if cn else ""
            aud_nid = _add_node(f"aud_{sid}", "audio", 700, sy + 125, {
                "label": f"配音 {idx+1}",
                "text": narration,
                "voice_id": voice or VOICE_PRESETS[0]["id"],
                "status": "idle",
                "progress": 0,
            })
            if speaker_cid in cast_node_map:
                _add_edge(cast_node_map[speaker_cid], aud_nid, "voice_bind")
            aud_ids.append(aud_nid)

        vid_nid = _add_node(f"vid_{sid}", "shot_video", 700, sy, {
            "label": f"视频 {idx+1}",
            "prompt": sh.get("video_prompt") or sh.get("image_prompt") or "",
            "mode": "reference",
            "seconds": int(sh.get("seconds") or 5),
            "camera_effect": ["zoom_in", "pan_right", "zoom_out", "pan_left"][idx % 4],
            "status": "idle",
            "progress": 0,
        })
        _add_edge(img_nid, vid_nid, "first_frame")
        for cid in sh.get("cast_ids") or []:
            if cid in cast_node_map:
                _add_edge(cast_node_map[cid], vid_nid, "ref_cast")
        if sc_id in scene_node_map:
            _add_edge(scene_node_map[sc_id], vid_nid, "ref_scene")
        if aud_nid:
            _add_edge(aud_nid, vid_nid, "audio_sync")
        vid_ids.append(vid_nid)

    # Column 4 (x=1040): Final Compose node
    if vid_ids:
        comp_y = y_base + max(0, (len(vid_ids) - 1) * 120)
        comp_nid = _add_node("compose_main", "compose", 1040, comp_y, {
            "label": "最终成片合成",
            "status": "idle",
            "progress": 0,
        })
        for vn in vid_ids:
            _add_edge(vn, comp_nid, "video_clip")
        for an in aud_ids:
            _add_edge(an, comp_nid, "audio_track")

    return canvas, created_ids


def handle_agent_chat(
    pid: str,
    message: str,
    skill: str = "auto",
    mentioned_ids: list[str] | None = None,
    auto_run: bool = False,
) -> dict[str, Any]:
    """Conversational Studio Agent: plans/edits canvas DAG nodes and optionally runs them."""
    canvas = load_canvas(pid)
    mentioned_ids = [m for m in (mentioned_ids or []) if _node_by_id(canvas, m)]
    canvas.setdefault("chat", []).append({
        "id": uuid.uuid4().hex[:8],
        "role": "user",
        "text": message,
        "mentions": mentioned_ids,
        "skill": skill,
        "ts": _now_iso(),
    })

    settings = studio_settings.load_settings()
    has_llm = bool((settings.get("gemini") or {}).get("api_key") or (settings.get("openai_compat") or {}).get("api_key"))

    # Case A: Editing specific @mentioned nodes
    if mentioned_ids and has_llm:
        node_summaries = [
            {"id": nid, "type": _node_by_id(canvas, nid)["type"], "data": _node_by_id(canvas, nid)["data"]}
            for nid in mentioned_ids
        ]
        sys_p = (
            "你是 AI 创作画布助手。用户选中了画布上若干节点并提出修改要求。"
            "请返回 JSON：{\"reply\": \"给用户的中文简短回复\", \"updates\": [{\"id\": \"节点ID\", \"prompt\": \"更新后的完整中英文混合视觉Prompt\", \"text\": \"若为音频节点则更新台词\"}], \"rerun_downstream\": true}"
        )
        usr_p = f"选中节点：{json.dumps(node_summaries, ensure_ascii=False)}\n用户指令：{message}"
        res = studio_api.chat_json(settings, sys_p, usr_p)
        updated_ids = []
        for u in res.get("updates") or []:
            nid = u.get("id")
            node = _node_by_id(canvas, nid)
            if not node:
                continue
            if u.get("prompt"):
                node["data"]["prompt"] = u["prompt"]
            if u.get("text"):
                node["data"]["text"] = u["text"]
            node["data"]["status"] = "idle"
            updated_ids.append(nid)
        reply = res.get("reply") or f"已更新 {len(updated_ids)} 个节点的提示词设定。"
        canvas["chat"].append({"id": uuid.uuid4().hex[:8], "role": "assistant", "text": reply, "ts": _now_iso()})
        save_canvas(canvas)
        EVENTS.publish(pid, "canvas_sync", canvas)
        if auto_run and updated_ids:
            run_nodes_async(pid, updated_ids, include_downstream=bool(res.get("rerun_downstream", True)))
        return {"reply": reply, "canvas": canvas, "affected": updated_ids}

    # Case B: Creating a full story / character pack graph
    voice_desc = ", ".join(f"{v['id']}({v['name']})" for v in VOICE_PRESETS)
    if has_llm:
        if skill == "character_pack":
            sys_p = (
                "你是专业动画/短剧角色美术总监。根据用户想法生成角色与场景资产设定 JSON（不生成分镜）。"
                f"可选配音音色：{voice_desc}。"
                "严格输出 JSON：{\"reply\": \"中文说明\", \"title\": \"项目名\", \"global_style\": \"统一画风描述\", "
                "\"characters\": [{\"id\": \"英文ID\", \"name\": \"中文名\", \"prompt\": \"详细英文+中文外观/五官/发型/服装特征\", \"voice_id\": \"音色ID\"}], "
                "\"scenes\": [{\"id\": \"英文ID\", \"name\": \"场景名\", \"prompt\": \"详细环境与光影描述\"}], \"shots\": []}"
            )
        else:
            sys_p = (
                "你是顶级多模态短剧导演，擅长保证长视频跨镜头人物建模一致性。根据用户想法，规划一套结构化画布资产图："
                "先定义固定角色（将生成三视图）和主场景，再规划 4~6 个连贯分镜，每个分镜显式绑定 cast_ids 和 scene_id。"
                f"可选配音音色：{voice_desc}。"
                "严格输出 JSON：{\"reply\": \"中文说明\", \"title\": \"短剧标题\", \"global_style\": \"全局统一画风与光影\", "
                "\"characters\": [{\"id\": \"hero\", \"name\": \"角色名\", \"prompt\": \"极详细外貌、五官、发型、服饰与标志配饰描述\", \"voice_id\": \"zh-CN-YunxiNeural\"}], "
                "\"scenes\": [{\"id\": \"main_scene\", \"name\": \"主场景名\", \"prompt\": \"环境建筑、光线与氛围\"}], "
                "\"shots\": [{\"id\": \"s01\", \"title\": \"镜头简名\", \"cast_ids\": [\"hero\"], \"scene_id\": \"main_scene\", \"speaker_cast_id\": \"hero\", "
                "\"image_prompt\": \"首帧构图/景别/人物动作与神态\", \"video_prompt\": \"动态运镜与人物动作变化\", \"narration\": \"该镜头中文旁白或对白\", \"seconds\": 5}]}"
            )
        plan = studio_api.chat_json(settings, sys_p, message, timeout=90)
        reply = plan.get("reply") or "已在画布上为你生成角色三视图、场景锚点与连线分镜，点击顶部「运行全部」或单节点即可生成！"
    else:
        # Offline template fallback when user hasn't filled API key yet (lets user immediately inspect canvas!)
        plan = {
            "title": (message[:16] or "新故事创作"),
            "global_style": "电影级写实暗紫霓虹赛博奇幻风，细腻布料与光影层次，统一色调，4K 无水印。",
            "characters": [
                {
                    "id": "hero",
                    "name": "主角·林墨",
                    "prompt": "年轻东方男性，黑色微乱短发，深邃琥珀色双眸，身穿暗紫色立领机能风衣配银色肩扣，修长身形，面部轮廓立体",
                    "voice_id": "zh-CN-YunxiNeural",
                }
            ],
            "scenes": [
                {
                    "id": "city_roof",
                    "name": "雨夜天台",
                    "prompt": "雨夜赛博都市摩天楼天台，远处紫蓝色霓虹与全息广告牌雾气朦胧，湿润地面反射霓虹倒影",
                }
            ],
            "shots": [] if skill == "character_pack" else [
                {
                    "id": "s01", "title": "远景登场", "cast_ids": ["hero"], "scene_id": "city_roof",
                    "image_prompt": "电影感中远景，林墨站在雨夜天台边缘，暗紫风衣衣角随风扬起，俯瞰灯火通明的城市",
                    "video_prompt": "镜头从后方缓缓推进并微弧环绕至侧面，雨丝斜落，风衣衣摆自然飘动",
                    "narration": f"围绕「{message[:24]}」，故事从这座雨夜之城拉开序幕。", "seconds": 5,
                },
                {
                    "id": "s02", "title": "眼神特写", "cast_ids": ["hero"], "scene_id": "city_roof",
                    "image_prompt": "电影级近景特写，林墨微微侧身回眸，霓虹紫光勾勒侧脸与琥珀眼眸，神情冷静坚定",
                    "video_prompt": "微距缓慢推镜，雨滴在背景虚化光斑中滑落，林墨眼神微微一凝",
                    "narration": "无论镜头如何切换，角色三视图锚点都将牢牢锁死人物五官与服装细节。", "seconds": 5,
                },
                {
                    "id": "s03", "title": "启程行动", "cast_ids": ["hero"], "scene_id": "city_roof",
                    "image_prompt": "低机位仰拍中景，林墨迈步走向天台霓虹光门，背影与侧影线条锐利",
                    "video_prompt": "跟拍镜头平稳向前推进，光影穿过风衣肩扣，画面充满大片动感",
                    "narration": "填好右上角 Gemini API Key 后，即可一键驱动全画布生成成片。", "seconds": 5,
                },
            ],
        }
        reply = (
            "检测到尚未配置 API Key，已先为你按模板在画布上搭好「角色三视图 + 场景卡 + 多参考连线分镜 + 成片合成」完整骨架！\n"
            "点击右上角「⚙ API 设置」填入 Gemini Key（支持 gemini-omni-1.2-flash）后，即可使用 AI 自动编剧并一键出片。"
        )

    canvas, created = _build_graph_from_plan(canvas, plan)
    canvas["chat"].append({"id": uuid.uuid4().hex[:8], "role": "assistant", "text": reply, "ts": _now_iso()})
    save_canvas(canvas)
    EVENTS.publish(pid, "canvas_sync", canvas)
    if auto_run and has_llm and created:
        run_nodes_async(pid, created, include_downstream=False)
    return {"reply": reply, "canvas": canvas, "created": created}
