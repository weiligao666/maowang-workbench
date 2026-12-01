#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
studio_api.py
Self-contained Python multimodal API client for Demon Studio Canvas:
  - Gemini Native REST (text/JSON LLM, VLM consistency QC, multi-ref Image Gen)
  - Gemini Omni 1.2 Flash Interactions API (text / first-frame / keyframe / multi-ref R2V)
  - OpenAI-Compatible REST (Qwen / DeepSeek / custom relays)
  - Local FFmpeg Ken Burns fallback (100% offline zero-cost preview)
Zero Node.js or C-drive dependency; runs natively inside embedded Python 3.13.
"""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import pathlib
import re
import subprocess
import time
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import requests

from runtime_env import resolve_executable

FFMPEG_BIN = resolve_executable(
    ("BILIFETCH_FFMPEG", "FFMPEG_BIN", "FFMPEG_PATH"),
    "ffmpeg",
    (
        str(pathlib.Path(__file__).resolve().parent.parent / "resources" / "app.asar.unpacked" / "resources" / "plugin" / "ffmpeg.exe"),
        r"D:\ffmpeg\bin\ffmpeg.exe",
    ),
)

TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}


def _file_to_b64_part(file_path: str | pathlib.Path) -> tuple[str, str]:
    p = pathlib.Path(file_path)
    mime, _ = mimetypes.guess_type(str(p))
    if not mime or not mime.startswith("image/"):
        mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
    data = base64.b64encode(p.read_bytes()).decode("ascii")
    return mime, data


def _extract_json_block(text: str) -> Any:
    raw = (text or "").strip()
    if not raw:
        raise ValueError("模型返回为空")
    # Strip markdown fences
    m = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", raw, re.I)
    if m:
        raw = m.group(1).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Try first { ... } or [ ... ]
        s_obj = raw.find("{")
        e_obj = raw.rfind("}")
        if s_obj >= 0 and e_obj > s_obj:
            return json.loads(raw[s_obj : e_obj + 1])
        raise


def _gemini_base(settings: dict[str, Any]) -> tuple[str, str]:
    gm = settings.get("gemini") or {}
    base = (gm.get("base_url") or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
    key = (gm.get("api_key") or "").strip()
    return base, key


def test_api_connection(settings: dict[str, Any], target: str = "gemini") -> dict[str, Any]:
    """Quick live connectivity test for the Settings modal."""
    t0 = time.time()
    if target == "openai_compat":
        oc = settings.get("openai_compat") or {}
        base = (oc.get("base_url") or "").strip().rstrip("/")
        key = (oc.get("api_key") or "").strip()
        model = (oc.get("llm_model") or "qwen-plus").strip()
        if not key:
            return {"ok": False, "message": "未填写 OpenAI 兼容 API Key"}
        try:
            r = requests.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 8},
                timeout=20,
            )
            ms = int((time.time() - t0) * 1000)
            if r.ok:
                return {"ok": True, "latency_ms": ms, "message": f"连接成功 ({model}, {ms}ms)"}
            return {"ok": False, "latency_ms": ms, "message": f"HTTP {r.status_code}: {r.text[:200]}"}
        except Exception as e:
            return {"ok": False, "message": f"请求失败: {e}"}

    base, key = _gemini_base(settings)
    if not key:
        return {"ok": False, "message": "未填写 Gemini API Key"}
    llm_model = ((settings.get("gemini") or {}).get("llm_model") or "gemini-3.8-flash").strip().removeprefix("models/")
    try:
        r = requests.post(
            f"{base}/models/{llm_model}:generateContent",
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json={"contents": [{"parts": [{"text": "Reply OK"}]}], "generationConfig": {"maxOutputTokens": 8}},
            timeout=20,
        )
        ms = int((time.time() - t0) * 1000)
        if r.ok:
            return {"ok": True, "latency_ms": ms, "message": f"Gemini 连通成功 ({llm_model}, {ms}ms)"}
        return {"ok": False, "latency_ms": ms, "message": f"HTTP {r.status_code}: {r.text[:220]}"}
    except Exception as e:
        return {"ok": False, "message": f"连接失败: {e}"}


def chat_json(
    settings: dict[str, Any],
    system_prompt: str,
    user_prompt: str,
    image_paths: list[str] | None = None,
    model_override: str | None = None,
    timeout: int = 90,
) -> dict[str, Any]:
    """Call configured LLM (Gemini or OpenAI-compat) and parse a JSON object response."""
    provider = settings.get("provider") or "gemini"
    gm = settings.get("gemini") or {}
    oc = settings.get("openai_compat") or {}

    use_gemini = bool(image_paths) or (provider == "gemini" and gm.get("api_key")) or (not oc.get("api_key") and gm.get("api_key"))

    if use_gemini:
        base, key = _gemini_base(settings)
        if not key:
            raise RuntimeError("请先点击右上角「API 设置」填写 Gemini API Key")
        model = (model_override or gm.get("llm_model") or "gemini-3.8-flash").strip().removeprefix("models/")
        parts: list[dict[str, Any]] = []
        for ip in (image_paths or [])[:6]:
            if ip and os.path.isfile(ip):
                mime, b64 = _file_to_b64_part(ip)
                parts.append({"inlineData": {"mimeType": mime, "data": b64}})
        parts.append({"text": user_prompt})
        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4},
        }
        if system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        r = requests.post(
            f"{base}/models/{model}:generateContent",
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json=payload,
            timeout=timeout,
        )
        if not r.ok:
            raise RuntimeError(f"Gemini LLM HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
        cand_parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
        txt = "".join(p.get("text", "") for p in cand_parts if isinstance(p, dict))
        return _extract_json_block(txt)

    # OpenAI-compatible fallback
    base = (oc.get("base_url") or "").strip().rstrip("/")
    key = (oc.get("api_key") or "").strip()
    model = (model_override or oc.get("llm_model") or "qwen-plus").strip()
    if not key:
        raise RuntimeError("请先点击右上角「API 设置」填写 Gemini 或 OpenAI 兼容 API Key")
    r = requests.post(
        f"{base}/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.4,
        },
        timeout=timeout,
    )
    if not r.ok:
        raise RuntimeError(f"LLM HTTP {r.status_code}: {r.text[:300]}")
    txt = (((r.json().get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
    return _extract_json_block(txt)


def generate_image(
    settings: dict[str, Any],
    prompt: str,
    out_path: str | pathlib.Path,
    aspect_ratio: str = "16:9",
    reference_paths: list[str] | None = None,
    model_override: str | None = None,
    timeout: int = 180,
) -> dict[str, Any]:
    """Generate an image via Gemini native image model (supporting up to 6 reference images)."""
    base, key = _gemini_base(settings)
    if not key:
        raise RuntimeError("请先在右上角「API 设置」填写 Gemini API Key 以生成图片")
    gm = settings.get("gemini") or {}
    model = (model_override or gm.get("image_model") or "gemini-3.1-flash-image").strip().removeprefix("models/")

    parts: list[dict[str, Any]] = []
    used_refs = 0
    for rp in (reference_paths or [])[:6]:
        if rp and os.path.isfile(rp):
            mime, b64 = _file_to_b64_part(rp)
            parts.append({"inlineData": {"mimeType": mime, "data": b64}})
            used_refs += 1
    parts.append({"text": prompt.strip()})

    payload: dict[str, Any] = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "responseModalities": ["IMAGE", "TEXT"],
            "imageConfig": {"aspectRatio": aspect_ratio},
        },
    }

    t0 = time.time()
    r = requests.post(
        f"{base}/models/{model}:generateContent",
        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
        json=payload,
        timeout=timeout,
    )
    if not r.ok:
        raise RuntimeError(f"Gemini 生图 HTTP {r.status_code}: {r.text[:320]}")
    data = r.json()
    cand_parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
    img_bytes = None
    for part in cand_parts:
        inline = part.get("inlineData") or part.get("inline_data")
        if inline and inline.get("data"):
            img_bytes = base64.b64decode(inline["data"])
            break
    if not img_bytes:
        txt = " ".join(p.get("text", "") for p in cand_parts if isinstance(p, dict)).strip()
        raise RuntimeError(f"生图接口未返回图像数据: {txt[:200] or 'empty response'}")

    dst = pathlib.Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(img_bytes)
    return {
        "out_path": str(dst),
        "bytes": len(img_bytes),
        "model": model,
        "refs_used": used_refs,
        "elapsed": round(time.time() - t0, 1),
    }


def generate_video_omni(
    settings: dict[str, Any],
    prompt: str,
    out_path: str | pathlib.Path,
    mode: str = "reference",
    first_frame: str | None = None,
    last_frame: str | None = None,
    reference_paths: list[str] | None = None,
    aspect_ratio: str = "16:9",
    resolution: str = "720P",
    seconds: int = 5,
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> dict[str, Any]:
    """
    Generate video via Gemini Omni 1.2 Flash Interactions API.
    Supports text, image (first-frame), keyframe (first+last), and reference (up to 6 images!).
    """
    base, key = _gemini_base(settings)
    if not key:
        raise RuntimeError("请先在右上角「API 设置」填写 Gemini API Key 以调用 gemini-omni-1.2-flash")
    gm = settings.get("gemini") or {}
    model = (gm.get("video_model") or "gemini-omni-1.2-flash").strip().removeprefix("models/")

    # Collect unique existing reference images (up to 6)
    refs_paths: list[str] = []
    if mode == "keyframe":
        if first_frame and os.path.isfile(first_frame):
            refs_paths.append(first_frame)
        if last_frame and os.path.isfile(last_frame):
            refs_paths.append(last_frame)
    elif mode == "image":
        cand = first_frame or ((reference_paths or [None])[0])
        if cand and os.path.isfile(cand):
            refs_paths.append(cand)
    elif mode == "reference":
        for p in [first_frame, *(reference_paths or [])]:
            if p and os.path.isfile(p) and p not in refs_paths:
                refs_paths.append(p)
        refs_paths = refs_paths[:6]

    has_both_frames = mode == "keyframe" and len(refs_paths) == 2
    sec = max(3, min(10 if has_both_frames else 15, int(round(seconds or 5))))
    ratio = aspect_ratio if aspect_ratio in ("16:9", "9:16") else "16:9"
    res_l = resolution.lower() if resolution.upper() in ("360P", "720P", "1080P", "4K") else "720p"

    if refs_paths:
        if mode == "reference":
            prefix = "将附图用作视觉与角色一致性参考（首张为场景/首帧构图，其余为角色/场景设定图）。"
        elif has_both_frames:
            prefix = "按顺序使用附图作为首帧和尾帧。"
        else:
            prefix = "将附图用作首帧。"
        input_field: Any = [
            {"type": "image", "mime_type": mime, "data": b64}
            for (mime, b64) in (_file_to_b64_part(p) for p in refs_paths)
        ] + [{"type": "text", "text": prefix + prompt.strip()}]
    else:
        input_field = prompt.strip()

    body = {
        "model": model,
        "input": input_field,
        "background": True,
        "store": True,
        "response_format": {
            "type": "video",
            "delivery": "uri",
            "aspect_ratio": ratio,
            "resolution": res_l,
            "duration": f"{sec}s",
        },
    }

    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    t0 = time.time()
    if progress_cb:
        progress_cb(10, f"提交 {model} ({mode}, {len(refs_paths)} 张参考图, {sec}s)...")

    r = requests.post(f"{base}/interactions", headers=headers, json=body, timeout=120)
    if not r.ok:
        raise RuntimeError(f"Gemini Omni 提交失败 HTTP {r.status_code}: {r.text[:320]}")
    job = r.json()
    inter_id = job.get("id") or ""
    if not inter_id:
        raise RuntimeError(f"Gemini Omni 未返回任务 ID: {str(job)[:240]}")

    # Poll interaction until completed
    deadline = time.time() + 18 * 60
    poll_n = 0
    while True:
        status = (job.get("status") or "").lower()
        if status in ("completed", "succeeded", "done"):
            break
        if status in ("failed", "cancelled", "error"):
            err = job.get("error") or job
            raise RuntimeError(f"Gemini Omni 生成失败: {str(err)[:300]}")
        if time.time() > deadline:
            raise RuntimeError("Gemini Omni 视频生成超时 (18分钟)")
        time.sleep(5.0)
        poll_n += 1
        if progress_cb:
            pct = min(85, 15 + poll_n * 4)
            progress_cb(pct, f"云端渲染中 ({int(time.time() - t0)}s)...")
        pr = requests.get(f"{base}/interactions/{inter_id}", headers={"x-goog-api-key": key}, timeout=45)
        if pr.status_code in TRANSIENT_HTTP:
            continue
        if not pr.ok:
            raise RuntimeError(f"轮询状态失败 HTTP {pr.status_code}: {pr.text[:240]}")
        job = pr.json()

    # Extract video URI from outputs
    uri = ""
    for out in job.get("outputs") or []:
        if not isinstance(out, dict):
            continue
        if out.get("type") == "video" and out.get("uri"):
            uri = out["uri"]
            break
        if out.get("uri") and "files/" in str(out.get("uri")):
            uri = out["uri"]
            break
    if not uri:
        raise RuntimeError(f"Gemini Omni 完成但未返回视频 URI: {str(job)[:300]}")

    if progress_cb:
        progress_cb(90, "等待文件就绪并下载视频...")

    # Normalize file endpoint relative to configured base
    m_fid = re.search(r"files/([\w-]+)", uri)
    if not m_fid:
        raise RuntimeError(f"无法解析视频文件 URI: {uri}")
    file_id = m_fid.group(1)
    file_meta_url = f"{base}/files/{file_id}"
    for _ in range(60):
        mr = requests.get(file_meta_url, headers={"x-goog-api-key": key}, timeout=30)
        if mr.ok:
            st = (mr.json().get("state") or "").upper()
            if st == "ACTIVE" or not st:
                break
            if st == "FAILED":
                raise RuntimeError("Google Files 视频文件状态 FAILED")
        time.sleep(2.5)

    dl_url = f"{base}/files/{file_id}:download?alt=media"
    dr = requests.get(dl_url, headers={"x-goog-api-key": key}, timeout=180, stream=True)
    if not dr.ok:
        raise RuntimeError(f"下载生成视频失败 HTTP {dr.status_code}: {dr.text[:200]}")

    dst = pathlib.Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    total_b = 0
    with open(dst, "wb") as f:
        for chunk in dr.iter_content(chunk_size=1 << 18):
            if chunk:
                f.write(chunk)
                total_b += len(chunk)

    if progress_cb:
        progress_cb(100, "视频生成完成")
    return {
        "out_path": str(dst),
        "bytes": total_b,
        "seconds": sec,
        "model": model,
        "refs_used": len(refs_paths),
        "elapsed": round(time.time() - t0, 1),
    }


def generate_video_kenburns(
    image_path: str | pathlib.Path,
    out_path: str | pathlib.Path,
    seconds: float = 5.0,
    aspect_ratio: str = "16:9",
    effect: str = "zoom_in",
) -> dict[str, Any]:
    """Offline FFmpeg Ken Burns motion clip from a keyframe image."""
    w, h = (1080, 1920) if aspect_ratio == "9:16" else (1920, 1080)
    fps = 30
    dur = max(2.0, float(seconds or 5.0))
    frames = max(60, int(round(dur * fps)))

    if effect == "zoom_out":
        zp = f"zoompan=z='max(1.18-0.18*on/{frames},1.0)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={w}x{h}:fps={fps}"
    elif effect == "pan_right":
        zp = f"zoompan=z='1.12':x='(iw-iw/zoom)*on/{frames}':y='ih/2-(ih/zoom/2)':d={frames}:s={w}x{h}:fps={fps}"
    elif effect == "pan_left":
        zp = f"zoompan=z='1.12':x='(iw-iw/zoom)*(1-on/{frames})':y='ih/2-(ih/zoom/2)':d={frames}:s={w}x{h}:fps={fps}"
    else:
        zp = f"zoompan=z='min(1.0+0.16*on/{frames},1.16)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={w}x{h}:fps={fps}"

    vf = f"scale={w*2}:{h*2}:force_original_aspect_ratio=increase,crop={w*2}:{h*2},{zp},format=yuv420p"
    dst = pathlib.Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-i", str(image_path),
        "-vf", vf,
        "-t", f"{dur:.2f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(dst),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg Ken Burns 渲染失败: {res.stderr[:300]}")
    return {"out_path": str(dst), "bytes": dst.stat().st_size, "seconds": dur, "model": "local-kenburns"}


def qc_check_consistency(
    settings: dict[str, Any],
    shot_image_path: str,
    ref_image_paths: list[str],
    cast_names: list[str],
) -> dict[str, Any]:
    """VLM consistency check comparing a generated shot keyframe against character/scene anchor sheets."""
    gm = settings.get("gemini") or {}
    if not gm.get("api_key") or not ref_image_paths:
        return {"score": 100, "verdict": "skip", "issues": "", "fix_hint": ""}
    qc_model = (gm.get("qc_model") or gm.get("llm_model") or "gemini-3.8-flash").strip()
    imgs = [p for p in ref_image_paths if p and os.path.isfile(p)][:4] + [shot_image_path]
    names = "、".join(cast_names) if cast_names else "主角"
    sys_p = (
        "你是电影级多模态视觉质检专家。前面几张图是原始角色设定三视图/场景设定图，最后一张图是新生成的分镜首帧。"
        "请严格评估最后一张分镜图中的人物五官、发型、服装与画风是否与原始设定图保持一致。"
        "仅输出 JSON：{\"score\": 0到100整数, \"verdict\": \"pass\"|\"warn\"|\"fail\", \"issues\": \"简要问题\", \"fix_hint\": \"若需重绘的英文补充修正提示词\"}"
    )
    usr_p = f"检查目标角色：{names}。请输出一致性评分与修正建议 JSON。"
    try:
        res = chat_json(settings, sys_p, usr_p, image_paths=imgs, model_override=qc_model, timeout=45)
        score = int(res.get("score", 80))
        return {
            "score": max(0, min(100, score)),
            "verdict": str(res.get("verdict") or ("pass" if score >= 75 else "fail")),
            "issues": str(res.get("issues") or ""),
            "fix_hint": str(res.get("fix_hint") or ""),
        }
    except Exception as e:
        return {"score": 85, "verdict": "warn", "issues": f"QC 跳过: {e}", "fix_hint": ""}
