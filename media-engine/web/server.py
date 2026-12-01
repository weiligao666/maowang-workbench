#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
server.py —— 魔王工作台多媒体控制台（B站下载 + 本地视频/目录去水印 + QA 质检预览）

  python server.py            # 默认 http://127.0.0.1:8848
  python server.py --port 9000
"""
import argparse
import base64
import io
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import uuid
from pathlib import Path

from PIL import Image
import requests
from flask import Flask, Response, abort, jsonify, request, send_file

import bili_auth
import bili_auto as auto
import bili_dl as core
import wm_bridge

HERE = os.path.dirname(os.path.abspath(__file__))
UNIFIED_ROOT = Path(HERE).parent
COOKIE_FILE = os.path.join(HERE, "cookie_v.txt")
OUTDIR = str(UNIFIED_ROOT / "downloads")
WM_UPLOAD_DIR = UNIFIED_ROOT / "cache" / "wm_uploads"
SOURCING_ROOT = Path(os.environ.get("SOURCING_WORKFLOW_ROOT") or UNIFIED_ROOT)
_SOURCING_MODS = None
JOBS = {}
_lock = threading.Lock()
_pick_lock = threading.Lock()

app = Flask(__name__, static_folder=None)


@app.after_request
def _add_cors_headers(resp):
    resp.headers.setdefault("Access-Control-Allow-Origin", "*")
    resp.headers.setdefault("Access-Control-Allow-Headers", "Content-Type")
    resp.headers.setdefault("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    return resp

_STAGE_LABEL = {
    "probe": "探测媒体流",
    "trim": "截取导出片段",
    "sourcing_search": "批量寻源与自动体检",
    "sourcing_export": "批量切片导出",
    "detect": "检测水印与路由",
    "temporal_pass1": "时域光流融合 Pass 1",
    "temporal_pass2": "邻帧传播补全 Pass 2",
    "lama_fallback": "LaMa 语义补全未覆盖区",
    "temporal_polish": "时域平滑",
    "lama": "LaMa 逐帧语义修复",
    "unblend": "Alpha 反混合修复",
    "exporting": "封装导出视频",
    "qa": "自动 QA 质检",
}


def cookie():
    return bili_auth.read_cookie_file(COOKIE_FILE)


def sess():
    return core.new_session(cookie())


def jlog(jid, msg):
    with _lock:
        j = JOBS.get(jid)
        if not j:
            return
        j["logs"].append(f"{time.strftime('%H:%M:%S')}  {msg}")
        if len(j["logs"]) > 300:
            j["logs"] = j["logs"][-300:]
        j["msg"] = msg


def jset(jid, stage=None, pct=None, msg=None):
    with _lock:
        j = JOBS.get(jid)
        if not j:
            return
        if stage:
            j["stage"] = stage
        if pct is not None:
            j["pct"] = max(0.0, min(100.0, round(float(pct), 1)))
    if msg:
        jlog(jid, msg)


def _stage_fraction(stage: str, cur: int, total: int) -> float:
    frac = cur / max(total, 1)
    bands = {
        "probe": (0.00, 0.03),
        "detect": (0.03, 0.06),
        "temporal_pass1": (0.06, 0.56),
        "temporal_pass2": (0.56, 0.66),
        "lama_fallback": (0.66, 0.74),
        "temporal_polish": (0.74, 0.86),
        "lama": (0.06, 0.94),
        "unblend": (0.06, 0.94),
        "exporting": (0.86, 0.96),
        "qa": (0.96, 0.99),
    }
    lo, hi = bands.get(stage, (0.05, 0.95))
    return lo + (hi - lo) * frac


def _format_qa_item(res) -> dict:
    qa = dict(res.qa) if res.qa else None
    if qa and qa.get("verify_sheet_path"):
        qa["verify_url"] = "/api/qa-image?path=" + urllib.parse.quote(qa["verify_sheet_path"])
    return {
        "name": os.path.basename(res.input_path),
        "input_path": res.input_path,
        "output_path": res.output_path,
        "status": res.status,
        "route_used": res.route_used,
        "elapsed_sec": res.elapsed_sec,
        "analysis": res.analysis,
        "repair_stats": res.repair_stats,
        "qa": qa,
    }


def _parse_box(raw_box):
    if not raw_box:
        return None
    if isinstance(raw_box, (list, tuple)) and len(raw_box) == 4:
        return tuple(int(x) for x in raw_box)
    if isinstance(raw_box, str) and raw_box.strip():
        parts = [int(x) for x in re.split(r"[,\s]+", raw_box.strip()) if x]
        if len(parts) == 4:
            return tuple(parts)
    raise ValueError("水印框格式应为 4 个整数: X Y W H")


def _parse_time_spec(raw) -> float | None:
    """Parse seconds ('12.5') or 'MM:SS(.ms)' / 'HH:MM:SS(.ms)' into seconds."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if ":" not in s:
        try:
            val = float(s)
        except ValueError as e:
            raise ValueError(f"时间格式无效: {s}") from e
        if val < 0:
            raise ValueError("时间不能为负数")
        return val
    parts = s.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"时间格式无效: {s}（支持秒数、MM:SS 或 HH:MM:SS）")
    try:
        nums = [float(x) for x in parts]
    except ValueError as e:
        raise ValueError(f"时间格式无效: {s}") from e
    if any(x < 0 for x in nums):
        raise ValueError("时间不能为负数")
    return nums[0] * 60 + nums[1] if len(nums) == 2 else nums[0] * 3600 + nums[1] * 60 + nums[2]


def _detect_kd_download_dir() -> str:
    env_dir = (os.environ.get("BILIFETCH_KD_DIR") or "").strip()
    candidates = [env_dir] if env_dir else []
    candidates.append(str(UNIFIED_ROOT.parent / "下载"))
    candidates.append(str(UNIFIED_ROOT / "downloads"))
    candidates.append(str(UNIFIED_ROOT / "app" / "下载"))
    for c in candidates:
        if c and os.path.isdir(c):
            return c
    return ""


def _get_default_bili_outdir() -> str:
    env_out = (os.environ.get("BILIFETCH_OUTDIR") or "").strip()
    if env_out:
        return env_out
    kd_dl = _detect_kd_download_dir()
    if kd_dl:
        return kd_dl
    return OUTDIR


def _resolve_wm_token(token: str | None) -> Path | None:
    tok = (token or "").strip()
    if not tok:
        return None
    if not re.fullmatch(r"[0-9a-f]{12,32}", tok):
        raise ValueError("水印图标识无效，请重新上传")
    p = (WM_UPLOAD_DIR / f"{tok}.png").resolve()
    if WM_UPLOAD_DIR.resolve() not in p.parents or not p.is_file():
        raise ValueError("水印图已过期或不存在，请重新上传")
    return p


def _cleanup_old_wm_uploads() -> None:
    if not WM_UPLOAD_DIR.is_dir():
        return
    cutoff = time.time() - 86400
    for item in WM_UPLOAD_DIR.glob("*.png"):
        try:
            if item.stat().st_mtime < cutoff:
                item.unlink(missing_ok=True)
        except OSError:
            pass


def _open_native_dialog(kind: str, initial_dir: str | None = None) -> str:
    """Open a topmost native Windows file/directory dialog without requiring tkinter."""
    if os.name != "nt":
        raise RuntimeError("当前系统暂不支持本地弹窗选择，请手动粘贴路径")

    init_dir = (initial_dir or "").strip()
    if init_dir and not os.path.isdir(init_dir):
        init_dir = ""

    if kind == "video":
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            "Add-Type -AssemblyName System.Windows.Forms\n"
            "[System.Windows.Forms.Application]::EnableVisualStyles()\n"
            "$owner = New-Object System.Windows.Forms.Form\n"
            "$owner.TopMost = $true\n"
            "$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen\n"
            "$owner.ShowInTaskbar = $false\n"
            "$owner.Opacity = 0\n"
            "$owner.Size = New-Object System.Drawing.Size(1, 1)\n"
            "$owner.Show()\n"
            "$owner.Activate()\n"
            "$dlg = New-Object System.Windows.Forms.OpenFileDialog\n"
            "$dlg.Title = '选择需要处理的视频文件'\n"
            "$dlg.Filter = '视频文件 (*.mp4;*.mov;*.mkv;*.avi;*.webm;*.m4v;*.flv;*.ts)|*.mp4;*.mov;*.mkv;*.avi;*.webm;*.m4v;*.flv;*.ts|所有文件 (*.*)|*.*'\n"
            "$dlg.Multiselect = $false\n"
            "$init = $env:MW_DIALOG_INIT_DIR\n"
            "if ($init -and (Test-Path -LiteralPath $init -PathType Container)) { $dlg.InitialDirectory = $init }\n"
            "try {\n"
            "    if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {\n"
            "        [Console]::Write($dlg.FileName)\n"
            "    }\n"
            "} finally {\n"
            "    $dlg.Dispose()\n"
            "    $owner.Dispose()\n"
            "}\n"
        )
    else:
        title = "选择输出目录" if kind == "out_dir" else "选择视频所在文件夹"
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            "Add-Type -AssemblyName System.Windows.Forms\n"
            "[System.Windows.Forms.Application]::EnableVisualStyles()\n"
            "$owner = New-Object System.Windows.Forms.Form\n"
            "$owner.TopMost = $true\n"
            "$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen\n"
            "$owner.ShowInTaskbar = $false\n"
            "$owner.Opacity = 0\n"
            "$owner.Size = New-Object System.Drawing.Size(1, 1)\n"
            "$owner.Show()\n"
            "$owner.Activate()\n"
            "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog\n"
            f"$dlg.Description = '{title}'\n"
            "$dlg.UseDescriptionForTitle = $true\n"
            "$dlg.ShowNewFolderButton = $true\n"
            "$init = $env:MW_DIALOG_INIT_DIR\n"
            "if ($init -and (Test-Path -LiteralPath $init -PathType Container)) { $dlg.SelectedPath = $init }\n"
            "try {\n"
            "    if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {\n"
            "        [Console]::Write($dlg.SelectedPath)\n"
            "    }\n"
            "} finally {\n"
            "    $dlg.Dispose()\n"
            "    $owner.Dispose()\n"
            "}\n"
        )

    ps_exe = shutil.which("powershell.exe") or shutil.which("powershell") or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    env = dict(os.environ, MW_DIALOG_INIT_DIR=init_dir)
    proc = subprocess.run(
        [ps_exe, "-NoProfile", "-NonInteractive", "-STA", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        env=env,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "无法打开本地文件选择器").strip())
    return proc.stdout.strip()


def _format_clip_tag(val: float | None, default_tag: str) -> str:
    """Format clip timestamp cleanly for output filename (e.g. 0s, 15s, 12.5s)."""
    if val is None:
        return default_tag
    if abs(val - round(val)) < 1e-3:
        return f"{int(round(val))}s"
    return f"{val:.1f}s"


def _resolve_single_output(
    src: Path,
    out_str: str | None,
    start_s: float | None,
    end_s: float | None,
    with_watermark_removal: bool = True,
    default_ext: str = ".mp4",
) -> Path | None:
    """Resolve explicit output path or directory for a single video file."""
    if start_s is None and end_s is None:
        if not out_str:
            return None
        out_p = Path(out_str)
        if out_p.is_dir() or out_str.endswith(("\\", "/")) or not out_p.suffix:
            out_p.mkdir(parents=True, exist_ok=True)
            return wm_bridge.default_output_path(src, out_p, "_无水印" if with_watermark_removal else "_导出")
        out_p.parent.mkdir(parents=True, exist_ok=True)
        return out_p

    t0 = _format_clip_tag(start_s, "0s")
    t1 = _format_clip_tag(end_s, "end")
    suffix = "_无水印.mp4" if with_watermark_removal else default_ext
    clip_name = f"{src.stem}_片段_{t0}-{t1}{suffix}"
    if not out_str:
        target = src.parent / clip_name
    else:
        out_p = Path(out_str)
        if out_p.is_dir() or out_str.endswith(("\\", "/")) or not out_p.suffix:
            out_p.mkdir(parents=True, exist_ok=True)
            target = out_p / clip_name
        else:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            target = out_p
    try:
        if target.resolve() == src.resolve():
            target = target.with_name(f"{target.stem}_cut{target.suffix}")
    except OSError:
        pass
    return target


def _trim_video_clip(
    src: Path,
    dst: Path,
    start_s: float | None,
    end_s: float | None,
    trim_mode: str = "accurate",
    crf: int = 12,
) -> None:
    """Extract [start_s, end_s] using ffmpeg (accurate re-encode or lossless stream copy)."""
    mode_norm = (trim_mode or "accurate").strip().lower()
    if mode_norm not in ("accurate", "lossless"):
        raise ValueError(f"不支持的剪裁模式: {trim_mode}")

    ffmpeg = wm_bridge.get_ffmpeg_exe()
    dst.parent.mkdir(parents=True, exist_ok=True)
    base_cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
    if start_s is not None:
        base_cmd += ["-ss", f"{start_s:.3f}"]
    base_cmd += ["-i", str(src)]
    if end_s is not None:
        dur = end_s - (start_s or 0.0)
        if dur <= 0:
            raise ValueError("结束时间必须大于开始时间")
        base_cmd += ["-t", f"{dur:.3f}"]

    kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    if mode_norm == "lossless":
        extra = ["-movflags", "+faststart"] if dst.suffix.lower() in (".mp4", ".m4v", ".mov") else []
        res = subprocess.run(
            [*base_cmd, "-c", "copy", "-avoid_negative_ts", "make_zero", *extra, str(dst)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", **kw,
        )
        if res.returncode != 0:
            raise RuntimeError(f"无损直剪失败，请尝试切换精确帧剪裁: {(res.stderr or '').strip()}")
    else:
        crf_val = max(0, min(51, int(crf)))
        v_args = ["-c:v", "libx264", "-crf", str(crf_val), "-preset", "veryfast", "-pix_fmt", "yuv420p"]
        res = subprocess.run(
            [*base_cmd, *v_args, "-c:a", "copy", "-movflags", "+faststart", str(dst)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", **kw,
        )
        if res.returncode != 0:
            res2 = subprocess.run(
                [*base_cmd, *v_args, "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", **kw,
            )
            if res2.returncode != 0:
                raise RuntimeError(f"片段截取失败: {(res2.stderr or res.stderr).strip()}")

    if not dst.is_file() or dst.stat().st_size == 0:
        raise RuntimeError("片段截取输出为空，请确认起止时间在视频总时长范围内")


# ─────────────────────────── 页面与基础接口 ───────────────────────────
@app.get("/")
def index():
    with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
        return Response(f.read(), mimetype="text/html; charset=utf-8")


_NAV_LOCK = threading.Lock()
_NAV_CACHE: dict = {"ck": None, "ts": 0.0, "data": None, "inflight": False, "ev": None}


def _invalidate_nav_cache() -> None:
    with _NAV_LOCK:
        _NAV_CACHE["ck"] = None
        _NAV_CACHE["ts"] = 0.0
        _NAV_CACHE["data"] = None


def _get_bili_nav_fast(ck: str) -> dict:
    """Return Bilibili login info without blocking /api/status beyond ~0.35s (Electron probes with 1.2s timeout)."""
    default_res = {"login": False, "uname": None, "vip": None, "vip_label": "", "mid": None, "cookie_invalid": False}
    if not ck:
        return default_res
    now = time.time()
    ev_to_wait: threading.Event | None = None
    with _NAV_LOCK:
        if _NAV_CACHE["ck"] == ck and _NAV_CACHE["data"] is not None and (now - _NAV_CACHE["ts"]) < 60.0:
            return dict(_NAV_CACHE["data"])
        cached_stale = dict(_NAV_CACHE["data"]) if (_NAV_CACHE["ck"] == ck and _NAV_CACHE["data"] is not None) else None
        if not _NAV_CACHE["inflight"]:
            ev = threading.Event()
            _NAV_CACHE["inflight"] = True
            _NAV_CACHE["ev"] = ev

            def _worker(cookie_val: str, done_ev: threading.Event) -> None:
                res = dict(default_res)
                try:
                    s = core.new_session(cookie_val)
                    r = s.get(f"{core.API}/x/web-interface/nav", timeout=4).json()
                    d = r.get("data") or {}
                    is_login = bool(d.get("isLogin"))
                    res = {
                        "login": is_login,
                        "uname": d.get("uname"),
                        "vip": d.get("vipStatus"),
                        "vip_label": (d.get("vip_label") or {}).get("text") or "",
                        "mid": d.get("mid"),
                        "cookie_invalid": not is_login,
                    }
                except Exception:
                    pass
                with _NAV_LOCK:
                    _NAV_CACHE["ck"] = cookie_val
                    _NAV_CACHE["ts"] = time.time()
                    _NAV_CACHE["data"] = res
                    _NAV_CACHE["inflight"] = False
                done_ev.set()

            threading.Thread(target=_worker, args=(ck, ev), daemon=True).start()
            ev_to_wait = ev
        else:
            ev_to_wait = _NAV_CACHE.get("ev")

    if cached_stale is not None:
        return cached_stale
    if ev_to_wait is not None:
        ev_to_wait.wait(timeout=0.35)
        with _NAV_LOCK:
            if _NAV_CACHE["ck"] == ck and _NAV_CACHE["data"] is not None:
                return dict(_NAV_CACHE["data"])
    return default_res


@app.get("/api/status")
def api_status():
    ck = cookie()
    ai_ok = wm_bridge.is_ai_available()
    caps = ["local_pick", "clip_trim", "clip_only", "probe_meta", "open_folder", "qr_login", "cookie_login", "wm_template", "tv_clean_probe", "sourcing_v1"]
    if ai_ok:
        caps.append("ai_wm")
    has_cookie = bool(ck)
    kd_dir = _detect_kd_download_dir()
    bili_outdir = _get_default_bili_outdir()
    nav = _get_bili_nav_fast(ck)
    return jsonify(
        login=nav["login"],
        uname=nav["uname"],
        vip=nav["vip"],
        vip_label=nav["vip_label"],
        mid=nav["mid"],
        has_cookie=has_cookie,
        cookie_invalid=has_cookie and nav["cookie_invalid"],
        kd_download_dir=kd_dir,
        bili_outdir=bili_outdir,
        workflow_ok=True,
        ai_wm_available=ai_ok,
        ai_wm_hint=("" if ai_ok else wm_bridge.ai_missing_reason()),
        local_pick_ok=True,
        capabilities=caps,
    )


# ─────────────────────────── B站登录态管理（扫码 / 贴 Cookie） ───────────────────────────
@app.post("/api/auth/qr/generate")
def api_auth_qr_generate():
    try:
        return jsonify(bili_auth.qr_generate())
    except requests.RequestException as e:
        return jsonify(error=f"连接 B 站二维码接口失败: {e}"), 502
    except Exception as e:
        return jsonify(error=f"{type(e).__name__}: {e}"), 500


@app.route("/api/auth/qr/poll", methods=["GET", "POST"])
def api_auth_qr_poll():
    if request.method == "POST":
        key = ((request.get_json(silent=True) or {}).get("qrcode_key") or "").strip()
    else:
        key = (request.args.get("qrcode_key") or "").strip()
    if not key:
        return jsonify(error="缺少 qrcode_key"), 400
    try:
        res = bili_auth.qr_poll(key, COOKIE_FILE)
        if res.get("status") == "ok" or res.get("login"):
            _invalidate_nav_cache()
        return jsonify(res)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except PermissionError as e:
        return jsonify(error=str(e)), 400
    except requests.RequestException as e:
        return jsonify(error=f"轮询 B 站登录状态失败: {e}"), 502
    except Exception as e:
        return jsonify(error=f"{type(e).__name__}: {e}"), 500


@app.post("/api/auth/cookie")
def api_auth_cookie():
    d = request.get_json(silent=True) or {}
    raw = d.get("raw") if "raw" in d else d.get("cookie", "")
    try:
        parsed = bili_auth.parse_cookie_input(str(raw or ""))
        final_cookie, info = bili_auth.verify_and_enrich_cookie(parsed)
        bili_auth.write_cookie_atomic(COOKIE_FILE, final_cookie)
        _invalidate_nav_cache()
        return jsonify(ok=True, **info)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except PermissionError as e:
        return jsonify(error=str(e)), 400
    except requests.RequestException as e:
        return jsonify(error=f"连接 B 站校验 Cookie 失败: {e}"), 502
    except Exception as e:
        return jsonify(error=f"{type(e).__name__}: {e}"), 500


@app.post("/api/auth/logout")
def api_auth_logout():
    try:
        bili_auth.write_cookie_atomic(COOKIE_FILE, "")
        _invalidate_nav_cache()
        return jsonify(ok=True)
    except Exception as e:
        return jsonify(error=f"清除本地登录态失败: {e}"), 500


# ─────────────────────────── B站链接解析与封面代理 ───────────────────────────
@app.post("/api/probe")
def api_probe():
    url = (request.get_json(silent=True) or {}).get("url", "").strip()
    if not url:
        return jsonify(error="请输入视频链接或 BV 号"), 400
    try:
        s = sess()
        kind, payload, part = auto.resolve(url, s)
        info, cid = auto.probe(s, kind, payload, part)
        bvid = info.get("bvid") or (payload if kind == "video" else "")
        aid = info.get("aid")
        web_dash = auto.get_dash(s, kind, payload, bvid, cid,
                                 info.get("ep_id") if kind == "bangumi" else None)
        tv_clean = auto.probe_tv_clean(aid, cid) if (kind == "video" and aid) else {
            "has_clean": False,
            "clean_qns": [],
            "clean_dash": {},
            "accept_watermark": [],
            "accept_quality": [],
        }
        rows = auto.list_combined_tiers(web_dash, tv_clean)
        if not rows:
            return jsonify(error="没有返回 DASH（可能是互动视频/付费内容）"), 400
        clean_found = bool(tv_clean.get("has_clean"))
        clean_rows = [r for r in rows if r.get("_clean")]
        default_qn = clean_rows[0]["id"] if clean_rows else rows[0]["id"]
        clean_ids = [r.get("_stream_id") for r in clean_rows if r.get("_stream_id")]
        clean_message = (
            f"✓ 已找到 B站原生无水印源（TV 端 {clean_ids[0]} 无水印流）"
            if clean_found and clean_ids
            else ("✓ 已找到 B站原生无水印源" if clean_found
                  else "未命中 TV 端 100070 无水印流（该稿件 B站全端流均带角标或仅提供 Web 原流）")
        )
        dur = info.get("duration") or 0
        if not dur and info.get("pages"):
            dur = info["pages"][0].get("duration") or 0
        owner = info.get("owner") or {}
        return jsonify(
            title=info.get("title", ""),
            cover=info.get("pic") or "",
            duration=dur,
            up=owner.get("name") or "",
            bvid=bvid, cid=cid, kind=kind,
            clean_found=clean_found,
            clean_source="tv_100070" if clean_found else "",
            clean_message=clean_message,
            ai_wm_available=wm_bridge.is_ai_available(),
            default_qn=default_qn,
            accept_watermark=tv_clean.get("accept_watermark") or [],
            tiers=[{
                "qn": r["id"],
                "label": core.QUALITY.get(r["id"], str(r["id"])),
                "w": r.get("width"), "h": r.get("height"),
                "kbps": r.get("bandwidth", 0) // 1000,
                "codec": r.get("codecs") or "",
                "source": r.get("_source", "web"),
                "clean": bool(r.get("_clean", False)),
                "stream_id": r.get("_stream_id", ""),
            } for r in rows],
        )
    except SystemExit as e:
        return jsonify(error=str(e)), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify(error=f"{type(e).__name__}: {e}"), 500


@app.get("/api/img")
def api_img():
    u = request.args.get("url", "")
    if not re.match(r"^https?://[\w\-.]*hdslb\.com/", u):
        abort(400)
    try:
        r = requests.get(u, headers={"Referer": "https://www.bilibili.com/",
                                     "User-Agent": core.UA}, timeout=20)
        return Response(r.content, mimetype=r.headers.get("Content-Type", "image/jpeg"))
    except Exception:
        abort(502)


# ─────────────────────────── 本地视频/目录诊断与去水印 ───────────────────────────
@app.post("/api/local/pick")
def api_local_pick():
    d = request.get_json(silent=True) or {}
    kind = (d.get("kind") or "video").strip()
    if kind not in ("video", "dir", "out_dir"):
        return jsonify(error=f"不支持的选择类型: {kind}"), 400
    raw_init = (d.get("initial_dir") or "").strip()
    init_dir = ""
    if raw_init == "kd":
        init_dir = _detect_kd_download_dir()
    elif raw_init:
        rp = Path(raw_init)
        if rp.is_dir():
            init_dir = str(rp)
        elif rp.parent.is_dir():
            init_dir = str(rp.parent)
    if not _pick_lock.acquire(blocking=False):
        return jsonify(error="文件选择窗口已打开，请先完成或取消当前选择"), 409
    try:
        selected = _open_native_dialog(kind, init_dir) if init_dir else _open_native_dialog(kind)
    except Exception as e:
        traceback.print_exc()
        return jsonify(error=f"打开文件选择器失败: {e}"), 500
    finally:
        _pick_lock.release()

    if not selected:
        return jsonify(path="", cancelled=True)
    p = Path(selected)
    return jsonify(
        path=str(p),
        cancelled=False,
        is_dir=p.is_dir(),
        name=p.name,
        size_bytes=p.stat().st_size if p.is_file() else 0,
    )


@app.post("/api/local/open-folder")
def api_local_open_folder():
    d = request.get_json(silent=True) or {}
    jid = (d.get("job") or "").strip()
    idx = int(d.get("idx") or 0)
    with _lock:
        j = JOBS.get(jid)
        files = list(j["files"]) if j else []
    if not j or idx < 0 or idx >= len(files):
        return jsonify(error="未找到对应输出文件"), 404
    target = Path(files[idx]).resolve()
    if not target.exists():
        return jsonify(error=f"文件不存在: {target}"), 404
    if os.name == "nt":
        args = ["explorer", f"/select,{target}"] if target.is_file() else ["explorer", str(target)]
        subprocess.Popen(args)
    return jsonify(ok=True, path=str(target))


# ─────────────────────────── 水印图片上传与模板匹配 ───────────────────────────
@app.post("/api/watermark/upload")
def api_watermark_upload():
    raw_bytes = None
    video_path_str = ""
    if request.files and "file" in request.files:
        f = request.files["file"]
        raw_bytes = f.read()
        video_path_str = (request.form.get("video_path") or "").strip().strip('"')
    else:
        d = request.get_json(silent=True) or {}
        video_path_str = (d.get("video_path") or "").strip().strip('"')
        data_url = (d.get("data_url") or "").strip()
        if data_url:
            if "," in data_url:
                data_url = data_url.split(",", 1)[1]
            try:
                raw_bytes = base64.b64decode(data_url)
            except Exception:
                return jsonify(error="水印图片编码无效"), 400

    if not raw_bytes:
        return jsonify(error="请上传或粘贴水印图片"), 400
    if len(raw_bytes) > 10 * 1024 * 1024:
        return jsonify(error="水印图片过大（请裁剪为 10MB 以内）"), 400

    try:
        img = Image.open(io.BytesIO(raw_bytes))
        img.load()
        if img.mode not in ("RGB", "RGBA", "L"):
            img = img.convert("RGBA")
        w, h = img.size
        if w < 8 or h < 8:
            return jsonify(error="水印图片尺寸过小，请截图完整水印区域"), 400
    except Exception:
        return jsonify(error="无法识别该图片文件，请上传 PNG / JPG / WebP 截图"), 400

    WM_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_old_wm_uploads()
    token = uuid.uuid4().hex[:16]
    dst = WM_UPLOAD_DIR / f"{token}.png"
    img.save(str(dst), format="PNG")

    match_info = None
    match_error = None
    if video_path_str:
        vp = Path(video_path_str)
        if vp.is_file():
            try:
                match_info = wm_bridge.inspect_video(vp, template_path=dst, quick=True)
            except Exception as e:
                match_error = str(e)

    return jsonify(
        wm_token=token,
        width=w,
        height=h,
        preview_url=f"/api/watermark/image/{token}",
        match=match_info,
        match_error=match_error,
    )


@app.get("/api/watermark/image/<token>")
def api_watermark_image(token):
    try:
        p = _resolve_wm_token(token)
    except ValueError:
        abort(404)
    if p is None:
        abort(404)
    return send_file(str(p), mimetype="image/png")


@app.post("/api/local/probe-meta")
def api_local_probe_meta():
    """Fast metadata-only video probe for duration/resolution display without watermark scanning."""
    d = request.get_json(silent=True) or {}
    path_str = (d.get("path") or "").strip().strip('"')
    if not path_str:
        return jsonify(error="请输入本地视频路径"), 400
    p = Path(path_str)
    if not p.is_file():
        return jsonify(error=f"视频文件不存在: {p}"), 404
    try:
        meta = wm_bridge.probe_video(p)
        return jsonify(
            path=str(p.resolve()),
            name=p.name,
            size_bytes=p.stat().st_size,
            meta=meta.to_dict(),
        )
    except Exception as e:
        return jsonify(error=f"{type(e).__name__}: {e}"), 400


@app.post("/api/local/inspect")
def api_local_inspect():
    d = request.get_json(silent=True) or {}
    path_str = (d.get("path") or "").strip().strip('"')
    recursive = bool(d.get("recursive", False))
    if not path_str:
        return jsonify(error="请输入本地视频路径或目录路径"), 400
    p = Path(path_str)
    if not p.exists():
        return jsonify(error=f"路径不存在: {p}"), 404
    try:
        if p.is_dir():
            videos = wm_bridge.list_videos_in_dir(p, recursive=recursive)
            return jsonify(
                kind="dir",
                path=str(p.resolve()),
                count=len(videos),
                videos=[str(v) for v in videos[:100]],
            )
        box = _parse_box(d.get("box"))
        tpl_path = _resolve_wm_token(d.get("wm_token")) if box is None else None
        info = wm_bridge.inspect_video(p, box=box, template_path=tpl_path)
        return jsonify(kind="file", path=str(p.resolve()), **info)
    except Exception as e:
        traceback.print_exc()
        return jsonify(error=f"{type(e).__name__}: {e}"), 400


def _enqueue_clip_job(d: dict):
    """Validate pure clip-trim parameters and enqueue background export job."""
    path_str = (d.get("path") or "").strip().strip('"')
    out_str = (d.get("output") or "").strip().strip('"') or None
    trim_mode = (d.get("trim_mode") or "accurate").strip().lower()
    crf = int(d.get("crf") or 15)
    if not path_str:
        return jsonify(error="请先选择需要截取的本地视频文件"), 400
    p = Path(path_str)
    if not p.exists():
        return jsonify(error=f"文件不存在: {p}"), 404
    if p.is_dir():
        return jsonify(error="仅截取片段不支持整个文件夹，请选择单个视频文件"), 400
    if trim_mode not in ("accurate", "lossless"):
        return jsonify(error=f"不支持的剪裁模式: {trim_mode}"), 400
    try:
        start_s = _parse_time_spec(d.get("start_time"))
        end_s = _parse_time_spec(d.get("end_time"))
        if start_s is None and end_s is None:
            raise ValueError("请至少填写开始时间或结束时间（例如 0:15 或 45）")
        if start_s is not None and end_s is not None and end_s <= start_s:
            raise ValueError("片段结束时间必须大于开始时间")
    except ValueError as e:
        return jsonify(error=str(e)), 400

    jid = uuid.uuid4().hex[:12]
    with _lock:
        JOBS[jid] = {
            "id": jid,
            "kind": "local_clip",
            "stage": "queued",
            "pct": 0.0,
            "msg": "排队中",
            "logs": [],
            "files": [],
            "qa_items": [],
            "route": f"clip_{trim_mode}",
            "title": p.name,
            "raw": None,
            "error": None,
            "t0": time.time(),
        }

    threading.Thread(
        target=_clip_worker,
        args=(jid, p, out_str, start_s, end_s, trim_mode, crf),
        daemon=True,
    ).start()
    return jsonify(job=jid)


def _clip_worker(
    jid: str,
    p: Path,
    out_str: str | None,
    start_s: float | None,
    end_s: float | None,
    trim_mode: str,
    crf: int,
) -> None:
    try:
        jset(jid, "probe", 8, f"读取视频信息: {p.name}")
        meta = wm_bridge.probe_video(p)
        if meta.duration and start_s is not None and start_s >= meta.duration:
            raise ValueError(f"开始时间 ({start_s:.1f}s) 超出视频总时长 ({meta.duration:.1f}s)")

        default_ext = (p.suffix or ".mp4") if trim_mode == "lossless" else ".mp4"
        out_path = _resolve_single_output(
            p,
            out_str,
            start_s,
            end_s,
            with_watermark_removal=False,
            default_ext=default_ext,
        )
        assert out_path is not None
        end_label = f"{end_s:.1f}s" if end_s is not None else "结尾"
        mode_label = "极速无损直剪" if trim_mode == "lossless" else f"精确帧剪裁 (CRF {crf})"
        jset(jid, "trim", 35, f"正在导出片段 ({start_s or 0:.1f}s ~ {end_label}) · {mode_label}…")
        _trim_video_clip(p, out_path, start_s, end_s, trim_mode=trim_mode, crf=crf)

        with _lock:
            JOBS[jid]["files"] = [str(out_path)]
        sz = out_path.stat().st_size / 1048576
        jset(jid, "done", 100, f"导出完成（{mode_label}，{sz:.1f} MB，未做去水印）")
    except Exception as e:
        traceback.print_exc()
        with _lock:
            JOBS[jid]["error"] = f"{type(e).__name__}: {e}"
        jset(jid, "error", None, f"失败：{e}")


@app.post("/api/local/clip")
def api_local_clip():
    """Cut [start_time, end_time] and export directly without watermark removal."""
    d = request.get_json(silent=True) or {}
    return _enqueue_clip_job(d)


@app.post("/api/local/start")
def api_local_start():
    d = request.get_json(silent=True) or {}
    if (d.get("action") or "").strip().lower() == "clip":
        return _enqueue_clip_job(d)
    path_str = (d.get("path") or "").strip().strip('"')
    out_str = (d.get("output") or "").strip().strip('"') or None
    mode = (d.get("mode") or "auto").strip()
    crf = int(d.get("crf") or 16)
    recursive = bool(d.get("recursive", False))
    run_qa = bool(d.get("qa", True))
    copy_if_clean = bool(d.get("copy_if_clean", False))
    try:
        box = _parse_box(d.get("box"))
        tpl_path = _resolve_wm_token(d.get("wm_token")) if box is None else None
        start_s = _parse_time_spec(d.get("start_time"))
        end_s = _parse_time_spec(d.get("end_time"))
        if start_s is not None and end_s is not None and end_s <= start_s:
            raise ValueError("片段结束时间必须大于开始时间")
    except ValueError as e:
        return jsonify(error=str(e)), 400

    if not path_str:
        return jsonify(error="请输入本地视频或目录路径"), 400
    p = Path(path_str)
    if not p.exists():
        return jsonify(error=f"路径不存在: {p}"), 404
    if p.is_dir() and (start_s is not None or end_s is not None):
        return jsonify(error="片段起止时间仅支持单个视频文件，不支持目录批量"), 400

    jid = uuid.uuid4().hex[:12]
    with _lock:
        JOBS[jid] = {
            "id": jid,
            "kind": "local_dir" if p.is_dir() else "local_file",
            "stage": "queued",
            "pct": 0.0,
            "msg": "排队中",
            "logs": [],
            "files": [],
            "qa_items": [],
            "route": mode,
            "title": p.name,
            "raw": None,
            "error": None,
            "t0": time.time(),
        }

    threading.Thread(
        target=_local_worker,
        args=(jid, p, out_str, mode, box, crf, recursive, run_qa, copy_if_clean, start_s, end_s, tpl_path),
        daemon=True,
    ).start()
    return jsonify(job=jid)


def _local_worker(
    jid, p: Path, out_str, mode, box, crf, recursive, run_qa, copy_if_clean,
    start_s: float | None = None, end_s: float | None = None, tpl_path: Path | None = None,
):
    tmp_dir_obj = None
    try:
        if p.is_dir():
            videos = wm_bridge.list_videos_in_dir(p, recursive=recursive)
            if not videos:
                raise RuntimeError(f"目录内未发现待处理视频: {p}")
            jset(jid, "detect", 2, f"批量扫描到 {len(videos)} 个待处理视频，开始执行…")

            def on_batch_prog(vi, vt, name, stage, cur, total):
                sub = _stage_fraction(stage, cur, total)
                pct = ((vi - 1) + sub) / max(vt, 1) * 100.0
                label = _STAGE_LABEL.get(stage, stage)
                msg = None
                if cur == total or cur % 50 == 0 or stage in ("probe", "detect", "qa"):
                    msg = f"[{vi}/{vt} {name}] {label} {cur}/{total}"
                jset(jid, "fix", pct, msg)

            results, summary_path = wm_bridge.run_batch_watermark_workflow(
                input_dir=p,
                output_dir=out_str,
                recursive=recursive,
                mode=mode,
                box=box,
                template_path=tpl_path,
                crf=crf,
                run_qa_check=run_qa,
                copy_if_clean=copy_if_clean,
                progress_cb=on_batch_prog,
            )
            out_files = [r.output_path for r in results if r.output_path and os.path.exists(r.output_path)]
            qa_items = [_format_qa_item(r) for r in results]
            with _lock:
                JOBS[jid]["files"] = out_files
                JOBS[jid]["qa_items"] = qa_items
                JOBS[jid]["summary_path"] = str(summary_path)
            jset(jid, "done", 100, f"批量完成：共 {len(results)} 个，导出 {len(out_files)} 个成品")
            return

        # Single local file (with optional clip trim)
        work_input = p
        resolved_out = _resolve_single_output(p, out_str, start_s, end_s)
        if start_s is not None or end_s is not None:
            jset(jid, "probe", 1, f"正在截取片段 ({start_s or 0:.1f}s ~ {end_s if end_s is not None else '结尾'})…")
            tmp_dir_obj = tempfile.TemporaryDirectory(prefix="bilifetch_clip_")
            clip_path = Path(tmp_dir_obj.name) / f"{p.stem}_clip.mp4"
            _trim_video_clip(p, clip_path, start_s, end_s)
            work_input = clip_path
            jset(jid, "probe", 3, f"片段截取完成 ({clip_path.stat().st_size / 1048576:.1f} MB)，开始检测与去水印…")
        else:
            jset(jid, "probe", 1, f"开始处理本地视频: {p.name}")

        def on_prog(stage, cur, total):
            pct = _stage_fraction(stage, cur, total) * 100.0
            label = _STAGE_LABEL.get(stage, stage)
            msg = None
            if cur == total or cur % 50 == 0 or stage in ("probe", "detect", "temporal_pass2", "lama_fallback", "qa"):
                msg = f"{label}: {cur}/{total}"
            jset(jid, "fix" if stage not in ("probe", "detect") else stage, pct, msg)

        res = wm_bridge.run_watermark_workflow(
            input_path=work_input,
            output_path=resolved_out,
            mode=mode,
            box=box,
            template_path=tpl_path,
            crf=crf,
            run_qa_check=run_qa,
            copy_if_clean=copy_if_clean,
            progress_cb=on_prog,
        )
        item = _format_qa_item(res)
        item["input_path"] = str(p)
        item["name"] = p.name
        with _lock:
            JOBS[jid]["route"] = res.route_used
            JOBS[jid]["qa_items"] = [item]
            if res.output_path and os.path.exists(res.output_path):
                JOBS[jid]["files"] = [res.output_path]
        if res.status == "skipped_no_watermark":
            jset(jid, "done", 100, "未检测到水印，跳过修复")
        else:
            sz = os.path.getsize(res.output_path) / 1048576
            jset(jid, "done", 100, f"完成（路线: {res.route_used}，{sz:.1f} MB）")
    except Exception as e:
        traceback.print_exc()
        with _lock:
            JOBS[jid]["error"] = f"{type(e).__name__}: {e}"
        jset(jid, "error", None, f"失败：{e}")
    finally:
        if tmp_dir_obj is not None:
            tmp_dir_obj.cleanup()


# ─────────────────────────── B站链接下载 + 去水印任务 ───────────────────────────
@app.post("/api/start")
def api_start():
    d = request.get_json(silent=True) or {}
    url = (d.get("url") or "").strip()
    if not url:
        return jsonify(error="缺少 url"), 400
    qn = int(d.get("qn") or 127)
    do_fix = bool(d.get("fix", True))
    force_fix = bool(d.get("force_fix", False))
    mode = (d.get("mode") or "auto").strip()
    crf = int(d.get("crf") or 17)
    run_qa = bool(d.get("qa", True))
    outdir = (d.get("outdir") or "").strip().strip('"') or _get_default_bili_outdir()
    try:
        box = _parse_box(d.get("box"))
        tpl_path = _resolve_wm_token(d.get("wm_token")) if box is None else None
    except ValueError as e:
        return jsonify(error=str(e)), 400

    jid = uuid.uuid4().hex[:12]
    with _lock:
        JOBS[jid] = {
            "id": jid,
            "kind": "bili_url",
            "stage": "queued",
            "pct": 0.0,
            "msg": "排队中",
            "logs": [],
            "files": [],
            "qa_items": [],
            "route": mode,
            "source": "",
            "clean_source": False,
            "title": d.get("title", ""),
            "raw": None,
            "error": None,
            "t0": time.time(),
        }
    threading.Thread(
        target=worker,
        args=(jid, url, qn, do_fix, box, mode, crf, run_qa, outdir, tpl_path, force_fix),
        daemon=True,
    ).start()
    return jsonify(job=jid)


def worker(jid, url, qn, do_fix, box, mode="auto", crf=17, run_qa=True, outdir=None, tpl_path=None, force_fix=False):
    try:
        s = sess()
        jset(jid, "probe", 1, "解析链接…")
        kind, payload, part = auto.resolve(url, s)
        info, cid = auto.probe(s, kind, payload, part)
        bvid = info.get("bvid") or (payload if kind == "video" else "")
        aid = info.get("aid")
        title = info.get("title") or "video"
        jset(jid, "probe", 3, f"《{title}》 cid={cid}")
        with _lock:
            JOBS[jid]["title"] = title

        web_dash = auto.get_dash(s, kind, payload, bvid, cid,
                                 info.get("ep_id") if kind == "bangumi" else None)
        tv_clean = auto.probe_tv_clean(aid, cid) if (kind == "video" and aid) else {
            "has_clean": False,
            "clean_qns": [],
            "clean_dash": {},
            "accept_watermark": [],
            "accept_quality": [],
        }
        dash, tier, use_tv_clean = auto.select_download_source(web_dash, tv_clean, qn)
        if not dash or not tier:
            raise RuntimeError("没有返回 DASH 流")

        if use_tv_clean:
            dl_sess = core.new_tv_session()
            sid = tier.get("_stream_id") or "100070"
            jset(
                jid,
                "download",
                5,
                f"✓ 已找到 B站原生无水印源（TV 端 {sid} 流），"
                f"选用 {core.QUALITY.get(tier['id'], tier['id'])} "
                f"{tier.get('width')}x{tier.get('height')} 直接无损下载…",
            )
        else:
            dl_sess = s
            jset(
                jid,
                "download",
                5,
                f"未命中 TV 端无水印源，选用 Web 原流 {core.QUALITY.get(tier['id'], tier['id'])} "
                f"{tier.get('width')}x{tier.get('height')}",
            )

        target_outdir = outdir or _get_default_bili_outdir()
        os.makedirs(target_outdir, exist_ok=True)
        base = os.path.join(target_outdir, core.safe(title))

        def cb_v(got, total):
            jset(jid, "download", 5 + 45 * got / max(total, 1) if total else None)

        def cb_a(got, total):
            jset(jid, "download", 50 + 8 * got / max(total, 1) if total else None)

        vt, at, vinfo = auto.download_streams(dl_sess, dash, tier, base, cb_v=cb_v, cb_a=cb_a)
        jset(jid, "merge", 60, "合并音视频…")
        raw = base + ".mp4"
        core.merge(vt, at, raw)
        for f in (vt, at):
            if os.path.exists(f):
                os.remove(f)
        with _lock:
            JOBS[jid]["raw"] = raw
            JOBS[jid]["source"] = "tv_clean" if use_tv_clean else "web"
            JOBS[jid]["clean_source"] = bool(use_tv_clean)
        mb = os.path.getsize(raw) / 1048576

        if use_tv_clean and not force_fix:
            with _lock:
                JOBS[jid]["files"] = [raw]
                JOBS[jid]["route"] = "tv_clean"
            jset(jid, "done", 100, f"完成（✓ 已找到 B站原生无水印源，直接无损保存 {mb:.1f} MB，不走 AI 去水印）")
            return

        if not do_fix:
            with _lock:
                JOBS[jid]["files"] = [raw]
                JOBS[jid]["route"] = "direct"
            jset(jid, "done", 100, f"完成（已直接保存 B 站源视频 {mb:.1f} MB）")
            return

        if not wm_bridge.is_ai_available():
            with _lock:
                JOBS[jid]["files"] = [raw]
                JOBS[jid]["route"] = "direct"
            jset(jid, "done", 100, f"原片已保存 {mb:.1f} MB（未安装 AI 去水印扩展包，已跳过 AI 去水印）")
            return

        jset(jid, "detect", 64, f"原片 {mb:.1f} MB，检测水印与路由…")

        def on_fix(stage, cur, total):
            pct = 64.0 + 35.0 * _stage_fraction(stage, cur, total)
            label = _STAGE_LABEL.get(stage, stage)
            msg = None
            if cur == total or cur % 50 == 0 or stage in ("detect", "temporal_pass2", "lama_fallback", "qa"):
                msg = f"{label}: {cur}/{total}"
            jset(jid, "fix" if stage != "detect" else "detect", pct, msg)

        clean = base + "_clean.mp4"
        res = wm_bridge.run_watermark_workflow(
            input_path=raw,
            output_path=clean,
            mode=mode,
            box=box,
            template_path=tpl_path,
            crf=crf,
            run_qa_check=run_qa,
            progress_cb=on_fix,
        )
        item = _format_qa_item(res)
        with _lock:
            JOBS[jid]["route"] = res.route_used
            JOBS[jid]["qa_items"] = [item]

        if res.status == "skipped_no_watermark":
            with _lock:
                JOBS[jid]["files"] = [raw]
            jset(jid, "done", 100, "画面无烧入水印，保留原片")
            return

        with _lock:
            JOBS[jid]["files"] = [res.output_path]
        jset(jid, "done", 100, f"完成（路线: {res.route_used}，{os.path.getsize(res.output_path)/1048576:.1f} MB）")
    except Exception as e:
        traceback.print_exc()
        with _lock:
            JOBS[jid]["error"] = f"{type(e).__name__}: {e}"
        jset(jid, "error", None, f"失败：{e}")


# ─────────────────────────── 第一期/二期：批量寻源筛选与智能切片 ───────────────────────────
def _get_sourcing():
    global _SOURCING_MODS
    if _SOURCING_MODS is None:
        sr = str(SOURCING_ROOT)
        if os.path.isdir(sr) and sr not in sys.path:
            sys.path.insert(0, sr)
        from sourcing_workflow import config as s_cfg
        from sourcing_workflow import exporter as s_exp
        from sourcing_workflow import inspector as s_insp
        from sourcing_workflow import pipeline as s_pipe
        from sourcing_workflow.store import SourcingStore

        _SOURCING_MODS = {
            "cfg": s_cfg,
            "pipe": s_pipe,
            "insp": s_insp,
            "exp": s_exp,
            "store": SourcingStore(s_cfg.DB_PATH),
        }
    return _SOURCING_MODS


def _format_sourcing_cand(c: dict) -> dict:
    item = dict(c)
    pp = item.get("preview_path") or ""
    if pp and os.path.isfile(pp):
        item["preview_url"] = f"/api/sourcing/preview/{item['id']}?v={int(os.path.getmtime(pp) * 1000)}"
    else:
        item["preview_url"] = ""
    lp = item.get("local_path") or ""
    if lp and os.path.isfile(lp):
        item["video_url"] = f"/api/sourcing/video/{item['id']}"
    else:
        item["video_url"] = ""
    return item


_VIDEO_MIME_MAP = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".flv": "video/x-flv",
}


@app.get("/api/sourcing/summary")
def api_sourcing_summary():
    try:
        sm = _get_sourcing()
        raw_xlsx = (request.args.get("xlsx") or "").strip().strip('"')
        collector = (request.args.get("collector") or "").strip() or None
        xp = Path(raw_xlsx) if raw_xlsx else sm["cfg"].DEFAULT_MASTER_XLSX
        res = sm["pipe"].sync_master_and_get_summary(xlsx_path=xp, store=sm["store"], collector=collector)
        res.pop("cat_stats_map", None)
        res["export_dir"] = str(sm["cfg"].OUTPUT_DIR)
        return jsonify(res)
    except Exception as e:
        traceback.print_exc()
        return jsonify(error=f"{type(e).__name__}: {e}"), 500


@app.get("/api/sourcing/candidates")
def api_sourcing_candidates():
    try:
        sm = _get_sourcing()
        cat = (request.args.get("category") or "").strip() or None
        status = (request.args.get("status") or "").strip() or None
        only_qa = request.args.get("qa_passed", "")
        only_qa_flag = only_qa == "1"
        cands = sm["store"].list_candidates(category=cat, review_status=status, only_qa_passed=only_qa_flag, limit=200)
        return jsonify(
            candidates=[_format_sourcing_cand(c) for c in cands],
            store_stats=sm["store"].stats_overview(),
        )
    except Exception as e:
        return jsonify(error=f"{type(e).__name__}: {e}"), 500


@app.get("/api/sourcing/preview/<cid>")
def api_sourcing_preview(cid):
    if not re.fullmatch(r"[0-9A-Za-z_-]{4,32}", cid):
        abort(404)
    sm = _get_sourcing()
    c = sm["store"].get_candidate(cid)
    if not c:
        abort(404)
    raw_pp = c.get("preview_path") or str(sm["cfg"].PREVIEW_DIR / f"{cid}.jpg")
    target = Path(raw_pp).resolve()
    prev_root = sm["cfg"].PREVIEW_DIR.resolve()
    if prev_root not in target.parents or not target.is_file():
        abort(404)
    return send_file(str(target), mimetype="image/jpeg")


@app.get("/api/sourcing/video/<cid>")
def api_sourcing_video(cid):
    if not re.fullmatch(r"[0-9A-Za-z_-]{4,32}", cid):
        abort(404)
    sm = _get_sourcing()
    c = sm["store"].get_candidate(cid)
    if not c or not c.get("local_path"):
        abort(404)
    target = Path(c["local_path"]).resolve()
    mime = _VIDEO_MIME_MAP.get(target.suffix.lower())
    if not target.is_file() or not mime:
        abort(404)
    size = target.stat().st_size
    range_hdr = (request.headers.get("Range") or "").strip()
    if not range_hdr:
        resp = send_file(str(target), mimetype=mime, conditional=True)
        resp.headers["Accept-Ranges"] = "bytes"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_hdr)
    if not m or (not m.group(1) and not m.group(2)):
        return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
    s_raw, e_raw = m.group(1), m.group(2)
    if not s_raw:
        suffix_len = int(e_raw)
        if suffix_len <= 0:
            return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
        start = max(0, size - suffix_len)
        end = size - 1
    else:
        start = int(s_raw)
        end = int(e_raw) if e_raw else size - 1
    if size <= 0 or start >= size:
        return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
    end = min(end, size - 1)
    if end < start:
        return Response(status=416, headers={"Content-Range": f"bytes */{size}"})

    length = end - start + 1

    def _stream():
        rem = length
        with open(target, "rb") as f:
            f.seek(start)
            while rem > 0:
                chunk = f.read(min(65536, rem))
                if not chunk:
                    break
                rem -= len(chunk)
                yield chunk

    headers = {
        "Content-Range": f"bytes {start}-{end}/{size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Cache-Control": "no-store",
    }
    return Response(_stream(), status=206, mimetype=mime, headers=headers)


@app.post("/api/sourcing/candidate/<cid>/decision")
def api_sourcing_candidate_decision(cid):
    sm = _get_sourcing()
    d = request.get_json(silent=True) or {}
    c_old = sm["store"].get_candidate(cid)
    if not c_old:
        return jsonify(error="候选记录不存在"), 404
    try:
        st_val = _parse_time_spec(d["start_time"]) if "start_time" in d else None
        ed_val = _parse_time_spec(d["end_time"]) if "end_time" in d else None
        if st_val is not None and ed_val is not None and ed_val <= st_val:
            raise ValueError("结束时间必须大于开始时间")
        crop_box = None
        clear_crop = False
        if "crop_box" in d:
            raw_cb = d.get("crop_box")
            if raw_cb in (None, "", []):
                clear_crop = True
            else:
                crop_box = list(_parse_box(raw_cb))
    except ValueError as e:
        return jsonify(error=str(e)), 400

    new_status = d.get("review_status")
    if new_status is not None and new_status not in ("pending", "approved", "skipped", "exported"):
        return jsonify(error=f"不支持的状态: {new_status}"), 400

    updated = sm["store"].update_candidate_decision(
        cid,
        review_status=new_status,
        suggested_start=st_val,
        suggested_end=ed_val,
        crop_box=crop_box,
        clear_crop=clear_crop,
        has_watermark=d.get("has_watermark"),
        wm_route=d.get("wm_route"),
        serial_no=int(d["serial_no"]) if d.get("serial_no") else None,
        duration_bucket=d.get("duration_bucket"),
    )
    if new_status == "skipped" and updated:
        sm["store"].mark_seen(
            updated["source_key"],
            updated.get("platform", "bilibili"),
            updated["category"],
            "skipped_human",
            title=updated["title"],
            author_id=updated.get("author_id", ""),
            url=updated["url"],
            phash=updated.get("phash", ""),
            note="人工跳过",
        )

    new_prev = ""
    if updated:
        st_changed = st_val is not None and abs(st_val - float(c_old.get("suggested_start") or 0.0)) > 0.05
        ed_changed = ed_val is not None and abs(ed_val - float(c_old.get("suggested_end") or 0.0)) > 0.05
        lp = updated.get("local_path") or ""
        if lp and os.path.isfile(lp) and (d.get("refresh_preview") or (c_old.get("preview_path") and (st_changed or ed_changed))):
            insp_mod = sm.get("insp")
            if insp_mod is None:
                from sourcing_workflow import inspector as insp_mod
            try:
                new_prev = insp_mod.regenerate_preview_strip(
                    lp,
                    cid,
                    float(updated.get("suggested_start") or 0.0),
                    float(updated.get("suggested_end") or 10.0),
                    updated.get("duration_bucket") or "",
                )
            except Exception:
                traceback.print_exc()

    fmt_cand = _format_sourcing_cand(updated)
    if new_prev and os.path.isfile(new_prev) and not fmt_cand.get("preview_url"):
        fmt_cand["preview_url"] = f"/api/sourcing/preview/{cid}?v={int(os.path.getmtime(new_prev) * 1000)}"
    return jsonify(candidate=fmt_cand, store_stats=sm["store"].stats_overview())


@app.post("/api/sourcing/batch-decision")
def api_sourcing_batch_decision():
    sm = _get_sourcing()
    d = request.get_json(silent=True) or {}
    ids = d.get("ids") or []
    if not isinstance(ids, list) or not ids:
        return jsonify(error="请选择至少一条候选记录"), 400
    new_status = (d.get("review_status") or "").strip()
    if new_status not in ("pending", "approved", "skipped"):
        return jsonify(error=f"不支持的批量状态: {new_status}"), 400
    updated_ids = []
    for raw_id in ids:
        cid = str(raw_id).strip()
        if not cid:
            continue
        upd = sm["store"].update_candidate_decision(cid, review_status=new_status)
        if not upd:
            continue
        updated_ids.append(cid)
        if new_status == "skipped":
            sm["store"].mark_seen(
                upd["source_key"],
                upd.get("platform", "bilibili"),
                upd["category"],
                "skipped_human",
                title=upd.get("title", ""),
                author_id=upd.get("author_id", ""),
                url=upd.get("url", ""),
                phash=upd.get("phash", ""),
                note="批量人工跳过",
            )
    return jsonify(updated_count=len(updated_ids), updated_ids=updated_ids, store_stats=sm["store"].stats_overview())


@app.post("/api/sourcing/cleanup-cache")
def api_sourcing_cleanup_cache():
    try:
        sm = _get_sourcing()
        exp_mod = sm.get("exp")
        if exp_mod is None:
            from sourcing_workflow import exporter as exp_mod
        res = exp_mod.cleanup_cache_files(sm["store"], sm["cfg"].CACHE_DIR)
        return jsonify(ok=True, **res, store_stats=sm["store"].stats_overview())
    except Exception as e:
        traceback.print_exc()
        return jsonify(error=f"{type(e).__name__}: {e}"), 500


@app.post("/api/sourcing/import-local")
def api_sourcing_import_local():
    d = request.get_json(silent=True) or {}
    category = (d.get("category") or "").strip()
    if not category:
        return jsonify(error="请选择目标采集类目"), 400
    raw_path = (d.get("input_path") or "").strip().strip('"')
    if not raw_path or not os.path.exists(raw_path):
        return jsonify(error="本地视频或目录路径不存在"), 400
    bucket = (d.get("bucket") or "auto").strip()
    raw_urls = d.get("source_urls")
    if isinstance(raw_urls, list):
        urls = [str(x).strip() for x in raw_urls if str(x).strip()]
    elif isinstance(raw_urls, str):
        urls = [x.strip() for x in re.split(r"[\r\n,;]+", raw_urls) if x.strip()]
    else:
        urls = None
    raw_xlsx = (d.get("xlsx") or "").strip().strip('"') or None
    collector = (d.get("collector") or "").strip() or None

    jid = uuid.uuid4().hex[:12]
    with _lock:
        JOBS[jid] = {
            "id": jid,
            "kind": "sourcing_import",
            "stage": "queued",
            "pct": 0.0,
            "msg": f"准备导入本地/外部视频体检 [{category}]…",
            "logs": [],
            "files": [],
            "qa_items": [],
            "route": bucket,
            "title": f"{category} (本地/外部导入)",
            "raw": None,
            "error": None,
            "t0": time.time(),
        }

    def worker():
        try:
            sm = _get_sourcing()
            jset(jid, "sourcing_import", 6, f"正在扫面并体检本地/抖快视频: {os.path.basename(raw_path) or raw_path}")

            def on_prog(msg, cur, tot):
                pct = 8.0 + 88.0 * (cur / max(tot, 1))
                jset(jid, "sourcing_import", pct, msg)

            res = sm["pipe"].ingest_local_videos_for_sourcing(
                category=category,
                input_path=raw_path,
                target_bucket=bucket,
                source_urls=urls or None,
                xlsx_path=raw_xlsx or sm["cfg"].DEFAULT_MASTER_XLSX,
                store=sm["store"],
                progress_cb=on_prog,
                collector=collector,
            )
            with _lock:
                JOBS[jid]["sourcing_result"] = {
                    "category": res["category"],
                    "target_bucket": res["target_bucket"],
                    "imported_total": res["imported_total"],
                    "skipped_dups": res["skipped_dups"],
                    "passed_count": res["passed_count"],
                    "rejected_count": res["rejected_count"],
                }
            jset(
                jid,
                "done",
                100,
                (
                    f"导入体检完成：扫描 {res['imported_total']} 条（查重跳过 {res['skipped_dups']}），"
                    f"过检推荐 {res['passed_count']} 条，淘汰 {res['rejected_count']} 条"
                ),
            )
        except Exception as e:
            traceback.print_exc()
            with _lock:
                JOBS[jid]["error"] = f"{type(e).__name__}: {e}"
            jset(jid, "error", None, f"失败：{e}")

    threading.Thread(target=worker, daemon=True).start()
    return jsonify(job=jid)


@app.post("/api/sourcing/search")
def api_sourcing_search():
    d = request.get_json(silent=True) or {}
    category = (d.get("category") or "").strip()
    if not category:
        return jsonify(error="请选择目标采集类目"), 400
    bucket = (d.get("bucket") or "auto").strip()
    count = max(1, min(15, int(d.get("count") or 4)))
    raw_kw = d.get("keywords")
    if isinstance(raw_kw, list):
        kws = [str(x).strip() for x in raw_kw if str(x).strip()]
    elif isinstance(raw_kw, str):
        kws = [x.strip() for x in re.split(r"[,，\n;]+", raw_kw) if x.strip()]
    else:
        kws = None
    raw_xlsx = (d.get("xlsx") or "").strip().strip('"') or None
    collector = (d.get("collector") or "").strip() or None

    jid = uuid.uuid4().hex[:12]
    with _lock:
        JOBS[jid] = {
            "id": jid,
            "kind": "sourcing_search",
            "stage": "queued",
            "pct": 0.0,
            "msg": f"准备检索 [{category}]…",
            "logs": [],
            "files": [],
            "qa_items": [],
            "route": bucket,
            "title": category,
            "raw": None,
            "error": None,
            "t0": time.time(),
        }

    def worker():
        try:
            sm = _get_sourcing()
            jset(jid, "sourcing_search", 5, f"同步查重库并检索 B站候选: {category}")

            def on_prog(msg, cur, tot):
                pct = 8.0 + 88.0 * (cur / max(tot, 1))
                jset(jid, "sourcing_search", pct, msg)

            res = sm["pipe"].run_batch_search_and_inspect(
                category=category,
                target_bucket=bucket,
                keywords=kws or None,
                count=count,
                xlsx_path=raw_xlsx or sm["cfg"].DEFAULT_MASTER_XLSX,
                store=sm["store"],
                progress_cb=on_prog,
                collector=collector,
            )
            with _lock:
                JOBS[jid]["sourcing_result"] = {
                    "category": res["category"],
                    "target_bucket": res["target_bucket"],
                    "downloaded": res["downloaded"],
                    "passed_count": res["passed_count"],
                    "rejected_count": res["rejected_count"],
                }
            jset(
                jid,
                "done",
                100,
                f"本轮完成：下载 {res['downloaded']} 条，过检推荐 {res['passed_count']} 条，自动淘汰 {res['rejected_count']} 条",
            )
        except Exception as e:
            traceback.print_exc()
            with _lock:
                JOBS[jid]["error"] = f"{type(e).__name__}: {e}"
            jset(jid, "error", None, f"失败：{e}")

    threading.Thread(target=worker, daemon=True).start()
    return jsonify(job=jid)


@app.post("/api/sourcing/export")
def api_sourcing_export():
    d = request.get_json(silent=True) or {}
    cids = d.get("candidate_ids")
    cat = (d.get("category") or "").strip() or None
    crf = int(d.get("crf") or 15)
    raw_xlsx = (d.get("xlsx") or "").strip().strip('"') or None
    collector = (d.get("collector") or "").strip() or None

    jid = uuid.uuid4().hex[:12]
    with _lock:
        JOBS[jid] = {
            "id": jid,
            "kind": "sourcing_export",
            "stage": "queued",
            "pct": 0.0,
            "msg": "排队批量导出切片…",
            "logs": [],
            "files": [],
            "qa_items": [],
            "route": "sourcing_export",
            "title": cat or "批量寻源切片",
            "raw": None,
            "error": None,
            "t0": time.time(),
        }

    def worker():
        try:
            sm = _get_sourcing()
            jset(jid, "sourcing_export", 12, "正在按规范命名与时长裁剪导出…")
            res = sm["pipe"].export_by_ids_or_approved(
                candidate_ids=cids,
                category=cat,
                xlsx_path=raw_xlsx or sm["cfg"].DEFAULT_MASTER_XLSX,
                store=sm["store"],
                crf=crf,
                collector=collector,
            )
            out_files = []
            if res.get("backfill_xlsx") and os.path.isfile(res["backfill_xlsx"]):
                out_files.append(res["backfill_xlsx"])
            if res.get("ledger_xlsx") and os.path.isfile(res["ledger_xlsx"]):
                out_files.append(res["ledger_xlsx"])
            for item in res.get("exported") or []:
                ep = item.get("export_path")
                if ep and os.path.isfile(ep):
                    out_files.append(ep)
            with _lock:
                JOBS[jid]["files"] = out_files
                JOBS[jid]["sourcing_export"] = {
                    "exported_count": res["exported_count"],
                    "errors": res["errors"],
                    "ledger_xlsx": res.get("ledger_xlsx", ""),
                    "backfill_xlsx": res.get("backfill_xlsx", ""),
                }
            if res["exported_count"] == 0 and res["errors"]:
                raise RuntimeError(res["errors"][0]["error"])
            bf_msg = f" + 回填表 {os.path.basename(res['backfill_xlsx'])}" if res.get("backfill_xlsx") else ""
            jset(
                jid,
                "done",
                100,
                f"批量导出完成：成功 {res['exported_count']} 条，已更新台账 export_ledger.xlsx{bf_msg}",
            )
        except Exception as e:
            traceback.print_exc()
            with _lock:
                JOBS[jid]["error"] = f"{type(e).__name__}: {e}"
            jset(jid, "error", None, f"失败：{e}")

    threading.Thread(target=worker, daemon=True).start()
    return jsonify(job=jid)


@app.post("/api/sourcing/open-exports")
def api_sourcing_open_exports():
    sm = _get_sourcing()
    out_dir = sm["cfg"].OUTPUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.Popen(["explorer", str(out_dir)])
    return jsonify(ok=True, path=str(out_dir))


# ─────────────────────────── 状态查询与文件/质检图下载 ───────────────────────────
@app.get("/api/job/<jid>")
def api_job(jid):
    with _lock:
        j = JOBS.get(jid)
        if not j:
            return jsonify(error="任务不存在"), 404
        out = {k: v for k, v in j.items() if k != "files"}
        files_snap = list(j["files"])
    out["files"] = [{"name": os.path.basename(p),
                     "size": os.path.getsize(p) if os.path.exists(p) else 0,
                     "url": f"/api/file/{jid}/{i}"}
                    for i, p in enumerate(files_snap)]
    out["elapsed"] = int(time.time() - out["t0"])
    return jsonify(out)


@app.get("/api/file/<jid>/<int:idx>")
def api_file(jid, idx):
    with _lock:
        j = JOBS.get(jid)
        if not j or idx >= len(j["files"]):
            abort(404)
        p = j["files"][idx]
    if not os.path.exists(p):
        abort(404)
    return send_file(p, as_attachment=True, download_name=os.path.basename(p))


@app.get("/api/qa-image")
def api_qa_image():
    raw = (request.args.get("path") or "").strip()
    if not raw:
        abort(400)
    target = Path(raw).resolve()
    if target.suffix.lower() not in (".png", ".jpg", ".jpeg") or not target.is_file():
        abort(404)
    allowed_roots = (wm_bridge.get_runs_root(), Path(OUTDIR).resolve())
    if not any(root in target.parents for root in allowed_roots):
        abort(403)
    return send_file(str(target))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8848)
    a = ap.parse_args()
    print(f"  → http://{a.host}:{a.port}", flush=True)
    app.run(host=a.host, port=a.port, threaded=True, debug=False)
