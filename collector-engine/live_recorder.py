#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
live_recorder.py — 魔王工作台 · 100% 原创开源直播监控与无损录制引擎

支持第一、二梯队平台 + 任意直链直播流：
  • 第一梯队：B站直播、抖音直播、斗鱼、虎牙、TikTok、YouTube、Twitch
  • 第二梯队：快手直播、小红书、淘宝直播（配合本地浏览器 Cookie 或 cookies.txt）
  • 通用直链：任意 .m3u8 / .flv / rtmp:// / rtmps:// 直播流地址

特性：
  • 后台定时轮询检测开播状态，开播自动拉起 ffmpeg -c copy 无损录制（几乎 0 CPU 占用）
  • 支持按时长自动分段切片（防断电/断流毁档）与录完自动无损封装 MP4
  • 房间清单持久化到 studio-data/live_rooms.json，绝不泄露 Cookie
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable

import requests

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SAFE_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def _safe_name(s: str, max_len: int = 48) -> str:
    clean = SAFE_RE.sub("_", (s or "").strip()).strip(" .")
    return (clean or "live")[:max_len]


def detect_live_platform(url: str) -> str:
    u = (url or "").strip().lower()
    if u.startswith(("rtmp://", "rtmps://")) or ".m3u8" in u or ".flv" in u:
        return "直链流"
    if "live.bilibili.com" in u or "bilibili.com" in u or "b23.tv" in u:
        return "B站"
    if "live.douyin.com" in u or "douyin.com" in u or "iesdouyin.com" in u:
        return "抖音"
    if "huya.com" in u:
        return "虎牙"
    if "douyu.com" in u:
        return "斗鱼"
    if "kuaishou.com" in u or "kwai.com" in u:
        return "快手"
    if "xiaohongshu.com" in u or "xhslink.com" in u:
        return "小红书"
    if "taobao.com" in u or "tb.cn" in u:
        return "淘宝"
    if "tiktok.com" in u:
        return "TikTok"
    if "youtube.com" in u or "youtu.be" in u:
        return "YouTube"
    if "twitch.tv" in u:
        return "Twitch"
    return "通用直播"


def _referer_for_platform(platform: str, url: str) -> str:
    mapping = {
        "B站": "https://live.bilibili.com/",
        "抖音": "https://live.douyin.com/",
        "虎牙": "https://www.huya.com/",
        "斗鱼": "https://www.douyu.com/",
        "快手": "https://live.kuaishou.com/",
        "小红书": "https://www.xiaohongshu.com/",
        "淘宝": "https://tbzb.taobao.com/",
        "TikTok": "https://www.tiktok.com/",
    }
    return mapping.get(platform, url if url.startswith("http") else "")


def _load_netscape_cookies_for_domain(cookies_file: pathlib.Path, domain_keyword: str) -> str:
    """Extract Cookie header string matching domain_keyword from local Netscape cookies.txt."""
    if not cookies_file.is_file():
        return ""
    pairs = []
    try:
        for line in cookies_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                dom, name, val = parts[0].lower(), parts[5], parts[6]
                if not domain_keyword or domain_keyword in dom:
                    pairs.append(f"{name}={val}")
            elif "=" in line and not line.startswith("http"):
                # Allow raw Cookie header pasted directly
                return line
    except Exception:
        return ""
    return "; ".join(pairs)


def _probe_bilibili(url: str, cookies_file: pathlib.Path, quality: str) -> dict[str, Any]:
    m = re.search(r"live\.bilibili\.com/(?:h5/|blanc/)?(\d+)", url)
    if not m:
        # Resolve b23.tv short link if needed
        r = requests.get(url, headers={"User-Agent": USER_AGENT}, allow_redirects=True, timeout=12)
        m = re.search(r"live\.bilibili\.com/(?:h5/|blanc/)?(\d+)", r.url)
    if not m:
        return {"is_live": False, "error": "无法从链接中识别 B 站直播房间号"}
    short_id = m.group(1)
    headers = {"User-Agent": USER_AGENT, "Referer": "https://live.bilibili.com/"}
    ck = _load_netscape_cookies_for_domain(cookies_file, "bilibili.com")
    if ck:
        headers["Cookie"] = ck

    info_r = requests.get(
        f"https://api.live.bilibili.com/room/v1/Room/get_info?room_id={short_id}",
        headers=headers, timeout=12,
    ).json()
    if info_r.get("code") != 0:
        return {"is_live": False, "error": info_r.get("message") or "获取 B 站房间信息失败"}
    data = info_r.get("data") or {}
    real_id = data.get("room_id") or short_id
    title = (data.get("title") or "").strip()
    live_status = int(data.get("live_status") or 0)
    uid = data.get("uid")
    anchor = ""
    if uid:
        try:
            u_r = requests.get(
                f"https://api.live.bilibili.com/live_user/v1/Master/info?uid={uid}",
                headers=headers, timeout=8,
            ).json()
            anchor = ((u_r.get("data") or {}).get("info") or {}).get("uname") or ""
        except Exception:
            pass

    if live_status != 1:
        return {"is_live": False, "title": title, "anchor": anchor, "room_id": str(real_id), "note": "当前未开播"}

    qn_map = {"best": 10000, "1080p": 400, "720p": 150}
    qn = qn_map.get(quality, 10000)
    play_r = requests.get(
        "https://api.live.bilibili.com/xlive/web-room/v2/index/getRoomPlayInfo",
        params={
            "room_id": real_id,
            "protocol": "0,1",
            "format": "0,1,2",
            "codec": "0,1",
            "qn": qn,
            "platform": "web",
            "ptype": 8,
        },
        headers=headers, timeout=12,
    ).json()

    stream_url = ""
    playurl = ((play_r.get("data") or {}).get("playurl_info") or {}).get("playurl") or {}
    streams = playurl.get("stream") or []
    # Prefer HLS-TS -> HTTP-FLV -> HLS-fMP4 for maximum ffmpeg -c copy compatibility
    for pref_proto, pref_fmt in (("http_hls", "ts"), ("http_stream", "flv"), ("http_hls", "fmp4"), ("http_hls", ""), ("http_stream", "")):
        for st in streams:
            if st.get("protocol_name") != pref_proto:
                continue
            for fmt in (st.get("format") or []):
                if pref_fmt and fmt.get("format_name") != pref_fmt:
                    continue
                for cdc in (fmt.get("codec") or []):
                    base = cdc.get("base_url") or ""
                    infos = cdc.get("url_info") or []
                    if base and infos:
                        u0 = infos[0]
                        stream_url = f"{u0.get('host', '')}{base}{u0.get('extra', '')}"
                        break
                if stream_url:
                    break
            if stream_url:
                break
        if stream_url:
            break

    if not stream_url:
        return {"is_live": True, "title": title, "anchor": anchor, "error": "已开播但未提取到可用直播流"}
    return {
        "is_live": True,
        "title": title,
        "anchor": anchor,
        "room_id": str(real_id),
        "stream_url": stream_url,
        "headers": {"Referer": "https://live.bilibili.com/", "User-Agent": USER_AGENT},
    }


def _probe_douyin(url: str, cookies_file: pathlib.Path, quality: str) -> dict[str, Any]:
    target = url
    if "v.douyin.com" in url.lower():
        r = requests.get(url, headers={"User-Agent": USER_AGENT}, allow_redirects=True, timeout=12)
        target = r.url
    m = re.search(r"live\.douyin\.com/(\d+)", target)
    if not m:
        return {"is_live": False, "fallback_ytdlp": True, "error": "未匹配到抖音 web_rid，将尝试 yt-dlp"}
    web_rid = m.group(1)
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": "https://live.douyin.com/",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    ck = _load_netscape_cookies_for_domain(cookies_file, "douyin.com")
    if ck:
        headers["Cookie"] = ck
    else:
        # Anonymous ttwid cookie helps Douyin web enter API answer cleanly
        headers["Cookie"] = "__ac_nonce=066000000000000000001"

    try:
        resp = requests.get(
            "https://live.douyin.com/webcast/room/web/enter/",
            params={
                "aid": "6383",
                "app_name": "douyin_web",
                "live_id": "1",
                "device_platform": "web",
                "language": "zh-CN",
                "enter_from": "web_live",
                "cookie_enabled": "true",
                "web_rid": web_rid,
            },
            headers=headers, timeout=12,
        )
        if resp.status_code != 200 or not resp.text.strip().startswith("{"):
            return {"is_live": False, "fallback_ytdlp": True, "error": "抖音接口需有效 Cookie，转用 yt-dlp 探测"}
        j = resp.json()
        data = j.get("data") or {}
        room_list = data.get("data") or []
        user_info = data.get("user") or {}
        anchor = (user_info.get("nickname") or "").strip()
        if not room_list:
            return {"is_live": False, "anchor": anchor, "note": "当前未开播（或需配置抖音 Cookie）", "fallback_ytdlp": True}
        room = room_list[0]
        status = int(room.get("status") or 0)
        title = (room.get("title") or "").strip()
        if status != 2:
            return {"is_live": False, "title": title, "anchor": anchor, "note": "当前未开播"}

        surl_obj = room.get("stream_url") or {}
        hls_map = surl_obj.get("hls_pull_url_map") or {}
        flv_map = surl_obj.get("flv_pull_url") or {}
        order = ["FULL_HD1", "HD1", "SD1", "SD2"] if quality != "720p" else ["HD1", "SD1", "FULL_HD1"]
        stream_url = ""
        for k in order:
            if flv_map.get(k):
                stream_url = flv_map[k]
                break
            if hls_map.get(k):
                stream_url = hls_map[k]
                break
        if not stream_url:
            stream_url = surl_obj.get("hls_pull_url") or ""
        if not stream_url:
            return {"is_live": True, "title": title, "anchor": anchor, "fallback_ytdlp": True}
        return {
            "is_live": True,
            "title": title,
            "anchor": anchor,
            "room_id": web_rid,
            "stream_url": stream_url,
            "headers": {"Referer": "https://live.douyin.com/", "User-Agent": USER_AGENT},
        }
    except Exception as exc:
        return {"is_live": False, "fallback_ytdlp": True, "error": str(exc)[:160]}


def _probe_douyu_status(url: str) -> dict[str, Any]:
    m = re.search(r"douyu\.com/(?:topic/[^?]+\?rid=)?(\d+)", url)
    if not m:
        return {"fallback_ytdlp": True}
    rid = m.group(1)
    try:
        j = requests.get(f"https://open.douyucdn.cn/api/RoomApi/room/{rid}", headers={"User-Agent": USER_AGENT}, timeout=10).json()
        if j.get("error") == 0 and isinstance(j.get("data"), dict):
            d = j["data"]
            is_live = str(d.get("room_status")) == "1"
            return {
                "is_live": is_live,
                "title": (d.get("room_name") or "").strip(),
                "anchor": (d.get("owner_name") or "").strip(),
                "room_id": rid,
                "fallback_ytdlp": is_live,  # If live, fetch actual playable stream URL via yt-dlp!
                "note": "" if is_live else "当前未开播",
            }
    except Exception:
        pass
    return {"fallback_ytdlp": True}


class LiveRecorderManager:
    def __init__(
        self,
        get_config_dir: Callable[[], pathlib.Path],
        get_downloads_dir: Callable[[], pathlib.Path],
        get_cookies_file: Callable[[], pathlib.Path],
        load_collector_settings: Callable[[], dict[str, Any]],
        build_ytdlp_base_cmd: Callable[[dict[str, Any]], list[str]],
        resolve_bin: Callable[[tuple[str, ...], str], str],
    ) -> None:
        self._get_config_dir = get_config_dir
        self._get_downloads_dir = get_downloads_dir
        self._get_cookies_file = get_cookies_file
        self._load_collector_settings = load_collector_settings
        self._build_ytdlp_base_cmd = build_ytdlp_base_cmd
        self._resolve_bin = resolve_bin

        self._lock = threading.Lock()
        self._rooms: list[dict[str, Any]] = []
        self._procs: dict[str, dict[str, Any]] = {}  # room_id -> {proc, file_path, started_at, is_segment, out_dir, stem}
        self._logs: list[str] = []
        self._monitor_enabled = False
        self._poll_interval = 45
        self._segment_minutes = 60
        self._auto_remux_mp4 = True
        self._quality = "best"
        self._stop_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None

        self._load_state()
        self._start_monitor_thread()

    def _state_file(self) -> pathlib.Path:
        return self._get_config_dir() / "live_rooms.json"

    def _log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        with self._lock:
            self._logs.append(line)
            if len(self._logs) > 300:
                self._logs = self._logs[-300:]

    def _load_state(self) -> None:
        p = self._state_file()
        if not p.is_file():
            return
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._poll_interval = max(15, min(300, int(raw.get("poll_interval") or 45)))
                self._segment_minutes = max(0, min(240, int(raw.get("segment_minutes", 60))))
                self._auto_remux_mp4 = bool(raw.get("auto_remux_mp4", True))
                self._quality = raw.get("quality") or "best"
                self._monitor_enabled = bool(raw.get("monitor_enabled", False))
                rooms = raw.get("rooms") or []
                if isinstance(rooms, list):
                    for r in rooms:
                        if isinstance(r, dict) and r.get("url"):
                            r.setdefault("id", uuid.uuid4().hex[:8])
                            r.setdefault("platform", detect_live_platform(r["url"]))
                            r.setdefault("enabled", True)
                            r["status"] = "idle"
                            r["status_text"] = "等待巡检"
                            self._rooms.append(r)
        except Exception:
            pass

    def _save_state(self) -> None:
        with self._lock:
            serial_rooms = []
            for r in self._rooms:
                serial_rooms.append({
                    "id": r["id"],
                    "url": r["url"],
                    "remark": r.get("remark") or "",
                    "platform": r.get("platform") or detect_live_platform(r["url"]),
                    "anchor": r.get("anchor") or "",
                    "title": r.get("title") or "",
                    "enabled": bool(r.get("enabled", True)),
                    "last_file": r.get("last_file") or "",
                })
            payload = {
                "monitor_enabled": self._monitor_enabled,
                "poll_interval": self._poll_interval,
                "segment_minutes": self._segment_minutes,
                "auto_remux_mp4": self._auto_remux_mp4,
                "quality": self._quality,
                "rooms": serial_rooms,
            }
        try:
            self._state_file().write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _start_monitor_thread(self) -> None:
        if self._monitor_thread and self._monitor_thread.is_alive():
            return
        self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._monitor_thread.start()

    def _monitor_loop(self) -> None:
        last_scan = 0.0
        while not self._stop_event.is_set():
            # Clean up any exited ffmpeg recording processes
            self._reap_finished_recordings()

            now = time.time()
            with self._lock:
                enabled = self._monitor_enabled
                interval = self._poll_interval
                candidates = [
                    r["id"] for r in self._rooms
                    if r.get("enabled", True) and r["id"] not in self._procs
                ]

            if enabled and candidates and (now - last_scan >= interval):
                last_scan = now
                for rid in candidates:
                    if self._stop_event.is_set():
                        break
                    with self._lock:
                        if not self._monitor_enabled:
                            break
                    try:
                        self.probe_and_optionally_record(rid, auto_record=True)
                    except Exception as exc:
                        self._log(f"巡检异常 ({rid}): {exc}")
                    time.sleep(1.2)
            time.sleep(1.5)

    def _reap_finished_recordings(self) -> None:
        finished: list[tuple[str, dict[str, Any], int]] = []
        with self._lock:
            for rid, rec in list(self._procs.items()):
                proc = rec["proc"]
                rc = proc.poll()
                if rc is not None:
                    finished.append((rid, rec, rc))
                    del self._procs[rid]

        for rid, rec, rc in finished:
            final_file = self._finalize_recorded_files(rec)
            elapsed = int(time.time() - rec["started_at"])
            err_tail = " | ".join(rec.get("stderr_tail") or [])[-140:]
            with self._lock:
                room = self._find_room_nolock(rid)
                if room:
                    if final_file:
                        room["status"] = "offline"
                        room["status_text"] = f"录制结束 (共 {elapsed}s)"
                        room["last_file"] = final_file
                    else:
                        room["status"] = "error" if rc != 0 else "offline"
                        room["status_text"] = f"录制中断 ({err_tail[:36]})" if err_tail else f"录制结束 (无输出, exit={rc})"
            self._save_state()
            suffix = pathlib.Path(final_file).name if final_file else (f"无输出 ({err_tail})" if err_tail else "无输出")
            self._log(f"录制已结束 [{rec.get('label', rid)}] (时长 {elapsed}s, exit={rc}) -> {suffix}")

    def _finalize_recorded_files(self, rec: dict[str, Any]) -> str:
        """Optionally remux .ts recordings losslessly to .mp4 (faststart) and return newest file."""
        out_dir = pathlib.Path(rec["out_dir"])
        stem_prefix = rec["stem_prefix"]
        if not out_dir.is_dir():
            return ""
        matched = sorted(
            [p for p in out_dir.iterdir() if p.is_file() and p.name.startswith(stem_prefix) and p.stat().st_size > 1024],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not matched:
            return ""
        if self._auto_remux_mp4:
            ffmpeg = self._resolve_bin(("FFMPEG_BIN", "FFMPEG_PATH"), "ffmpeg")
            if ffmpeg:
                new_matched = []
                for ts_path in matched:
                    if ts_path.suffix.lower() == ".ts":
                        mp4_path = ts_path.with_suffix(".mp4")
                        try:
                            creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                            p = subprocess.run(
                                [ffmpeg, "-y", "-loglevel", "error", "-i", str(ts_path), "-c", "copy", "-movflags", "+faststart", str(mp4_path)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=120, creationflags=creation,
                            )
                            if p.returncode == 0 and mp4_path.is_file() and mp4_path.stat().st_size > 1024:
                                ts_path.unlink(missing_ok=True)
                                new_matched.append(mp4_path)
                                continue
                        except Exception:
                            pass
                    new_matched.append(ts_path)
                matched = new_matched
        return str(matched[0]) if matched else ""

    def _find_room_nolock(self, rid: str) -> dict[str, Any] | None:
        for r in self._rooms:
            if r["id"] == rid:
                return r
        return None

    def active_count(self) -> int:
        with self._lock:
            return len(self._procs)

    def get_snapshot(self) -> dict[str, Any]:
        self._reap_finished_recordings()
        with self._lock:
            items = []
            for r in self._rooms:
                rec = self._procs.get(r["id"])
                item = dict(r)
                if rec:
                    item["recording"] = True
                    item["status"] = "recording"
                    dur = int(time.time() - rec["started_at"])
                    size_mb = self._current_rec_size_mb(rec)
                    item["rec_duration"] = dur
                    item["rec_size_mb"] = size_mb
                    item["status_text"] = f"录制中 {dur//60:02d}:{dur%60:02d} · {size_mb:.1f} MB"
                else:
                    item["recording"] = False
                    item["rec_duration"] = 0
                    item["rec_size_mb"] = 0.0
                items.append(item)
            return {
                "monitor_enabled": self._monitor_enabled,
                "poll_interval": self._poll_interval,
                "segment_minutes": self._segment_minutes,
                "auto_remux_mp4": self._auto_remux_mp4,
                "quality": self._quality,
                "active_recordings": len(self._procs),
                "rooms": items,
                "logs": self._logs[-150:],
            }

    def _current_rec_size_mb(self, rec: dict[str, Any]) -> float:
        out_dir = pathlib.Path(rec["out_dir"])
        prefix = rec["stem_prefix"]
        total = 0
        try:
            for p in out_dir.iterdir():
                if p.is_file() and p.name.startswith(prefix):
                    total += p.stat().st_size
        except Exception:
            pass
        return round(total / 1048576.0, 2)

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "monitor_enabled" in patch:
                self._monitor_enabled = bool(patch["monitor_enabled"])
            if "poll_interval" in patch:
                self._poll_interval = max(15, min(300, int(patch["poll_interval"])))
            if "segment_minutes" in patch:
                self._segment_minutes = max(0, min(240, int(patch["segment_minutes"])))
            if "auto_remux_mp4" in patch:
                self._auto_remux_mp4 = bool(patch["auto_remux_mp4"])
            if "quality" in patch and patch["quality"] in ("best", "1080p", "720p"):
                self._quality = patch["quality"]
        self._save_state()
        self._log(f"监控配置已更新：自动监控={'开启' if self._monitor_enabled else '暂停'}，轮询 {self._poll_interval}s，切片 {self._segment_minutes} 分钟")
        return self.get_snapshot()

    def add_room(self, url: str, remark: str = "") -> dict[str, Any]:
        clean_url = (url or "").strip()
        # Extract URL from pasted share text if user pasted full share copy!
        m = re.search(r"(?:https?|rtmps?)://[^\s<>\"'\]\)\u4e00-\u9fff]+", clean_url, re.IGNORECASE)
        if m:
            clean_url = m.group(0).rstrip(".,;:!?，。；：！？】）》」』")
        if not clean_url:
            raise ValueError("请输入有效的直播间链接或 .m3u8/.flv 直链。")

        platform = detect_live_platform(clean_url)
        room = {
            "id": uuid.uuid4().hex[:8],
            "url": clean_url,
            "remark": (remark or "").strip()[:48],
            "platform": platform,
            "anchor": "",
            "title": "",
            "enabled": True,
            "status": "idle",
            "status_text": "已添加，等待探测",
            "last_file": "",
        }
        with self._lock:
            self._rooms.insert(0, room)
        self._save_state()
        self._log(f"添加监控直播间 [{platform}] {remark or clean_url}")
        return room

    def toggle_room(self, rid: str, enabled: bool) -> bool:
        with self._lock:
            r = self._find_room_nolock(rid)
            if not r:
                return False
            r["enabled"] = bool(enabled)
        self._save_state()
        return True

    def delete_room(self, rid: str) -> bool:
        self.stop_recording(rid)
        with self._lock:
            before = len(self._rooms)
            self._rooms = [r for r in self._rooms if r["id"] != rid]
            removed = len(self._rooms) < before
        if removed:
            self._save_state()
            self._log(f"已移除监控房间 ({rid})")
        return removed

    def _probe_via_ytdlp(self, url: str, platform: str, quality: str) -> dict[str, Any]:
        settings = self._load_collector_settings()
        cmd = self._build_ytdlp_base_cmd(settings)
        fmt = "best[height<=720]/best" if quality == "720p" else ("best[height<=1080]/best" if quality == "1080p" else "best")
        cmd.extend(["-f", fmt, "--dump-single-json", "--no-download", url])
        creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        p = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            timeout=45, creationflags=creation, env=env,
        )
        if p.returncode != 0 and not p.stdout.strip():
            err_tail = (p.stderr.strip().splitlines()[-1] if p.stderr.strip() else "未开播或需要配置平台 Cookie")
            low = err_tail.lower()
            if any(k in low for k in ("offline", "not live", "is not currently live", "未开播", "不在直播")):
                return {"is_live": False, "note": "当前未开播"}
            if any(k in low for k in ("cookie", "login", "403", "captcha", "verify", "sign in")):
                return {"is_live": False, "need_cookie": True, "error": f"需先配置浏览器 Cookie ({err_tail[:120]})"}
            return {"is_live": False, "error": err_tail[:160]}

        data = None
        for line in p.stdout.splitlines():
            if line.strip().startswith("{"):
                try:
                    data = json.loads(line)
                    break
                except Exception:
                    pass
        if not isinstance(data, dict):
            return {"is_live": False, "error": "未能解析直播元数据"}

        live_st = data.get("live_status") or ""
        if live_st == "is_upcoming":
            return {
                "is_live": False,
                "title": (data.get("title") or "").strip()[:100],
                "anchor": (data.get("uploader") or data.get("channel") or "").strip()[:48],
                "note": "直播预约中（尚未开播）",
            }
        is_live = bool(data.get("is_live")) or live_st == "is_live"
        stream_url = data.get("url") or data.get("manifest_url") or ""
        if not stream_url and isinstance(data.get("requested_formats"), list) and data["requested_formats"]:
            stream_url = data["requested_formats"][0].get("url") or ""
        if not stream_url and isinstance(data.get("formats"), list) and data["formats"]:
            stream_url = data["formats"][-1].get("url") or ""
        http_headers = data.get("http_headers") if isinstance(data.get("http_headers"), dict) else {}
        return {
            "is_live": bool(stream_url) and (is_live or platform in ("快手", "虎牙", "斗鱼", "小红书", "淘宝")),
            "title": (data.get("title") or "").strip()[:100],
            "anchor": (data.get("uploader") or data.get("channel") or "").strip()[:48],
            "stream_url": stream_url,
            "headers": http_headers,
            "note": "" if stream_url else "当前未开播",
        }

    def probe_stream(self, url: str, platform: str) -> dict[str, Any]:
        ck_file = self._get_cookies_file()
        q = self._quality

        # Direct FLV / M3U8 / RTMP stream
        if platform == "直链流":
            return {
                "is_live": True,
                "title": "直链直播流",
                "anchor": "DirectStream",
                "stream_url": url,
                "headers": {"User-Agent": USER_AGENT},
            }

        res: dict[str, Any] = {"fallback_ytdlp": True}
        if platform == "B站":
            res = _probe_bilibili(url, ck_file, q)
        elif platform == "抖音":
            res = _probe_douyin(url, ck_file, q)
        elif platform == "斗鱼":
            res = _probe_douyu_status(url)

        if res.get("fallback_ytdlp") and not res.get("stream_url"):
            yt = self._probe_via_ytdlp(url, platform, q)
            # Keep already discovered title/anchor if yt-dlp missed them
            if res.get("title") and not yt.get("title"):
                yt["title"] = res["title"]
            if res.get("anchor") and not yt.get("anchor"):
                yt["anchor"] = res["anchor"]
            return yt
        return res

    def probe_and_optionally_record(self, rid: str, auto_record: bool = False) -> dict[str, Any]:
        with self._lock:
            room = self._find_room_nolock(rid)
            if not room:
                raise ValueError("房间不存在")
            if rid in self._procs:
                return {"ok": True, "recording": True, "message": "该房间正在录制中"}
            url = room["url"]
            platform = room.get("platform") or detect_live_platform(url)
            room["status"] = "probing"
            room["status_text"] = "探测开播状态中..."

        res = self.probe_stream(url, platform)
        is_live = bool(res.get("is_live"))
        stream_url = res.get("stream_url") or ""

        with self._lock:
            room = self._find_room_nolock(rid)
            if not room:
                return {"ok": False, "error": "房间已删除"}
            if res.get("title"):
                room["title"] = res["title"]
            if res.get("anchor"):
                room["anchor"] = res["anchor"]

            if is_live and stream_url:
                room["status"] = "live"
                room["status_text"] = "🟢 正在直播"
            elif res.get("need_cookie"):
                room["status"] = "warn"
                room["status_text"] = "🟡 需配置 Cookie"
            elif res.get("error"):
                room["status"] = "error"
                room["status_text"] = "⚠️ " + res["error"][:42]
            else:
                room["status"] = "offline"
                room["status_text"] = "⚪ " + (res.get("note") or "未开播")

        self._save_state()

        if is_live and stream_url and auto_record:
            return self._start_ffmpeg_recording(rid, stream_url, res.get("headers") or {})
        return {"ok": True, "probe": res, "recording": False}

    def _start_ffmpeg_recording(self, rid: str, stream_url: str, extra_headers: dict[str, str]) -> dict[str, Any]:
        ffmpeg = self._resolve_bin(("FFMPEG_BIN", "FFMPEG_PATH"), "ffmpeg")
        if not ffmpeg:
            raise RuntimeError("未找到 ffmpeg，无法录制直播流。")

        with self._lock:
            room = self._find_room_nolock(rid)
            if not room:
                raise ValueError("房间不存在")
            if rid in self._procs:
                return {"ok": True, "recording": True}
            platform = room.get("platform") or "Live"
            label = room.get("remark") or room.get("anchor") or platform
            url = room["url"]

        live_root = self._get_downloads_dir() / "直播录制" / _safe_name(f"{platform}_{label}", 40)
        live_root.mkdir(parents=True, exist_ok=True)
        ts_tag = time.strftime("%Y%m%d_%H%M%S")
        stem_prefix = f"{_safe_name(label, 28)}_{ts_tag}"

        ua = extra_headers.get("User-Agent") or USER_AGENT
        referer = extra_headers.get("Referer") or _referer_for_platform(platform, url)
        hdr_lines = []
        if referer:
            hdr_lines.append(f"Referer: {referer}")
        if extra_headers.get("Cookie"):
            hdr_lines.append(f"Cookie: {extra_headers['Cookie']}")

        cmd = [ffmpeg, "-y", "-loglevel", "warning", "-user_agent", ua]
        if hdr_lines:
            cmd.extend(["-headers", "\r\n".join(hdr_lines) + "\r\n"])
        if stream_url.startswith(("http://", "https://")):
            cmd.extend([
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_delay_max", "10",
                "-rw_timeout", "15000000",
            ])
        cmd.extend(["-i", stream_url, "-c", "copy"])

        seg_min = self._segment_minutes
        if seg_min > 0:
            out_pattern = str(live_root / f"{stem_prefix}_part%03d.ts")
            cmd.extend([
                "-f", "segment",
                "-segment_time", str(seg_min * 60),
                "-reset_timestamps", "1",
                out_pattern,
            ])
        else:
            out_pattern = str(live_root / f"{stem_prefix}.ts")
            cmd.extend(["-f", "mpegts", out_pattern])

        creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=creation,
        )
        stderr_tail: list[str] = []

        def _drain_stderr(pipe, buf: list[str]) -> None:
            try:
                for raw in iter(pipe.readline, b""):
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        buf.append(line)
                        if len(buf) > 12:
                            del buf[:-12]
            except Exception:
                pass
            finally:
                try:
                    pipe.close()
                except Exception:
                    pass

        if proc.stderr:
            threading.Thread(target=_drain_stderr, args=(proc.stderr, stderr_tail), daemon=True).start()

        with self._lock:
            self._procs[rid] = {
                "proc": proc,
                "out_dir": str(live_root),
                "stem_prefix": stem_prefix,
                "started_at": time.time(),
                "label": label,
                "stderr_tail": stderr_tail,
            }
            room = self._find_room_nolock(rid)
            if room:
                room["status"] = "recording"
                room["status_text"] = "🔴 正在无损录制..."

        self._log(f"🔴 开始无损录制 [{platform}] {label} -> {live_root} (分段={seg_min}分钟)")
        return {"ok": True, "recording": True, "out_dir": str(live_root)}

    def stop_recording(self, rid: str) -> bool:
        with self._lock:
            rec = self._procs.get(rid)
        if not rec:
            return False
        proc = rec["proc"]
        try:
            if proc.stdin:
                proc.stdin.write(b"q\n")
                proc.stdin.flush()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._reap_finished_recordings()
        return True

    def stop_all(self) -> None:
        self._stop_event.set()
        with self._lock:
            ids = list(self._procs.keys())
        for rid in ids:
            self.stop_recording(rid)
