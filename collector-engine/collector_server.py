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

HERE = pathlib.Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
UI_DIR = HERE / "ui"

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from live_recorder import LiveRecorderManager

app = Flask(__name__, static_folder=None)

URL_RE = re.compile(r"https?://[^\s<>\"'\]\)\u4e00-\u9fff]+", re.IGNORECASE)
SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')

_STATE_LOCK = threading.Lock()
DOWNLOAD_JOBS: dict[str, dict[str, Any]] = {}
ASR_JOBS: dict[str, dict[str, Any]] = {}
_PICK_LOCK = threading.Lock()


@app.after_request
def _cors(resp):
    resp.headers.setdefault("Access-Control-Allow-Origin", "*")
    resp.headers.setdefault("Access-Control-Allow-Headers", "Content-Type")
    resp.headers.setdefault("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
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


def _transcribe_with_sherpa(wav_path: pathlib.Path, model_dir: pathlib.Path, language: str, on_pct) -> list[dict[str, Any]]:
    import numpy as np
    import sherpa_onnx

    model_file = model_dir / "model.int8.onnx"
    if not model_file.is_file():
        model_file = model_dir / "model.onnx"
    tokens_file = model_dir / "tokens.txt"

    recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model_file),
        tokens=str(tokens_file),
        num_threads=max(2, min(8, (os.cpu_count() or 4))),
        use_itn=True,
        language=(language if language and language != "auto" else ""),
    )

    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0

    # Chunk cleanly into 25-second segments so long videos transcribe reliably without OOM
    chunk_sec = 25.0
    chunk_samples = int(sr * chunk_sec)
    total_samples = len(pcm)
    segments: list[dict[str, Any]] = []
    pos = 0
    while pos < total_samples:
        end = min(total_samples, pos + chunk_samples)
        piece = pcm[pos:end]
        if len(piece) > sr * 0.2:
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


def _run_asr_job(jid: str, media_path_str: str, settings: dict[str, Any]) -> None:
    def update(**kw):
        with _STATE_LOCK:
            job = ASR_JOBS.get(jid)
            if job:
                job.update(kw)

    media_path = pathlib.Path(media_path_str)
    tmp_wav = pathlib.Path(tempfile.mkdtemp(prefix="mw_asr_")) / "audio_16k.wav"
    try:
        if not media_path.is_file():
            raise FileNotFoundError(f"媒体文件不存在: {media_path}")
        update(stage="正在调用 ffmpeg 抽取 16kHz 音频...", pct=10.0)
        duration = _extract_wav_16k(media_path, tmp_wav)
        update(duration=round(duration, 1), stage="正在本地离线推理识别文案...", pct=20.0)

        rt = detect_asr_runtime()
        lang = settings.get("asr_language") or "auto"
        segments: list[dict[str, Any]] = []

        if rt["sherpa_onnx"] and rt["model_ready"]:
            segments = _transcribe_with_sherpa(
                tmp_wav,
                pathlib.Path(rt["model_dir"]),
                lang,
                lambda p: update(pct=round(p, 1)),
            )
            engine_used = "sherpa-onnx (SenseVoice)"
        elif rt["faster_whisper"]:
            segments = _transcribe_with_faster_whisper(
                tmp_wav,
                lang,
                lambda p: update(pct=round(p, 1)),
            )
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

        update(
            status="done",
            pct=100.0,
            stage=f"识别完成 ({engine_used})",
            engine=engine_used,
            text=plain_text,
            srt=srt_text,
            segments=segments,
            txt_path=str(out_txt),
            srt_path=str(out_srt),
        )
    except Exception as exc:
        update(status="error", stage="识别失败", error=str(exc))
    finally:
        try:
            shutil.rmtree(tmp_wav.parent, ignore_errors=True)
        except Exception:
            pass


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


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("COLLECTOR_PORT", "8860")))
    a = ap.parse_args()
    print(f"[魔王解析与文案引擎] http://{a.host}:{a.port}", flush=True)
    app.run(host=a.host, port=a.port, threaded=True, debug=False)
