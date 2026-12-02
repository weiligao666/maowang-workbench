#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
collector_server.py — 魔王工作台 · 100% 原创开源多平台解析下载 & 本地离线文案提取引擎 (默认端口 8860)

完全基于开源生态构建（零第三方闭源组件）：
  1. 多平台公开链接 / 分享口令提取 + 批量解析 + 并发下载 + 失败重试（基于 yt-dlp + ffmpeg）
  2. 本地离线视频/音频文案提取 + SRT 字幕导出（基于开源 sherpa-onnx / SenseVoice 或 faster-whisper）

运行方式:
  python collector_server.py --host 127.0.0.1 --port 8860
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from typing import Any

import atexit
from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory
from werkzeug.exceptions import HTTPException

HERE = pathlib.Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
UI_DIR = HERE / "ui"

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from live_recorder import LiveRecorderManager
import plugin_loader

app = Flask(__name__, static_folder=None)

# 外部插件（公开仓为空插槽；私有构建把插件放进 resources/plugins/<id>/）
PLUGINS = plugin_loader.load_plugins(PROJECT_ROOT)
PLUGIN_JOBS: dict[str, dict[str, Any]] = {}
_PLUGIN_JOB_LOCK = threading.Lock()
_PLUGIN_COND = threading.Condition(_PLUGIN_JOB_LOCK)
_PLUGIN_QUEUE: list[str] = []
_PLUGIN_PROCS: dict[str, subprocess.Popen] = {}
_PLUGIN_ACTIVE = 0
_PLUGIN_MAX_WORKERS = 3

URL_RE = re.compile(r"https?://[^\s<>\"'\]\)\u4e00-\u9fff]+", re.IGNORECASE)
SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')

_STATE_LOCK = threading.Lock()
DOWNLOAD_JOBS: dict[str, dict[str, Any]] = {}
ASR_JOBS: dict[str, dict[str, Any]] = {}
ASR_BATCH_JOBS: dict[str, dict[str, Any]] = {}
_SHERPA_LOCK = threading.Lock()
_SHERPA_CACHE: dict[tuple[str, str, str], Any] = {}
_PICK_LOCK = threading.Lock()


@app.after_request
def _cors(resp):
    resp.headers.setdefault("Access-Control-Allow-Origin", "*")
    resp.headers.setdefault("Access-Control-Allow-Headers", "Content-Type")
    resp.headers.setdefault("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
    return resp


@app.errorhandler(HTTPException)
def _json_http_error(exc: HTTPException):
    """统一把 abort(4xx/5xx) 变成 JSON，前端才能直接读 description。"""
    payload = {
        "ok": False,
        "code": exc.code,
        "error": exc.description or exc.name,
        "description": exc.description or exc.name,
    }
    resp = jsonify(payload)
    resp.status_code = exc.code or 500
    return resp


def get_downloads_dir() -> pathlib.Path:
    raw = (os.environ.get("COLLECTOR_OUTDIR") or os.environ.get("STUDIO_MEDIA_DIR") or "").strip()
    d = pathlib.Path(raw) if raw else (PROJECT_ROOT / "downloads")
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_config_dir() -> pathlib.Path:
    raw = (os.environ.get("STUDIO_DATA_DIR") or "").strip()
    d = pathlib.Path(raw) if raw else (PROJECT_ROOT / "studio-data")
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_temp_dir() -> pathlib.Path:
    """Keep all temporary audio/clip scratch files inside studio-data/tmp (never pollute C:\\ %TEMP%)."""
    d = get_config_dir() / "tmp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_settings_file() -> pathlib.Path:
    return get_config_dir() / "collector_settings.json"


def get_cookies_file() -> pathlib.Path:
    return get_config_dir() / "collector_cookies.txt"


def load_collector_settings() -> dict[str, Any]:
    defaults = {
        "save_dir": str(get_downloads_dir()),
        "parallel": 3,
        "quality": "best",       # best | 1080p | 720p | audio_mp3
        "name_rule": "index_title",  # index_title | author_title | title
        "dir_by_author": False,
        "skip_existing": True,
        "browser_cookies": "",   # "" | edge | chrome | firefox
        "asr_model_dir": "",
        "asr_language": "auto",  # auto | zh | en | ja | ko | yue
    }
    p = get_settings_file()
    if p.is_file():
        try:
            saved = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                defaults.update({k: v for k, v in saved.items() if v is not None})
        except Exception:
            pass
    if not defaults.get("save_dir"):
        defaults["save_dir"] = str(get_downloads_dir())
    if not defaults.get("asr_model_dir"):
        detected = auto_detect_asr_model_dir()
        if detected:
            defaults["asr_model_dir"] = detected
    return defaults


def save_collector_settings(patch: dict[str, Any]) -> dict[str, Any]:
    cur = load_collector_settings()
    for k in (
        "save_dir", "parallel", "quality", "name_rule",
        "dir_by_author", "skip_existing", "browser_cookies",
        "asr_model_dir", "asr_language",
    ):
        if k in patch:
            cur[k] = patch[k]
    cur["parallel"] = max(1, min(5, int(cur.get("parallel") or 3)))
    p = get_settings_file()
    p.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return cur


def resolve_bin(env_keys: tuple[str, ...], cmd: str) -> str:
    for k in env_keys:
        v = (os.environ.get(k) or "").strip()
        if v and pathlib.Path(v).is_file():
            return v
    found = shutil.which(cmd)
    if found:
        return found
    for local_dir in (PROJECT_ROOT / "bin", PROJECT_ROOT / "media-engine" / "bin", HERE / "bin"):
        exe = local_dir / (f"{cmd}.exe" if os.name == "nt" else cmd)
        if exe.is_file():
            return str(exe)
    return ""


def detect_ytdlp() -> tuple[str, str]:
    """Return (mode, location): ('python', 'yt_dlp') or ('binary', path) or ('missing', '')."""
    try:
        import yt_dlp  # noqa: F401
        return ("python", "yt_dlp")
    except Exception:
        pass
    bin_path = resolve_bin(("YTDLP_BIN", "YT_DLP_PATH"), "yt-dlp")
    if bin_path:
        return ("binary", bin_path)
    return ("missing", "")


def detect_asr_runtime() -> dict[str, Any]:
    has_sherpa = False
    has_whisper = False
    try:
        import sherpa_onnx  # noqa: F401
        has_sherpa = True
    except Exception:
        pass
    try:
        import faster_whisper  # noqa: F401
        has_whisper = True
    except Exception:
        pass
    settings = load_collector_settings()
    model_dir = settings.get("asr_model_dir") or auto_detect_asr_model_dir()
    model_ok = bool(model_dir and is_valid_sensevoice_dir(pathlib.Path(model_dir)))
    return {
        "sherpa_onnx": has_sherpa,
        "faster_whisper": has_whisper,
        "model_dir": model_dir,
        "model_ready": model_ok,
        "ready": (has_sherpa and model_ok) or has_whisper,
    }


def is_valid_sensevoice_dir(d: pathlib.Path) -> bool:
    if not d.is_dir():
        return False
    has_tokens = (d / "tokens.txt").is_file()
    has_model = (d / "model.int8.onnx").is_file() or (d / "model.onnx").is_file()
    return has_tokens and has_model


def auto_detect_asr_model_dir() -> str:
    env_dir = (os.environ.get("ASR_MODEL_DIR") or "").strip()
    candidates = []
    if env_dir:
        candidates.append(pathlib.Path(env_dir))
    candidates.extend([
        PROJECT_ROOT / "models" / "sensevoice",
        PROJECT_ROOT / "models",
        HERE / "models" / "sensevoice",
        HERE / "models",
    ])
    for c in candidates:
        if is_valid_sensevoice_dir(c):
            return str(c)
    return ""


def detect_platform(url: str) -> str:
    u = url.lower()
    if "douyin.com" in u or "iesdouyin.com" in u:
        return "抖音"
    if "kuaishou.com" in u or "chenzhongtech.com" in u or "kwai.com" in u:
        return "快手"
    if "xiaohongshu.com" in u or "xhslink.com" in u:
        return "小红书"
    if "bilibili.com" in u or "b23.tv" in u:
        return "B站"
    if "ixigua.com" in u:
        return "西瓜视频"
    if "youtube.com" in u or "youtu.be" in u:
        return "YouTube"
    if "tiktok.com" in u:
        return "TikTok"
    if "weibo.com" in u or "weibo.cn" in u:
        return "微博"
    return "通用链接"


def extract_urls_from_text(raw: str) -> list[str]:
    """Extract deduplicated HTTP(S) URLs from share copy/paste text or multi-line links."""
    found = URL_RE.findall(raw or "")
    out: list[str] = []
    seen = set()
    for item in found:
        cleaned = item.rstrip(".,;:!?，。；：！？】）》」』")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def sanitize_filename(name: str, max_len: int = 80) -> str:
    clean = SAFE_NAME_RE.sub("_", (name or "").strip()).strip(" .")
    if not clean:
        clean = "untitled"
    return clean[:max_len]


def _build_ytdlp_base_cmd(settings: dict[str, Any]) -> list[str]:
    mode, loc = detect_ytdlp()
    if mode == "python":
        cmd = [sys.executable, "-m", "yt_dlp"]
    elif mode == "binary":
        cmd = [loc]
    else:
        raise RuntimeError("未检测到 yt-dlp，请先安装：pip install yt-dlp 或下载 yt-dlp.exe 放入 PATH")

    cmd.extend(["--no-warnings", "--ignore-errors"])
    ffmpeg_bin = resolve_bin(("FFMPEG_BIN", "FFMPEG_PATH"), "ffmpeg")
    if ffmpeg_bin:
        cmd.extend(["--ffmpeg-location", str(pathlib.Path(ffmpeg_bin).parent)])

    ck_file = get_cookies_file()
    browser = (settings.get("browser_cookies") or "").strip().lower()
    if ck_file.is_file() and ck_file.stat().st_size > 16:
        cmd.extend(["--cookies", str(ck_file)])
    elif browser in ("edge", "chrome", "firefox", "brave", "chromium"):
        cmd.extend(["--cookies-from-browser", browser])
    return cmd


def _run_subprocess(cmd: list[str], timeout: int = 90) -> tuple[int, str, str]:
    creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    p = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=creation,
        env=env,
    )
    return p.returncode, p.stdout, p.stderr


def parse_single_url(url: str, settings: dict[str, Any]) -> list[dict[str, Any]]:
    """Use yt-dlp metadata dump to inspect a single link or playlist/profile without downloading."""
    cmd = _build_ytdlp_base_cmd(settings)
    cmd.extend(["--dump-single-json", "--flat-playlist", "--no-download", url])
    rc, out, err = _run_subprocess(cmd, timeout=75)
    if rc != 0 and not out.strip():
        hint = (err.strip().splitlines()[-1] if err.strip() else "解析失败，部分平台需先配置浏览器 Cookie")
        return [{
            "id": uuid.uuid4().hex[:8],
            "url": url,
            "platform": detect_platform(url),
            "title": "(解析失败)",
            "author": "-",
            "duration": 0,
            "likes": 0,
            "views": 0,
            "thumbnail": "",
            "resolution": "-",
            "parse_ok": False,
            "error": hint[:220],
        }]

    items: list[dict[str, Any]] = []
    try:
        data = json.loads(out)
    except Exception:
        # Some multi-line JSON outputs
        data = None
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    data = json.loads(line)
                    break
                except Exception:
                    continue
    if not isinstance(data, dict):
        return [{
            "id": uuid.uuid4().hex[:8],
            "url": url,
            "platform": detect_platform(url),
            "title": "(返回格式异常)",
            "author": "-",
            "duration": 0,
            "likes": 0,
            "views": 0,
            "thumbnail": "",
            "resolution": "-",
            "parse_ok": False,
            "error": "未能解析 JSON 元数据",
        }]

    entries = data.get("entries")
    raw_list = entries if isinstance(entries, list) and entries else [data]
    for ent in raw_list[:200]:
        if not isinstance(ent, dict):
            continue
        ent_url = ent.get("webpage_url") or ent.get("url") or url
        if ent_url and not ent_url.startswith("http"):
            ent_url = url
        w = ent.get("width") or 0
        h = ent.get("height") or 0
        res_txt = f"{w}x{h}" if (w and h) else (ent.get("resolution") or "自动最高")
        items.append({
            "id": uuid.uuid4().hex[:8],
            "url": ent_url,
            "platform": detect_platform(ent_url),
            "title": (ent.get("title") or ent.get("description") or "未命名作品").strip()[:120],
            "author": (ent.get("uploader") or ent.get("channel") or ent.get("creator") or "未知作者").strip()[:48],
            "duration": int(ent.get("duration") or 0),
            "likes": int(ent.get("like_count") or 0),
            "views": int(ent.get("view_count") or 0),
            "thumbnail": ent.get("thumbnail") or "",
            "resolution": res_txt,
            "parse_ok": True,
            "error": "",
        })
    return items


def _format_selector(quality: str) -> list[str]:
    if quality == "audio_mp3":
        return ["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "0"]
    if quality == "1080p":
        return ["-f", "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b", "--merge-output-format", "mp4"]
    if quality == "720p":
        return ["-f", "bv*[height<=720]+ba/b[height<=720]/b", "--merge-output-format", "mp4"]
    return ["-f", "bv*+ba/b", "--merge-output-format", "mp4"]


def _run_download_job(jid: str, items: list[dict[str, Any]], settings: dict[str, Any]) -> None:
    save_dir = pathlib.Path(settings.get("save_dir") or get_downloads_dir())
    save_dir.mkdir(parents=True, exist_ok=True)
    parallel = max(1, min(5, int(settings.get("parallel") or 3)))
    quality = settings.get("quality") or "best"
    name_rule = settings.get("name_rule") or "index_title"
    dir_by_author = bool(settings.get("dir_by_author"))
    skip_existing = bool(settings.get("skip_existing", True))

    def log(msg: str) -> None:
        with _STATE_LOCK:
            job = DOWNLOAD_JOBS.get(jid)
            if job:
                job["logs"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
                if len(job["logs"]) > 300:
                    job["logs"] = job["logs"][-300:]

    def dl_one(idx: int, item: dict[str, Any]) -> None:
        url = item.get("url") or ""
        title = sanitize_filename(item.get("title") or f"video_{idx+1}")
        author = sanitize_filename(item.get("author") or "unknown", 32)
        target_dir = (save_dir / author) if dir_by_author else save_dir
        target_dir.mkdir(parents=True, exist_ok=True)

        if name_rule == "author_title":
            stem = f"{author}_{title}"
        elif name_rule == "title":
            stem = title
        else:
            stem = f"{idx+1:03d}_{title}"

        out_tpl = str(target_dir / f"{stem}.%(ext)s")
        with _STATE_LOCK:
            job = DOWNLOAD_JOBS[jid]
            job["items"][idx]["status"] = "downloading"
            job["items"][idx]["error"] = ""

        try:
            cmd = _build_ytdlp_base_cmd(settings)
            cmd.extend(_format_selector(quality))
            if skip_existing:
                cmd.append("--no-overwrites")
            cmd.extend(["--print", "after_move:filepath", "-o", out_tpl, url])

            log(f"开始下载 #{idx+1}: {title}")
            rc, out, err = _run_subprocess(cmd, timeout=600)
            saved_path = ""
            for line in reversed(out.splitlines()):
                cand = line.strip()
                if cand and pathlib.Path(cand).is_file():
                    saved_path = cand
                    break

            if rc == 0:
                with _STATE_LOCK:
                    job = DOWNLOAD_JOBS[jid]
                    job["items"][idx]["status"] = "done"
                    job["items"][idx]["file_path"] = saved_path
                    job["done"] += 1
                log(f"下载完成 #{idx+1}: {pathlib.Path(saved_path).name if saved_path else stem}")
            else:
                reason = (err.strip().splitlines()[-1] if err.strip() else f"yt-dlp 退出码 {rc}")[:220]
                with _STATE_LOCK:
                    job = DOWNLOAD_JOBS[jid]
                    job["items"][idx]["status"] = "failed"
                    job["items"][idx]["error"] = reason
                    job["failed"] += 1
                log(f"下载失败 #{idx+1}: {reason}")
        except Exception as exc:
            with _STATE_LOCK:
                job = DOWNLOAD_JOBS[jid]
                job["items"][idx]["status"] = "failed"
                job["items"][idx]["error"] = str(exc)[:220]
                job["failed"] += 1
            log(f"下载异常 #{idx+1}: {exc}")

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=parallel) as pool:
            futs = [pool.submit(dl_one, i, it) for i, it in enumerate(items)]
            concurrent.futures.wait(futs)
        with _STATE_LOCK:
            job = DOWNLOAD_JOBS[jid]
            job["status"] = "done"
            job["finished_at"] = time.time()
        log("本批下载任务已全部处理完毕。")
    except Exception as exc:
        with _STATE_LOCK:
            job = DOWNLOAD_JOBS[jid]
            job["status"] = "error"
            job["error"] = str(exc)


# ─────────────────────────── 离线文案提取 (SenseVoice / Whisper) ───────────────────────────
def _fmt_srt_time(sec: float) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    ms = int(round((sec - int(sec)) * 1000))
    if ms >= 1000:
        s += 1
        ms = 0
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _segments_to_srt(segments: list[dict[str, Any]]) -> str:
    lines = []
    for i, seg in enumerate(segments, 1):
        txt = (seg.get("text") or "").strip()
        if not txt:
            continue
        lines.append(str(i))
        lines.append(f"{_fmt_srt_time(seg['start'])} --> {_fmt_srt_time(seg['end'])}")
        lines.append(txt)
        lines.append("")
    return "\n".join(lines).strip()


def _extract_wav_16k(media_path: pathlib.Path, out_wav: pathlib.Path) -> float:
    ffmpeg = resolve_bin(("FFMPEG_BIN", "FFMPEG_PATH"), "ffmpeg")
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，无法抽取视频音频流。")
    cmd = [
        ffmpeg, "-y", "-i", str(media_path),
        "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
        str(out_wav),
    ]
    rc, _out, err = _run_subprocess(cmd, timeout=300)
    if rc != 0 or not out_wav.is_file():
        raise RuntimeError("ffmpeg 抽音频失败: " + (err.strip().splitlines()[-1] if err.strip() else str(rc)))
    with wave.open(str(out_wav), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate() or 16000)


def _natural_key(text: str) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", str(text or ""))]


_SRT_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)


def _srt_hms_to_sec(h: str, m: str, s: str, ms: str) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")[:3]) / 1000.0


def _parse_srt_text(srt_raw: str) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    blocks = re.split(r"\r?\n\s*\r?\n", (srt_raw or "").strip())
    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        t_idx = 0 if "-->" in lines[0] else 1
        if t_idx >= len(lines):
            continue
        m = _SRT_TIME_RE.search(lines[t_idx])
        if not m:
            continue
        start = round(_srt_hms_to_sec(m.group(1), m.group(2), m.group(3), m.group(4)), 2)
        end = round(_srt_hms_to_sec(m.group(5), m.group(6), m.group(7), m.group(8)), 2)
        txt = " ".join(lines[t_idx + 1:]).strip()
        if txt:
            segments.append({"start": start, "end": end, "text": txt})
    return segments


def _get_cached_sherpa_recognizer(model_dir: pathlib.Path, language: str):
    import sherpa_onnx

    model_file = model_dir / "model.int8.onnx"
    if not model_file.is_file():
        model_file = model_dir / "model.onnx"
    tokens_file = model_dir / "tokens.txt"
    lang_arg = language if (language and language != "auto") else ""
    cache_key = (str(model_file), str(tokens_file), lang_arg)
    rec = _SHERPA_CACHE.get(cache_key)
    if rec is None:
        rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model_file),
            tokens=str(tokens_file),
            num_threads=max(2, min(8, (os.cpu_count() or 4))),
            use_itn=True,
            language=lang_arg,
        )
        _SHERPA_CACHE[cache_key] = rec
    return rec


def _transcribe_with_sherpa(wav_path: pathlib.Path, model_dir: pathlib.Path, language: str, on_pct) -> list[dict[str, Any]]:
    import numpy as np

    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0

    # Chunk cleanly into 25-second segments so long videos transcribe reliably without OOM
    chunk_sec = 25.0
    chunk_samples = int(sr * chunk_sec)
    total_samples = len(pcm)
    segments: list[dict[str, Any]] = []
    pos = 0
    with _SHERPA_LOCK:
        recognizer = _get_cached_sherpa_recognizer(model_dir, language)
    while pos < total_samples:
        end = min(total_samples, pos + chunk_samples)
        piece = pcm[pos:end]
        if len(piece) > sr * 0.2:
            with _SHERPA_LOCK:
                stream = recognizer.create_stream()
                stream.accept_waveform(sr, piece)
                recognizer.decode_stream(stream)
                txt = (stream.result.text or "").strip()
            if txt:
                segments.append({
                    "start": round(pos / float(sr), 2),
                    "end": round(end / float(sr), 2),
                    "text": txt,
                })
        pos = end
        on_pct(20.0 + 78.0 * (pos / max(1, total_samples)))
    return segments


def _transcribe_with_faster_whisper(wav_path: pathlib.Path, language: str, on_pct) -> list[dict[str, Any]]:
    from faster_whisper import WhisperModel

    model = WhisperModel("small", device="cpu", compute_type="int8")
    lang_arg = None if (not language or language == "auto") else language
    raw_segs, info = model.transcribe(str(wav_path), language=lang_arg, vad_filter=True)
    dur = float(getattr(info, "duration", 0) or 1.0)
    segments: list[dict[str, Any]] = []
    for s in raw_segs:
        txt = (s.text or "").strip()
        if txt:
            segments.append({"start": round(float(s.start), 2), "end": round(float(s.end), 2), "text": txt})
        on_pct(20.0 + 78.0 * min(1.0, float(s.end) / dur))
    return segments


def _transcribe_media_to_files(
    media_path: pathlib.Path,
    settings: dict[str, Any],
    on_stage=None,
    on_pct=None,
) -> dict[str, Any]:
    if not media_path.is_file():
        raise FileNotFoundError(f"媒体文件不存在: {media_path}")
    tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="mw_asr_", dir=str(get_temp_dir())))
    tmp_wav = tmp_dir / "audio_16k.wav"
    try:
        if on_stage:
            on_stage("正在调用 ffmpeg 抽取 16kHz 音频...")
        if on_pct:
            on_pct(10.0)
        duration = _extract_wav_16k(media_path, tmp_wav)
        if on_stage:
            on_stage("正在本地离线推理识别文案...")
        if on_pct:
            on_pct(20.0)

        rt = detect_asr_runtime()
        lang = settings.get("asr_language") or "auto"
        pct_cb = (lambda p: on_pct(round(p, 1))) if on_pct else (lambda _p: None)

        if rt["sherpa_onnx"] and rt["model_ready"]:
            segments = _transcribe_with_sherpa(tmp_wav, pathlib.Path(rt["model_dir"]), lang, pct_cb)
            engine_used = "sherpa-onnx (SenseVoice)"
        elif rt["faster_whisper"]:
            segments = _transcribe_with_faster_whisper(tmp_wav, lang, pct_cb)
            engine_used = "faster-whisper"
        else:
            raise RuntimeError(
                "尚未安装离线识别引擎或模型。\n"
                "推荐方式：执行 pip install sherpa-onnx，并在页面指定开源 SenseVoice 模型目录（包含 model.int8.onnx 与 tokens.txt）；"
                "或执行 pip install faster-whisper。"
            )

        plain_text = "\n".join(s["text"] for s in segments)
        srt_text = _segments_to_srt(segments)
        out_txt = media_path.with_suffix(".txt")
        out_srt = media_path.with_suffix(".srt")
        out_txt.write_text(plain_text, encoding="utf-8")
        out_srt.write_text(srt_text, encoding="utf-8")
        return {
            "duration": round(duration, 1),
            "engine": engine_used,
            "text": plain_text,
            "srt": srt_text,
            "segments": segments,
            "txt_path": str(out_txt),
            "srt_path": str(out_srt),
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _run_asr_job(jid: str, media_path_str: str, settings: dict[str, Any]) -> None:
    def update(**kw):
        with _STATE_LOCK:
            job = ASR_JOBS.get(jid)
            if job:
                job.update(kw)

    try:
        res = _transcribe_media_to_files(
            pathlib.Path(media_path_str),
            settings,
            on_stage=lambda s: update(stage=s),
            on_pct=lambda p: update(pct=p),
        )
        update(
            status="done",
            pct=100.0,
            stage=f"识别完成 ({res['engine']})",
            **res,
        )
    except Exception as exc:
        update(status="error", stage="识别失败", error=str(exc))


def _scan_media_files_in_folder(folder: pathlib.Path) -> list[pathlib.Path]:
    exts = {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".mp3", ".wav", ".m4a", ".flac"}
    found: list[pathlib.Path] = []
    if not folder.is_dir():
        return found
    for p in folder.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in exts:
            continue
        if "高光切片" in p.parts:
            continue
        found.append(p)
    found.sort(key=lambda p: (_natural_key(str(p.parent)), _natural_key(p.name)))
    return found


def _run_batch_asr_job(bid: str, folder: pathlib.Path, settings: dict[str, Any], skip_existing_srt: bool) -> None:
    def update(**kw):
        with _STATE_LOCK:
            job = ASR_BATCH_JOBS.get(bid)
            if job:
                job.update(kw)

    def is_cancelled() -> bool:
        with _STATE_LOCK:
            job = ASR_BATCH_JOBS.get(bid)
            return bool(job and job.get("cancel_requested"))

    try:
        files = _scan_media_files_in_folder(folder)
        if not files:
            raise RuntimeError(f"目录内未找到音视频文件: {folder}")
        update(total=len(files), stage=f"扫描到 {len(files)} 集媒体文件，准备批量转写...")
        merged_blocks: list[str] = []
        done_cnt = 0
        reused_cnt = 0
        failed_cnt = 0

        for idx, mf in enumerate(files, 1):
            if is_cancelled():
                update(status="cancelled", stage=f"已手动停止（已完成 {done_cnt}/{len(files)}）")
                return
            rel_name = str(mf.relative_to(folder)) if mf.is_relative_to(folder) else mf.name
            srt_file = mf.with_suffix(".srt")
            txt_file = mf.with_suffix(".txt")

            if skip_existing_srt and srt_file.is_file() and srt_file.stat().st_size > 8:
                srt_raw = srt_file.read_text(encoding="utf-8", errors="replace")
                segs = _parse_srt_text(srt_raw)
                plain = "\n".join(s["text"] for s in segs)
                if not txt_file.is_file() and plain:
                    txt_file.write_text(plain, encoding="utf-8")
                done_cnt += 1
                reused_cnt += 1
                merged_blocks.append(f"========== [{idx:02d}] {rel_name} ==========\n{plain or '(无有效语音)'}\n")
                update(
                    done=done_cnt,
                    reused=reused_cnt,
                    current=rel_name,
                    pct=round(idx * 100.0 / len(files), 1),
                    stage=f"[{idx}/{len(files)}] 复用已有字幕: {mf.name}",
                )
                continue

            update(
                current=rel_name,
                pct=round(((idx - 1) * 100.0) / len(files), 1),
                stage=f"[{idx}/{len(files)}] 正在离线转写: {mf.name} ...",
            )
            try:
                res = _transcribe_media_to_files(
                    mf,
                    settings,
                    on_pct=lambda sub_p, _i=idx: update(
                        pct=round(((_i - 1 + sub_p / 100.0) * 100.0) / len(files), 1)
                    ),
                )
                done_cnt += 1
                merged_blocks.append(f"========== [{idx:02d}] {rel_name} ==========\n{res['text'] or '(无有效语音)'}\n")
                update(done=done_cnt)
            except Exception as item_exc:
                failed_cnt += 1
                merged_blocks.append(f"========== [{idx:02d}] {rel_name} (失败: {item_exc}) ==========\n")
                update(failed=failed_cnt)

        summary_path = folder / "全集剧本汇总.txt"
        summary_txt = "\n".join(merged_blocks).strip()
        summary_path.write_text(summary_txt, encoding="utf-8")
        update(
            status="done",
            pct=100.0,
            current="",
            summary_path=str(summary_path),
            summary_preview=summary_txt[:20000],
            stage=f"✅ 全集批量完成：成功 {done_cnt}/{len(files)}（复用 {reused_cnt}，失败 {failed_cnt}），已生成 全集剧本汇总.txt",
        )
    except Exception as exc:
        update(status="error", stage="批量识别失败", error=str(exc))


def _open_native_picker(kind: str = "file") -> str:
    if os.name != "nt":
        return ""
    if kind == "dir":
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog;"
            "$d.Description = '选择目录';"
            "if ($d.ShowDialog() -eq 'OK') { [Console]::Out.Write($d.SelectedPath) }"
        )
    else:
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$d = New-Object System.Windows.Forms.OpenFileDialog;"
            "$d.Title = '选择视频或音频文件';"
            "$d.Filter = '音视频文件|*.mp4;*.mkv;*.mov;*.flv;*.avi;*.webm;*.mp3;*.wav;*.m4a;*.flac|所有文件|*.*';"
            "if ($d.ShowDialog() -eq 'OK') { [Console]::Out.Write($d.FileName) }"
        )
    p = subprocess.run(
        ["powershell.exe", "-NoProfile", "-STA", "-Command", ps],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    return (p.stdout or "").strip()


# ─────────────────────────── HTTP Routes ───────────────────────────
@app.get("/")
def index():
    return send_from_directory(str(UI_DIR), "index.html")


@app.get("/api/collector/health")
def api_health():
    yt_mode, yt_loc = detect_ytdlp()
    ffmpeg = resolve_bin(("FFMPEG_BIN", "FFMPEG_PATH"), "ffmpeg")
    asr = detect_asr_runtime()
    st = load_collector_settings()
    return jsonify(
        ok=True,
        service="maowang-collector",
        ytdlp_ok=(yt_mode != "missing"),
        ytdlp_mode=yt_mode,
        ytdlp_location=yt_loc,
        ffmpeg_ok=bool(ffmpeg),
        has_cookies_file=(get_cookies_file().is_file() and get_cookies_file().stat().st_size > 16),
        asr=asr,
        live_ok=True,
        active_recordings=LIVE_MGR.active_count(),
        plugin_count=len(PLUGINS),
        settings=st,
    )


@app.get("/api/collector/settings")
def api_get_settings():
    return jsonify(ok=True, settings=load_collector_settings())


@app.post("/api/collector/settings")
def api_save_settings():
    body = request.get_json(silent=True) or {}
    saved = save_collector_settings(body)
    return jsonify(ok=True, settings=saved, asr=detect_asr_runtime())


@app.post("/api/collector/cookies")
def api_save_cookies():
    body = request.get_json(silent=True) or {}
    text = (body.get("cookies_text") or "").strip()
    ck = get_cookies_file()
    if not text:
        if ck.is_file():
            ck.unlink()
        return jsonify(ok=True, has_cookies_file=False)
    ck.write_text(text + "\n", encoding="utf-8")
    return jsonify(ok=True, has_cookies_file=True)


@app.post("/api/collector/parse")
def api_parse():
    body = request.get_json(silent=True) or {}
    raw_text = body.get("text") or ""
    urls = extract_urls_from_text(raw_text)
    if not urls:
        return jsonify(ok=False, error="未在输入内容中识别到 http/https 链接，请粘贴分享口令或作品链接。"), 400
    yt_mode, _ = detect_ytdlp()
    if yt_mode == "missing":
        return jsonify(ok=False, error="未检测到 yt-dlp，请先执行 pip install yt-dlp 或安装 yt-dlp.exe 到 PATH。"), 400

    settings = load_collector_settings()
    all_items: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(urls))) as pool:
        for res in pool.map(lambda u: parse_single_url(u, settings), urls[:30]):
            all_items.extend(res)
    return jsonify(ok=True, urls=urls, items=all_items)


@app.post("/api/collector/download")
def api_download():
    body = request.get_json(silent=True) or {}
    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        return jsonify(ok=False, error="请至少勾选一条作品再开始下载。"), 400
    settings = load_collector_settings()
    if isinstance(body.get("settings"), dict):
        settings = save_collector_settings(body["settings"])

    jid = uuid.uuid4().hex[:10]
    job_items = []
    for it in items:
        job_items.append({
            "id": it.get("id") or uuid.uuid4().hex[:8],
            "url": it.get("url") or "",
            "platform": it.get("platform") or detect_platform(it.get("url") or ""),
            "title": it.get("title") or "未命名作品",
            "author": it.get("author") or "未知作者",
            "status": "pending",
            "file_path": "",
            "error": "",
        })
    with _STATE_LOCK:
        DOWNLOAD_JOBS[jid] = {
            "id": jid,
            "status": "running",
            "total": len(job_items),
            "done": 0,
            "failed": 0,
            "items": job_items,
            "logs": [f"[{time.strftime('%H:%M:%S')}] 任务创建成功，共 {len(job_items)} 条，保存目录: {settings['save_dir']}"],
            "started_at": time.time(),
        }

    t = threading.Thread(target=_run_download_job, args=(jid, job_items, settings), daemon=True)
    t.start()
    return jsonify(ok=True, job_id=jid)


@app.get("/api/collector/job/<jid>")
def api_get_download_job(jid: str):
    with _STATE_LOCK:
        job = DOWNLOAD_JOBS.get(jid)
        if not job:
            return jsonify(ok=False, error="任务不存在"), 404
        return jsonify(ok=True, job=job)


@app.get("/api/collector/recent-files")
def api_recent_files():
    save_dir = pathlib.Path(load_collector_settings().get("save_dir") or get_downloads_dir())
    exts = {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".mp3", ".wav", ".m4a"}
    files = []
    if save_dir.is_dir():
        for p in save_dir.rglob("*"):
            if p.is_file() and p.suffix.lower() in exts:
                try:
                    st = p.stat()
                    files.append({
                        "name": p.name,
                        "path": str(p),
                        "size_mb": round(st.st_size / 1048576.0, 2),
                        "mtime": st.st_mtime,
                    })
                except OSError:
                    continue
    files.sort(key=lambda x: x["mtime"], reverse=True)
    return jsonify(ok=True, files=files[:50])


@app.post("/api/collector/pick")
def api_pick():
    body = request.get_json(silent=True) or {}
    kind = "dir" if body.get("kind") == "dir" else "file"
    if not _PICK_LOCK.acquire(blocking=False):
        return jsonify(ok=False, error="选择窗口已打开"), 409
    try:
        selected = _open_native_picker(kind)
        return jsonify(ok=True, path=selected, cancelled=(not selected))
    finally:
        _PICK_LOCK.release()


@app.post("/api/collector/asr/start")
def api_asr_start():
    body = request.get_json(silent=True) or {}
    media_path = (body.get("path") or "").strip()
    if not media_path:
        return jsonify(ok=False, error="请先选择本地视频或音频文件。"), 400
    settings = load_collector_settings()
    if body.get("asr_model_dir"):
        settings = save_collector_settings({"asr_model_dir": body["asr_model_dir"]})
    if body.get("asr_language"):
        settings = save_collector_settings({"asr_language": body["asr_language"]})

    jid = uuid.uuid4().hex[:10]
    with _STATE_LOCK:
        ASR_JOBS[jid] = {
            "id": jid,
            "path": media_path,
            "name": pathlib.Path(media_path).name,
            "status": "running",
            "stage": "初始化离线识别引擎...",
            "pct": 2.0,
            "duration": 0,
            "engine": "",
            "text": "",
            "srt": "",
            "segments": [],
            "txt_path": "",
            "srt_path": "",
            "error": "",
        }
    t = threading.Thread(target=_run_asr_job, args=(jid, media_path, settings), daemon=True)
    t.start()
    return jsonify(ok=True, job_id=jid)


@app.get("/api/collector/asr/job/<jid>")
def api_asr_job(jid: str):
    with _STATE_LOCK:
        job = ASR_JOBS.get(jid)
        if not job:
            return jsonify(ok=False, error="任务不存在"), 404
        return jsonify(ok=True, job=job)


@app.post("/api/collector/open-path")
def api_open_path():
    body = request.get_json(silent=True) or {}
    raw = str(body.get("path") or "").strip()
    if not raw:
        raw = str(load_collector_settings().get("save_dir") or get_downloads_dir())
    target = pathlib.Path(raw)
    if not target.exists():
        if target.parent.is_dir():
            target = target.parent
        else:
            return jsonify(ok=False, error=f"路径不存在: {raw}"), 404
    try:
        if os.name == "nt":
            if target.is_file() and body.get("select", True):
                subprocess.Popen(["explorer.exe", f"/select,{str(target.resolve())}"])
            else:
                os.startfile(str(target.resolve()))  # type: ignore[attr-defined]
        return jsonify(ok=True, path=str(target))
    except Exception as exc:
        return jsonify(ok=False, error=str(exc)), 500


@app.post("/api/collector/asr/batch-start")
def api_asr_batch_start():
    body = request.get_json(silent=True) or {}
    raw_folder = str(body.get("folder") or "").strip()
    if not raw_folder:
        raw_folder = str(load_collector_settings().get("save_dir") or get_downloads_dir())
    folder = pathlib.Path(raw_folder)
    if not folder.is_dir():
        return jsonify(ok=False, error=f"目录不存在: {folder}"), 400

    settings = load_collector_settings()
    if body.get("asr_model_dir"):
        settings = save_collector_settings({"asr_model_dir": body["asr_model_dir"]})
    if body.get("asr_language"):
        settings = save_collector_settings({"asr_language": body["asr_language"]})
    skip_existing = bool(body.get("skip_existing_srt", True))

    bid = uuid.uuid4().hex[:10]
    with _STATE_LOCK:
        ASR_BATCH_JOBS[bid] = {
            "id": bid,
            "folder": str(folder),
            "status": "running",
            "stage": "正在扫描剧集目录...",
            "pct": 1.0,
            "total": 0,
            "done": 0,
            "reused": 0,
            "failed": 0,
            "current": "",
            "summary_path": "",
            "summary_preview": "",
            "cancel_requested": False,
            "error": "",
        }
    threading.Thread(
        target=_run_batch_asr_job,
        args=(bid, folder, settings, skip_existing),
        daemon=True,
    ).start()
    return jsonify(ok=True, batch_id=bid, folder=str(folder))


@app.get("/api/collector/asr/batch-job/<bid>")
def api_asr_batch_job(bid: str):
    with _STATE_LOCK:
        job = ASR_BATCH_JOBS.get(bid)
        if not job:
            return jsonify(ok=False, error="批量任务不存在"), 404
        return jsonify(ok=True, job=dict(job))


@app.post("/api/collector/asr/batch-job/<bid>/cancel")
def api_asr_batch_cancel(bid: str):
    with _STATE_LOCK:
        job = ASR_BATCH_JOBS.get(bid)
        if not job:
            return jsonify(ok=False, error="批量任务不存在"), 404
        job["cancel_requested"] = True
    return jsonify(ok=True)


def _find_companion_media(srt_path: pathlib.Path) -> str:
    for ext in (".mp4", ".mkv", ".mov", ".ts", ".flv", ".webm", ".mp3", ".m4a", ".wav"):
        cand = srt_path.with_suffix(ext)
        if cand.is_file():
            return str(cand)
    return ""


@app.post("/api/collector/asr/search")
def api_asr_search():
    body = request.get_json(silent=True) or {}
    raw_folder = str(body.get("folder") or "").strip()
    root = pathlib.Path(raw_folder) if raw_folder else pathlib.Path(
        load_collector_settings().get("save_dir") or get_downloads_dir()
    )
    if not root.is_dir():
        return jsonify(ok=False, error=f"检索目录不存在: {root}"), 400
    query = str(body.get("query") or "").strip()
    if not query:
        return jsonify(ok=False, error="请输入要搜索的台词关键词"), 400
    tokens = [t.lower() for t in query.split() if t.strip()]
    limit = max(10, min(300, int(body.get("limit") or 150)))

    srt_files = sorted(
        [p for p in root.rglob("*.srt") if p.is_file() and "高光切片" not in p.parts],
        key=lambda p: (_natural_key(str(p.parent)), _natural_key(p.name)),
    )
    hits: list[dict[str, Any]] = []
    for sp in srt_files:
        try:
            segs = _parse_srt_text(sp.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        media_p = _find_companion_media(sp)
        rel_name = str(sp.relative_to(root)) if sp.is_relative_to(root) else sp.name
        for seg in segs:
            low = seg["text"].lower()
            if all(tok in low for tok in tokens):
                s_sec = float(seg["start"])
                e_sec = float(seg["end"])
                hits.append({
                    "srt_path": str(sp),
                    "media_path": media_p,
                    "episode": sp.stem,
                    "rel_srt": rel_name,
                    "start": s_sec,
                    "end": e_sec,
                    "time_label": f"{int(s_sec // 60):02d}:{int(s_sec % 60):02d} - {int(e_sec // 60):02d}:{int(e_sec % 60):02d}",
                    "text": seg["text"],
                })
                if len(hits) >= limit:
                    break
        if len(hits) >= limit:
            break
    return jsonify(ok=True, folder=str(root), srt_count=len(srt_files), count=len(hits), hits=hits)


@app.post("/api/collector/asr/clip")
def api_asr_clip():
    body = request.get_json(silent=True) or {}
    media_raw = str(body.get("path") or "").strip()
    if not media_raw:
        return jsonify(ok=False, error="未找到对应的原视频文件，无法切片"), 400
    media_path = pathlib.Path(media_raw)
    if not media_path.is_file():
        return jsonify(ok=False, error=f"视频文件不存在: {media_path}"), 404
    ffmpeg = _resolve_ffmpeg()
    if not ffmpeg:
        return jsonify(ok=False, error="未找到 ffmpeg，无法导出切片"), 500

    pad_before = max(0.0, min(15.0, float(body.get("pad_before", 1.5))))
    pad_after = max(0.0, min(30.0, float(body.get("pad_after", 2.0))))
    t0 = max(0.0, float(body.get("start") or 0.0) - pad_before)
    t1 = max(t0 + 1.0, float(body.get("end") or (t0 + 5.0)) + pad_after)
    dur = round(t1 - t0, 2)

    save_dir = pathlib.Path(load_collector_settings().get("save_dir") or get_downloads_dir())
    clip_dir = save_dir / "高光切片"
    clip_dir.mkdir(parents=True, exist_ok=True)
    tag = f"{int(t0 // 60):02d}m{int(t0 % 60):02d}s_{int(t1 // 60):02d}m{int(t1 % 60):02d}s"
    kw = _safe_stem(str(body.get("keyword") or "")[:16], "")
    out_name = f"{_safe_stem(media_path.stem)}_{tag}" + (f"_{kw}" if kw else "") + ".mp4"
    out_clip = clip_dir / out_name

    # Frame-accurate fast encode first; fallback to stream copy if libx264 unavailable
    cmds = [
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{t0:.2f}", "-i", str(media_path), "-t", f"{dur:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out_clip),
        ],
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{t0:.2f}", "-i", str(media_path), "-t", f"{dur:.2f}",
            "-c", "copy", "-movflags", "+faststart", str(out_clip),
        ],
    ]
    last_err = ""
    for cmd in cmds:
        rc, _o, err = _run_subprocess(cmd, timeout=180)
        if rc == 0 and out_clip.is_file() and out_clip.stat().st_size > 4096:
            return jsonify(
                ok=True,
                clip_path=str(out_clip),
                clip_name=out_clip.name,
                duration=dur,
                size_mb=round(out_clip.stat().st_size / 1048576.0, 2),
            )
        last_err = (err.strip().splitlines()[-1] if err.strip() else f"exit={rc}")
    return jsonify(ok=False, error=f"切片导出失败: {last_err}"), 500


# ─────────────────────────── 直播监控与无损录制 (一二梯队 + 直链) ───────────────────────────
LIVE_MGR = LiveRecorderManager(
    get_config_dir=get_config_dir,
    get_downloads_dir=lambda: pathlib.Path(load_collector_settings().get("save_dir") or get_downloads_dir()),
    get_cookies_file=get_cookies_file,
    load_collector_settings=load_collector_settings,
    build_ytdlp_base_cmd=_build_ytdlp_base_cmd,
    resolve_bin=resolve_bin,
)
atexit.register(LIVE_MGR.stop_all)


@app.get("/api/live/state")
def api_live_state():
    return jsonify(ok=True, state=LIVE_MGR.get_snapshot())


@app.post("/api/live/config")
def api_live_config():
    body = request.get_json(silent=True) or {}
    return jsonify(ok=True, state=LIVE_MGR.update_config(body))


@app.post("/api/live/rooms")
def api_live_add_room():
    body = request.get_json(silent=True) or {}
    try:
        room = LIVE_MGR.add_room(body.get("url") or "", body.get("remark") or "")
        return jsonify(ok=True, room=room, state=LIVE_MGR.get_snapshot())
    except Exception as exc:
        return jsonify(ok=False, error=str(exc)), 400


@app.post("/api/live/rooms/<rid>/toggle")
def api_live_toggle_room(rid: str):
    body = request.get_json(silent=True) or {}
    ok = LIVE_MGR.toggle_room(rid, bool(body.get("enabled", True)))
    return jsonify(ok=ok, state=LIVE_MGR.get_snapshot())


@app.delete("/api/live/rooms/<rid>")
def api_live_delete_room(rid: str):
    ok = LIVE_MGR.delete_room(rid)
    return jsonify(ok=ok, state=LIVE_MGR.get_snapshot())


@app.post("/api/live/rooms/<rid>/probe")
def api_live_probe_room(rid: str):
    body = request.get_json(silent=True) or {}
    auto_rec = bool(body.get("record", False))
    try:
        res = LIVE_MGR.probe_and_optionally_record(rid, auto_record=auto_rec)
        return jsonify(ok=True, result=res, state=LIVE_MGR.get_snapshot())
    except Exception as exc:
        return jsonify(ok=False, error=str(exc), state=LIVE_MGR.get_snapshot()), 400


@app.post("/api/live/rooms/<rid>/stop")
def api_live_stop_room(rid: str):
    LIVE_MGR.stop_recording(rid)
    return jsonify(ok=True, state=LIVE_MGR.get_snapshot())


# ===========================================================================
# 外部插件 API（通用契约，公开仓不含任何具体平台实现）
# ===========================================================================
def _plugin_or_400(pid: str) -> dict[str, Any]:
    p = PLUGINS.get(pid)
    if not p:
        abort(404, description=f"插件未加载: {pid or '(空)'}")
    return p


def _plugin_handler(p: dict[str, Any], name: str):
    fn = (p.get("handlers") or {}).get(name)
    if not callable(fn):
        abort(400, description=f"插件 {p['id']} 不支持能力: {name}")
    return fn


def _resolve_ffmpeg() -> str | None:
    for env_key in ("FFMPEG_BIN", "FFMPEG_PATH"):
        raw = (os.environ.get(env_key) or "").strip().strip('"')
        if raw and pathlib.Path(raw).is_file():
            return raw
    found = shutil.which("ffmpeg")
    if found:
        return found
    for cand in (
        HERE / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"),
        HERE.parent / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"),
        HERE.parent / "media-engine" / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"),
    ):
        if cand.is_file():
            return str(cand)
    return None


def _job_set(jid: str, **fields: Any) -> None:
    with _PLUGIN_JOB_LOCK:
        job = PLUGIN_JOBS.get(jid)
        if job is not None:
            job.update(fields)


def _job_log(jid: str, line: str) -> None:
    with _PLUGIN_JOB_LOCK:
        job = PLUGIN_JOBS.get(jid)
        if job is None:
            return
        logs = job.setdefault("logs", [])
        logs.append(line)
        if len(logs) > 200:
            del logs[:-200]


def _safe_stem(text: str, fallback: str = "video") -> str:
    name = SAFE_NAME_RE.sub("_", str(text or "")).strip().strip(".")
    return name[:80] or fallback


_EP_PREFIX_RE = re.compile(r"^第\s*0*\d+\s*[集话期章节][\s_\-·:：]*")


def _build_plugin_out_path(
    provider_name: str,
    provider_id: str,
    drama_title: str,
    ep_title: str,
    index: Any,
) -> pathlib.Path:
    base_save = pathlib.Path(load_collector_settings().get("save_dir") or get_downloads_dir())
    out_dir = base_save / _safe_stem(provider_name, provider_id)
    drama_clean = str(drama_title or "").strip()
    if drama_clean:
        out_dir = out_dir / _safe_stem(drama_clean, "series")
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_ep = str(ep_title or "").strip()
    stripped_ep = _EP_PREFIX_RE.sub("", raw_ep).strip()
    idx_num: int | None = None
    if index is not None and str(index).strip() != "":
        try:
            idx_num = int(index)
        except (TypeError, ValueError):
            idx_num = None

    if idx_num is not None and idx_num > 0:
        ep_tag = f"第{idx_num:02d}集"
        if drama_clean:
            if stripped_ep and stripped_ep != drama_clean:
                stem = f"{ep_tag}_{_safe_stem(stripped_ep)}"
            else:
                stem = ep_tag
        else:
            if stripped_ep:
                stem = f"{_safe_stem(stripped_ep)}_{ep_tag}"
            else:
                stem = ep_tag
    else:
        stem = _safe_stem(raw_ep or drama_clean or "video")
    return out_dir / f"{stem}.mp4"


def _is_plugin_job_cancelled(jid: str) -> bool:
    with _PLUGIN_JOB_LOCK:
        job = PLUGIN_JOBS.get(jid)
        return bool(job and job.get("cancel_requested"))


def _terminate_proc(proc: subprocess.Popen | None) -> None:
    if not proc or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            proc.terminate()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _cancel_all_plugin_procs() -> None:
    with _PLUGIN_JOB_LOCK:
        procs = list(_PLUGIN_PROCS.values())
        _PLUGIN_QUEUE.clear()
    for pr in procs:
        _terminate_proc(pr)


atexit.register(_cancel_all_plugin_procs)


def _ffmpeg_attempt(jid: str, cmd: list[str], out_path: pathlib.Path) -> tuple[int, list[str]]:
    """跑一次 ffmpeg，实时回写 out_time / size；支持随时取消；返回 (exit code, stderr 尾部)。"""
    if _is_plugin_job_cancelled(jid):
        return -2, ["已取消"]
    creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    child_env = dict(os.environ)
    if any(("127.0.0.1" in arg or "localhost" in arg) for arg in cmd):
        for pk in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            child_env.pop(pk, None)
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", creationflags=creation, env=child_env,
        )
    except Exception as exc:
        _job_log(jid, f"ffmpeg 启动失败: {exc}")
        return -1, [f"启动失败: {exc}"]

    with _PLUGIN_JOB_LOCK:
        job = PLUGIN_JOBS.get(jid)
        if job and job.get("cancel_requested"):
            _terminate_proc(proc)
            return -2, ["已取消"]
        _PLUGIN_PROCS[jid] = proc
        if job is not None:
            job["pid"] = proc.pid

    tail: list[str] = []

    def _drain() -> None:
        for line in proc.stderr or []:
            line = line.strip()
            if line:
                tail.append(line)
                del tail[:-40]
                _job_log(jid, line[:300])

    th = threading.Thread(target=_drain, daemon=True)
    th.start()

    try:
        for raw in proc.stdout or []:
            if _is_plugin_job_cancelled(jid):
                _terminate_proc(proc)
                break
            line = raw.strip()
            if line.startswith(("out_time_us=", "out_time_ms=")):
                try:
                    sec = int(line.split("=", 1)[1]) / 1_000_000
                except ValueError:
                    continue
                size = out_path.stat().st_size if out_path.exists() else 0
                _job_set(jid, out_time=round(sec, 2), size=size)
            elif line.startswith("total_size="):
                try:
                    _job_set(jid, size=int(line.split("=", 1)[1]))
                except ValueError:
                    pass
        code = proc.wait()
    finally:
        with _PLUGIN_JOB_LOCK:
            _PLUGIN_PROCS.pop(jid, None)
        th.join(timeout=2)

    if _is_plugin_job_cancelled(jid):
        return -2, ["已取消"]
    return code, tail


def _execute_queued_plugin_job(jid: str) -> None:
    global _PLUGIN_ACTIVE
    try:
        with _PLUGIN_JOB_LOCK:
            job = PLUGIN_JOBS.get(jid)
            if not job or job.get("cancel_requested") or job.get("status") == "cancelled":
                if job:
                    job["status"] = "cancelled"
                    job["finished_at"] = time.time()
                return
            job["status"] = "running"
            job["started_run_at"] = time.time()
            pid = job["provider"]
            vid = str(job.get("vid") or "").strip()
            direct_url = str(job.get("direct_url") or "").strip()
            direct_headers = dict(job.get("headers") or {})
            out_path = pathlib.Path(job["out_path"])

        ffmpeg = _resolve_ffmpeg()
        if not ffmpeg:
            _job_set(jid, status="error", error="未找到 ffmpeg，无法下载", finished_at=time.time())
            return

        url = direct_url
        headers = direct_headers
        if not url.startswith(("http://", "https://")):
            p = PLUGINS.get(pid)
            if not p:
                _job_set(jid, status="error", error=f"插件未加载: {pid}", finished_at=time.time())
                return
            fn = (p.get("handlers") or {}).get("stream")
            if not callable(fn):
                _job_set(jid, status="error", error=f"插件 {pid} 未提供 stream 接口且分集无直链", finished_at=time.time())
                return
            try:
                _job_log(jid, f"正在实时获取播放地址 (vid={vid})...")
                info = fn(vid) or {}
            except Exception as exc:
                _job_set(jid, status="error", error=f"获取播放流失败: {exc}", finished_at=time.time())
                _job_log(jid, f"stream 异常: {exc}")
                return
            url = str(info.get("url") or "").strip()
            headers = dict(info.get("headers") or headers)

        if not url.startswith(("http://", "https://")):
            _job_set(jid, status="error", error="未返回可下载的 http(s) 直链", finished_at=time.time())
            return

        ua = headers.get("User-Agent") or headers.get("user-agent") or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
        base = [
            ffmpeg, "-y", "-hide_banner", "-nostats",
            "-loglevel", "error", "-progress", "pipe:1",
            "-user_agent", ua,
        ]
        extra = {k: v for k, v in headers.items() if k.lower() not in ("user-agent", "host", "accept-encoding")}
        if extra:
            base += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in extra.items())]
        base += ["-i", url]

        part_path = out_path.with_suffix(".part.mp4")
        attempts = [
            ("无损直通 (-c copy)", base + ["-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(part_path)]),
            ("音频转码兜底 (-c:v copy -c:a aac)", base + ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                                                        "-movflags", "+faststart", "-f", "mp4", str(part_path)]),
        ]
        _job_log(jid, f"ffmpeg 启动: {url[:120]}")
        last_tail: list[str] = []
        for i, (label, cmd) in enumerate(attempts, 1):
            if _is_plugin_job_cancelled(jid):
                part_path.unlink(missing_ok=True)
                _job_set(jid, status="cancelled", error="已手动取消", finished_at=time.time())
                return
            _job_log(jid, f"第 {i} 轮：{label}")
            code, tail = _ffmpeg_attempt(jid, cmd, part_path)
            if code == -2 or _is_plugin_job_cancelled(jid):
                part_path.unlink(missing_ok=True)
                _job_set(jid, status="cancelled", error="已手动取消", finished_at=time.time())
                _job_log(jid, "任务已取消并清理临时分片")
                return
            size = part_path.stat().st_size if part_path.exists() else 0
            if code == 0 and size > 4096:
                part_path.replace(out_path)
                _job_set(jid, status="done", size=size, error="", finished_at=time.time(), out_path=str(out_path))
                _job_log(jid, f"完成: {out_path.name} ({size / 1048576:.2f} MB)")
                return
            last_tail = tail or [f"exit={code}"]
            if i == 1:
                _job_log(jid, "第一轮失败，尝试兜底转码…")

        part_path.unlink(missing_ok=True)
        tail_txt = " | ".join(last_tail[-4:])[:600]
        _job_set(jid, status="error", error=tail_txt, finished_at=time.time())
        _job_log(jid, f"失败: {tail_txt}")
    finally:
        with _PLUGIN_COND:
            _PLUGIN_ACTIVE = max(0, _PLUGIN_ACTIVE - 1)
            _PLUGIN_COND.notify_all()


def _plugin_dispatcher_loop() -> None:
    global _PLUGIN_ACTIVE
    while True:
        with _PLUGIN_COND:
            while not _PLUGIN_QUEUE or _PLUGIN_ACTIVE >= _PLUGIN_MAX_WORKERS:
                _PLUGIN_COND.wait()
            jid = _PLUGIN_QUEUE.pop(0)
            job = PLUGIN_JOBS.get(jid)
            if not job or job.get("cancel_requested") or job.get("status") == "cancelled":
                if job:
                    job["status"] = "cancelled"
                    job["finished_at"] = time.time()
                continue
            _PLUGIN_ACTIVE += 1
        threading.Thread(target=_execute_queued_plugin_job, args=(jid,), daemon=True).start()


threading.Thread(target=_plugin_dispatcher_loop, daemon=True).start()


def _enqueue_plugin_item(p: dict[str, Any], item: dict[str, Any], drama_title: str = "") -> dict[str, Any]:
    handlers = p.get("handlers") or {}
    vid = str(item.get("vid") or item.get("id") or "").strip()
    direct_url = str(item.get("url") or "").strip()
    has_direct = direct_url.startswith(("http://", "https://"))
    if not has_direct and not vid:
        abort(400, description="缺少 vid 或可下载的 http(s) url")
    if not has_direct and not callable(handlers.get("stream")):
        abort(400, description=f"插件 {p['id']} 不支持 stream 能力，且未提供分集直链 url")

    ep_title = str(item.get("title") or "").strip() or vid or "episode"
    index = item.get("index")
    out_path = _build_plugin_out_path(p["name"], p["id"], drama_title, ep_title, index)

    jid = uuid.uuid4().hex[:12]
    job_doc = {
        "id": jid,
        "provider": p["id"],
        "vid": vid,
        "drama_title": drama_title,
        "title": ep_title,
        "index": index,
        "direct_url": direct_url if has_direct else "",
        "headers": dict(item.get("headers") or {}),
        "status": "queued",
        "out_path": str(out_path),
        "out_dir": str(out_path.parent),
        "size": 0,
        "out_time": 0,
        "error": "",
        "cancel_requested": False,
        "started_at": time.time(),
        "logs": [],
    }
    with _PLUGIN_COND:
        PLUGIN_JOBS[jid] = job_doc
        _PLUGIN_QUEUE.append(jid)
        _PLUGIN_COND.notify_all()
    return job_doc


@app.get("/api/plugin/list")
def api_plugin_list():
    return jsonify(ok=True, **plugin_loader.describe(PLUGINS, base=PROJECT_ROOT))


@app.post("/api/plugin/reload")
def api_plugin_reload():
    plugin_loader.reload_plugins(base=PROJECT_ROOT, registry=PLUGINS)
    return jsonify(ok=True, reloaded=True, **plugin_loader.describe(PLUGINS, base=PROJECT_ROOT))


@app.post("/api/plugin/resolve")
def api_plugin_resolve():
    data = request.get_json(silent=True) or {}
    p = _plugin_or_400(data.get("provider"))
    fn = _plugin_handler(p, "resolve")
    text = str(data.get("input") or "").strip()
    if not text:
        abort(400, description="缺少 input")
    try:
        result = fn(text)
    except Exception as exc:
        abort(500, description=f"resolve 失败: {type(exc).__name__}: {exc}")
    return jsonify(ok=True, provider=p["id"], data=result)


@app.post("/api/plugin/episodes")
def api_plugin_episodes():
    data = request.get_json(silent=True) or {}
    p = _plugin_or_400(data.get("provider"))
    fn = _plugin_handler(p, "episodes")
    drama_id = str(data.get("drama_id") or "").strip()
    if not drama_id:
        abort(400, description="缺少 drama_id")
    try:
        result = fn(drama_id)
    except Exception as exc:
        abort(500, description=f"episodes 失败: {type(exc).__name__}: {exc}")
    return jsonify(ok=True, provider=p["id"], data=result)


@app.post("/api/plugin/stream")
def api_plugin_stream():
    data = request.get_json(silent=True) or {}
    p = _plugin_or_400(data.get("provider"))
    fn = _plugin_handler(p, "stream")
    vid = str(data.get("vid") or "").strip()
    if not vid:
        abort(400, description="缺少 vid")
    try:
        result = fn(vid)
    except Exception as exc:
        abort(500, description=f"stream 失败: {type(exc).__name__}: {exc}")
    if isinstance(result, dict) and result.get("url"):
        result.pop("key", None)  # 不把密钥回传到前端
    return jsonify(ok=True, provider=p["id"], data=result)


@app.post("/api/plugin/download")
def api_plugin_download():
    """单集统一下载入口：进入受控并发队列（插件自带 download 则直接委托）。"""
    global _PLUGIN_MAX_WORKERS
    data = request.get_json(silent=True) or {}
    p = _plugin_or_400(data.get("provider"))
    handlers = p.get("handlers") or {}

    if data.get("parallel"):
        with _PLUGIN_COND:
            _PLUGIN_MAX_WORKERS = max(1, min(5, int(data["parallel"])))
            _PLUGIN_COND.notify_all()

    if callable(handlers.get("download")):
        try:
            return jsonify(ok=True, provider=p["id"], **(handlers["download"](data) or {}))
        except Exception as exc:
            abort(500, description=f"download 失败: {type(exc).__name__}: {exc}")

    drama_title = str(data.get("drama_title") or "").strip()
    job_doc = _enqueue_plugin_item(p, data, drama_title=drama_title)
    return jsonify(ok=True, job_id=job_doc["id"], out_path=job_doc["out_path"], out_dir=job_doc["out_dir"], status=job_doc["status"])


@app.post("/api/plugin/download-batch")
def api_plugin_download_batch():
    """多集批量入队：支持并发上限控制（1~5 路），避免一次拉起数十个 ffmpeg 进程。"""
    global _PLUGIN_MAX_WORKERS
    data = request.get_json(silent=True) or {}
    p = _plugin_or_400(data.get("provider"))
    items = data.get("items") or []
    if not isinstance(items, list) or not items:
        abort(400, description="请至少选择一集再开始下载")

    if data.get("parallel"):
        with _PLUGIN_COND:
            _PLUGIN_MAX_WORKERS = max(1, min(5, int(data["parallel"])))
            _PLUGIN_COND.notify_all()

    drama_title = str(data.get("drama_title") or "").strip()
    handlers = p.get("handlers") or {}
    created: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if callable(handlers.get("download")):
            merged = dict(it)
            merged["provider"] = p["id"]
            merged["drama_title"] = drama_title
            created.append(handlers["download"](merged) or {})
        else:
            jd = _enqueue_plugin_item(p, it, drama_title=drama_title)
            created.append({"job_id": jd["id"], "out_path": jd["out_path"], "index": jd["index"]})

    out_dir = created[0].get("out_path", "") if created else ""
    if out_dir:
        out_dir = str(pathlib.Path(out_dir).parent)
    return jsonify(ok=True, count=len(created), max_workers=_PLUGIN_MAX_WORKERS, out_dir=out_dir, jobs=created)


@app.post("/api/plugin/job/<jid>/cancel")
def api_plugin_cancel_job(jid: str):
    with _PLUGIN_COND:
        job = PLUGIN_JOBS.get(jid)
        if not job:
            abort(404, description="任务不存在")
        job["cancel_requested"] = True
        if jid in _PLUGIN_QUEUE:
            _PLUGIN_QUEUE.remove(jid)
            job["status"] = "cancelled"
            job["error"] = "已取消排队"
            job["finished_at"] = time.time()
        proc = _PLUGIN_PROCS.get(jid)
        _PLUGIN_COND.notify_all()
    if proc:
        _terminate_proc(proc)
    return jsonify(ok=True, job_id=jid)


@app.post("/api/plugin/jobs/cancel-all")
def api_plugin_cancel_all():
    with _PLUGIN_COND:
        for qid in list(_PLUGIN_QUEUE):
            if qid in PLUGIN_JOBS:
                PLUGIN_JOBS[qid]["cancel_requested"] = True
                PLUGIN_JOBS[qid]["status"] = "cancelled"
                PLUGIN_JOBS[qid]["error"] = "已批量取消"
                PLUGIN_JOBS[qid]["finished_at"] = time.time()
        _PLUGIN_QUEUE.clear()
        for j in PLUGIN_JOBS.values():
            if j.get("status") == "running":
                j["cancel_requested"] = True
        procs = list(_PLUGIN_PROCS.values())
        _PLUGIN_COND.notify_all()
    for pr in procs:
        _terminate_proc(pr)
    return jsonify(ok=True)


@app.post("/api/plugin/jobs/clear")
def api_plugin_clear_jobs():
    with _PLUGIN_COND:
        for jid in list(PLUGIN_JOBS.keys()):
            st = PLUGIN_JOBS[jid].get("status")
            if st in ("done", "error", "cancelled"):
                PLUGIN_JOBS.pop(jid, None)
    return jsonify(ok=True)


@app.post("/api/plugin/job/<jid>/retry")
def api_plugin_retry_job(jid: str):
    with _PLUGIN_JOB_LOCK:
        old = PLUGIN_JOBS.get(jid)
        if not old:
            abort(404, description="任务不存在")
        pid = old["provider"]
        item = {
            "vid": old.get("vid"),
            "title": old.get("title"),
            "index": old.get("index"),
            "url": old.get("direct_url"),
            "headers": old.get("headers") or {},
        }
        drama_title = str(old.get("drama_title") or "")
    p = _plugin_or_400(pid)
    jd = _enqueue_plugin_item(p, item, drama_title=drama_title)
    return jsonify(ok=True, job_id=jd["id"], out_path=jd["out_path"], status=jd["status"])


@app.get("/api/plugin/job/<jid>")
def api_plugin_job(jid: str):
    with _PLUGIN_JOB_LOCK:
        job = PLUGIN_JOBS.get(jid)
        if not job:
            abort(404, description="任务不存在")
        snapshot = {k: v for k, v in job.items() if k != "headers"}
        snapshot["logs"] = list(job.get("logs") or [])[-30:]
    return jsonify(ok=True, job=snapshot)


@app.get("/api/plugin/jobs")
def api_plugin_jobs():
    with _PLUGIN_JOB_LOCK:
        jobs = sorted(PLUGIN_JOBS.values(), key=lambda j: j.get("started_at", 0), reverse=True)[:80]
        out = [{k: v for k, v in j.items() if k not in ("logs", "headers")} for j in jobs]
        active = _PLUGIN_ACTIVE
        queued = len(_PLUGIN_QUEUE)
        workers = _PLUGIN_MAX_WORKERS
    return jsonify(ok=True, active_count=active, queued_count=queued, max_workers=workers, jobs=out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("COLLECTOR_PORT", "8860")))
    a = ap.parse_args()
    print(f"[魔王解析与文案引擎] http://{a.host}:{a.port}", flush=True)
    app.run(host=a.host, port=a.port, threaded=True, debug=False)
