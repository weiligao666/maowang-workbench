#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bili_auth.py —— B站页面内登录辅助（官方 Web 扫码登录 + 多格式 Cookie/cURL 解析与校验）
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shlex
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

import qrcode
import requests

import bili_dl as core

QR_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
QR_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
SPI_URL = f"{core.API}/x/frontend/finger/spi"
NAV_URL = f"{core.API}/x/web-interface/nav"

_COOKIE_ATTRS = frozenset({
    "path", "domain", "expires", "max-age", "httponly", "secure",
    "samesite", "priority", "partitioned",
})
_QR_TTL_CLEANUP_SEC = 600.0

_qr_lock = threading.Lock()
_qr_sessions: dict[str, dict] = {}


def read_cookie_file(cookie_file: str | Path) -> str | None:
    try:
        txt = Path(cookie_file).read_text(encoding="utf-8").strip()
        return txt or None
    except OSError:
        return None


def write_cookie_atomic(cookie_file: str | Path, content: str) -> None:
    dst = Path(cookie_file)
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".cookie_", suffix=".tmp", dir=str(dst.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.replace(tmp_name, dst)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def parse_cookie_pairs(cookie_str: str) -> dict[str, str]:
    """Parse 'k=v; k2=v2' into an ordered dict while skipping Set-Cookie attributes."""
    pairs: dict[str, str] = {}
    for chunk in cookie_str.split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        k, _, v = part.partition("=")
        k = k.strip()
        v = v.strip()
        if not k or any(ch in k for ch in ("\r", "\n", " ", "\t")):
            continue
        if k.lower() in _COOKIE_ATTRS:
            continue
        pairs[k] = v
    return pairs


def format_cookie_pairs(pairs: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in pairs.items() if k and v is not None)


def _extract_from_json(text: str) -> dict[str, str] | None:
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return None

    if isinstance(obj, dict) and isinstance(obj.get("cookies"), list):
        obj = obj["cookies"]

    pairs: dict[str, str] = {}
    if isinstance(obj, list):
        rows = [item for item in obj if isinstance(item, dict) and "name" in item and "value" in item]
        bili_rows = [
            item for item in rows
            if "bilibili" in str(item.get("domain", "")).lower()
            or "biligame" in str(item.get("domain", "")).lower()
        ]
        for item in (bili_rows or rows):
            name = str(item["name"]).strip()
            val = str(item["value"]).strip()
            if name:
                pairs[name] = val
        return pairs or None

    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (str, int, float)):
                pairs[str(k).strip()] = str(v).strip()
        return pairs or None
    return None


def _extract_from_netscape(text: str) -> dict[str, str] | None:
    rows: list[tuple[str, str, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) >= 7:
            rows.append((cols[0].strip(), cols[5].strip(), cols[6].strip()))
    if not rows:
        return None
    bili_rows = [
        r for r in rows
        if "bilibili" in r[0].lower() or "biligame" in r[0].lower()
    ]
    pairs: dict[str, str] = {}
    for _, name, val in (bili_rows or rows):
        if name:
            pairs[name] = val
    return pairs or None


def _extract_from_curl(text: str) -> str | None:
    # Join Windows cmd (`^`) and POSIX (`\`) line continuations
    joined = re.sub(r"\^\r?\n\s*", " ", text)
    joined = re.sub(r"\\\r?\n\s*", " ", joined)
    # Unescape Windows CMD `Copy as cURL (cmd)` escapes such as `^"`, `^&`, `^\^"`, `^^`
    if '^"' in joined or "^&" in joined or "^|" in joined:
        joined = re.sub(r"\^(.)", r"\1", joined)
    # Normalize bash ANSI-C $'...' cookie arguments (e.g. Chrome `Copy as cURL (bash)`)
    joined = re.sub(r"(?<=[\s=])\$\'", "'", joined)

    cookies_found: list[str] = []
    try:
        tokens = shlex.split(joined, posix=True)
    except ValueError:
        tokens = []

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-b", "--cookie") and i + 1 < len(tokens):
            cookies_found.append(tokens[i + 1])
            i += 2
            continue
        if tok.startswith("--cookie="):
            cookies_found.append(tok[len("--cookie="):])
            i += 1
            continue
        if tok.startswith("-b") and len(tok) > 2:
            cookies_found.append(tok[2:])
            i += 1
            continue
        if tok in ("-H", "--header") and i + 1 < len(tokens):
            hdr = tokens[i + 1]
            m = re.match(r"^\s*cookie\s*:\s*(.+)$", hdr, re.I)
            if m:
                cookies_found.append(m.group(1).strip())
            i += 2
            continue
        i += 1

    if not cookies_found:
        for pat in (
            r"(?:^|\s)(?:-b|--cookie)\s+(['\"])(.*?)\1",
            r"(?:-H|--header)\s+(['\"])\s*cookie\s*:\s*(.*?)\1",
        ):
            for m in re.finditer(pat, joined, re.I | re.S):
                cookies_found.append(m.group(2).strip())

    if not cookies_found:
        return None
    return "; ".join(c for c in cookies_found if c)


def parse_cookie_input(raw_text: str) -> str:
    """
    Parse user-pasted Cookie header, cURL (cmd/bash), HTTP Request Headers,
    Netscape cookies.txt, or Cookie-Editor JSON into a normalized 'k=v; ...' string.
    """
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("请输入 Cookie、cURL 或 cookies.txt 内容")

    pairs: dict[str, str] | None = None

    # 1. JSON array / object
    if text.startswith("[") or text.startswith("{"):
        pairs = _extract_from_json(text)

    # 2. Netscape cookies.txt
    if pairs is None and "\t" in text:
        pairs = _extract_from_netscape(text)

    # 3. cURL (cmd / bash)
    raw_cookie: str | None = None
    if pairs is None and re.match(r"^\s*curl(?:\.exe)?\b", text, re.I):
        raw_cookie = _extract_from_curl(text)
        if not raw_cookie:
            raise ValueError("已识别为 cURL 命令，但未找到 `-b`、`--cookie` 或 `Cookie:` 请求头")

    # 4. Multi-line HTTP headers block
    if pairs is None and raw_cookie is None and ("\n" in text or "\r" in text):
        m = re.search(r"(?im)^\s*cookie\s*:\s*(.+)$", text)
        if m:
            raw_cookie = m.group(1).strip()
        else:
            set_cookies = re.findall(r"(?im)^\s*set-cookie\s*:\s*(.+)$", text)
            if set_cookies:
                raw_cookie = "; ".join(line.split(";", 1)[0].strip() for line in set_cookies)

    # 5. Plain Cookie string (optionally prefixed with `Cookie:` or wrapped in quotes)
    if pairs is None:
        s = raw_cookie if raw_cookie is not None else text
        s = re.sub(r"^\s*cookie\s*:\s*", "", s, flags=re.I).strip()
        if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
            s = s[1:-1].strip()
        if "\n" in s or "\r" in s:
            lines = [ln.strip().rstrip(";") for ln in s.splitlines() if ln.strip()]
            s = "; ".join(lines) if all("=" in ln for ln in lines) else "".join(lines)
        pairs = parse_cookie_pairs(s)

    if not pairs:
        raise ValueError("未能解析出有效的 Cookie 键值对，请检查粘贴格式")
    if not pairs.get("SESSDATA"):
        raise ValueError("未检测到有效的 SESSDATA 字段，请确认复制了登录态完整 Cookie 或 cURL")

    return format_cookie_pairs(pairs)


def _fetch_buvid_into_pairs(s: requests.Session, pairs: dict[str, str]) -> None:
    """Best-effort fetch of buvid3/buvid4 via official finger/spi endpoint."""
    if pairs.get("buvid3") and pairs.get("buvid4"):
        return
    try:
        r = s.get(SPI_URL, timeout=6).json()
        data = r.get("data") or {}
        if data.get("b_3") and not pairs.get("buvid3"):
            pairs["buvid3"] = str(data["b_3"])
        if data.get("b_4") and not pairs.get("buvid4"):
            pairs["buvid4"] = str(data["b_4"])
    except Exception:
        pass


def verify_and_enrich_cookie(cookie_str: str, timeout: int = 10) -> tuple[str, dict]:
    """Verify cookie against Bilibili /x/web-interface/nav and return enriched cookie + account info."""
    pairs = parse_cookie_pairs(cookie_str)
    s = core.new_session(format_cookie_pairs(pairs))
    _fetch_buvid_into_pairs(s, pairs)
    final_cookie = format_cookie_pairs(pairs)
    s.headers["Cookie"] = final_cookie

    r = s.get(NAV_URL, timeout=timeout).json()
    d = r.get("data") or {}
    if not d.get("isLogin"):
        raise PermissionError("该 Cookie 未登录或已过期（B站返回未登录），请重新获取后再试")

    info = {
        "login": True,
        "mid": d.get("mid"),
        "uname": d.get("uname") or "",
        "vip": d.get("vipStatus"),
        "vip_label": (d.get("vip_label") or {}).get("text") or "",
        "cookie_keys_count": len(pairs),
    }
    return final_cookie, info


def _render_qr_data_url(url: str) -> str:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#111111", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _cleanup_expired_qr_locked(now: float) -> None:
    stale = [k for k, v in _qr_sessions.items() if now - v.get("created_at", 0.0) > _QR_TTL_CLEANUP_SEC]
    for k in stale:
        _qr_sessions.pop(k, None)


def qr_generate(timeout: int = 10) -> dict:
    """Create a Bilibili Web QR login session and return PNG data URL + qrcode_key."""
    s = core.new_session()
    res = s.get(QR_GENERATE_URL, timeout=timeout).json()
    if res.get("code") != 0:
        raise RuntimeError(f"获取登录二维码失败: code={res.get('code')} msg={res.get('message')}")
    data = res.get("data") or {}
    qr_url = data.get("url") or ""
    qrcode_key = data.get("qrcode_key") or ""
    if not qr_url or not qrcode_key:
        raise RuntimeError("B站二维码接口未返回有效 url 或 qrcode_key")

    qr_data_url = _render_qr_data_url(qr_url)
    now = time.time()
    with _qr_lock:
        _cleanup_expired_qr_locked(now)
        _qr_sessions[qrcode_key] = {
            "session": s,
            "url": qr_url,
            "created_at": now,
            "lock": threading.Lock(),
            "done_result": None,
        }

    return {
        "qrcode_key": qrcode_key,
        "url": qr_url,
        "qr_data_url": qr_data_url,
        "expires_in": 180,
    }


def _extract_qr_cookies(s: requests.Session, cross_url: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for c in s.cookies:
        if c.name and c.value:
            pairs[c.name] = c.value
    if cross_url:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(cross_url).query)
        for key in ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid"):
            if not pairs.get(key) and qs.get(key):
                pairs[key] = qs[key][0]
    return pairs


def qr_poll(qrcode_key: str, cookie_file: str | Path, timeout: int = 10) -> dict:
    """Poll Bilibili Web QR login state; on success verify, save cookie_v.txt, and return status."""
    key = (qrcode_key or "").strip()
    if not key:
        raise ValueError("缺少 qrcode_key")

    with _qr_lock:
        entry = _qr_sessions.get(key)
    if entry is None:
        entry = {
            "session": core.new_session(),
            "created_at": time.time(),
            "lock": threading.Lock(),
            "done_result": None,
        }

    with entry["lock"]:
        if entry.get("done_result") is not None:
            return dict(entry["done_result"])

        s: requests.Session = entry["session"]
        res = s.get(QR_POLL_URL, params={"qrcode_key": key}, timeout=timeout).json()
        if res.get("code") != 0:
            return {
                "status": "error",
                "code": res.get("code"),
                "message": res.get("message") or "二维码轮询失败",
            }

        data = res.get("data") or {}
        code = data.get("code")

        if code == 86101:
            return {"status": "unscanned", "code": 86101, "message": "请使用手机 B 站 App 扫一扫"}
        if code == 86090:
            return {"status": "scanned", "code": 86090, "message": "已扫码，请在手机上点击「确认登录」"}
        if code == 86038:
            expired = {"status": "expired", "code": 86038, "message": "二维码已过期，请点击刷新"}
            entry["done_result"] = expired
            return dict(expired)
        if code != 0:
            return {
                "status": "error",
                "code": code,
                "message": data.get("message") or f"登录状态异常 (code={code})",
            }

        pairs = _extract_qr_cookies(s, data.get("url") or "")
        if not pairs.get("SESSDATA"):
            raise RuntimeError("扫码已确认，但未收到 SESSDATA 登录凭证")

        final_cookie, info = verify_and_enrich_cookie(format_cookie_pairs(pairs), timeout=timeout)
        write_cookie_atomic(cookie_file, final_cookie)
        success = {
            "status": "success",
            "code": 0,
            "message": f"登录成功：{info['uname']}",
            **info,
        }
        entry["done_result"] = success
        return dict(success)
