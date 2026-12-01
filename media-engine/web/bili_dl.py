#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bili_dl.py —— B站无水印高清视频下载器（DASH 原始流 + ffmpeg 无损合并）

原理：B站只有「客户端/网页点击下载」这个动作才会给你打水印并转码；
      player 接口返回的 DASH 流（video.m4s / audio.m4s）本身就是无水印原片。
      所以：取 cid → 请求 playurl(fnval=4048) 拿 DASH → 下音视频两路 → ffmpeg -c copy 合并。

依赖：pip install requests      系统 PATH 里要有 ffmpeg
用法：
  python bili_dl.py BV1xx411c7mD                  # 最高画质（默认）
  python bili_dl.py BV1xx411c7mD -q 80            # 指定 1080P
  python bili_dl.py BV1xx411c7mD -p 2             # 第 2 P
  python bili_dl.py BV1xx411c7mD --info           # 只列可用画质，不下载
  python bili_dl.py BV1xx411c7mD --cookie cookie.txt   # 带登录态（1080P+/4K/大会员内容需要）
  python bili_dl.py ep123456 --cookie cookie.txt  # 番剧/影视（走 pgc 接口，需大会员）
  python bili_dl.py BV1xx411c7mD --sub --danmaku  # 顺带存字幕与弹幕
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.parse

try:
    import requests
except ImportError:
    sys.exit("缺少依赖：pip install requests")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
API = "https://api.bilibili.com"
REFERER = "https://www.bilibili.com/"
TV_API = "https://api.snm0516.aisee.tv"
TV_API_FALLBACK = "https://api.bilibili.com"
TV_UA = "Mozilla/5.0 BiliDroid/1.6.6 (bbcallen@gmail.com)"
TV_APPKEY = "4409e2ce8ffd12b8"
TV_APPSEC = "59b43e04ad6965f34319062b478f83dd"

# WBI 混淆表（官方前端固定 64 位置换表）
MIXIN_TAB = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
             27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
             37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
             22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52]

QUALITY = {127: "8K", 126: "杜比视界", 125: "HDR", 120: "4K", 116: "1080P60",
           112: "1080P+", 80: "1080P", 74: "720P60", 64: "720P",
           32: "480P", 16: "360P", 6: "240P"}


def out(*a):
    print(*a, flush=True)


def new_session(cookie: str = None) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": REFERER,
                      "Origin": "https://www.bilibili.com"})
    if cookie:
        s.headers["Cookie"] = cookie.strip()
    return s


def new_tv_session() -> requests.Session:
    """Session for Bilibili TV API and TV CDN streams (no Web Referer/Origin)."""
    s = requests.Session()
    s.headers.update({"User-Agent": TV_UA})
    return s


def app_sign(params: dict, appkey: str = TV_APPKEY, appsec: str = TV_APPSEC) -> dict:
    p = {k: str(v) for k, v in params.items()}
    p["appkey"] = appkey
    p["ts"] = str(int(time.time()))
    query = urllib.parse.urlencode(sorted(p.items()))
    p["sign"] = hashlib.md5((query + appsec).encode()).hexdigest()
    return p


# ---------------- WBI 签名 ----------------
def wbi_keys(s: requests.Session):
    r = s.get(f"{API}/x/web-interface/nav", timeout=15).json()
    wbi = (r.get("data") or {}).get("wbi_img") or {}
    img = wbi.get("img_url", "").rsplit("/", 1)[-1].split(".")[0]
    sub = wbi.get("sub_url", "").rsplit("/", 1)[-1].split(".")[0]
    return img, sub


def mixin_key(img: str, sub: str) -> str:
    raw = img + sub
    return "".join(raw[i] for i in MIXIN_TAB if i < len(raw))[:32]


def wbi_sign(params: dict, img: str, sub: str) -> dict:
    p = dict(params)
    p["wts"] = int(time.time())
    query = urllib.parse.urlencode(sorted(p.items()))
    p["w_rid"] = hashlib.md5((query + mixin_key(img, sub)).encode()).hexdigest()
    return p


# ---------------- 元信息 ----------------
def video_info(s: requests.Session, bvid: str) -> dict:
    r = s.get(f"{API}/x/web-interface/view", params={"bvid": bvid}, timeout=15).json()
    if r.get("code") != 0:
        sys.exit(f"取视频信息失败 code={r.get('code')} msg={r.get('message')}")
    return r["data"]


def bangumi_info(s: requests.Session, ep_id: str) -> dict:
    r = s.get(f"{API}/pgc/view/web/season",
              params={"ep_id": ep_id.lstrip("ep")}, timeout=15).json()
    if r.get("code") != 0:
        sys.exit(f"取番剧信息失败 code={r.get('code')} msg={r.get('message')}")
    d = r["data"]
    eps = d.get("episodes") or []
    target = next((e for e in eps if str(e.get("id")) == ep_id.lstrip("ep")), eps[0])
    return {"title": d.get("title", ""),
            "bvid": target.get("bvid", ""),
            "cid": target.get("cid"),
            "ep_id": target.get("id"),
            "pages": [{"page": target.get("title", "1"), "cid": target.get("cid")}]}


# ---------------- 取播放地址 ----------------
def playurl(s: requests.Session, bvid: str, cid: int, qn: int = 127) -> dict:
    img, sub = wbi_keys(s)
    params = wbi_sign({"bvid": bvid, "cid": cid, "qn": qn, "fnval": 4048,
                       "fnver": 0, "fourk": 1}, img, sub)
    r = s.get(f"{API}/x/player/wbi/playurl", params=params, timeout=20).json()
    if r.get("code") != 0:
        # 兜底：老接口（部分视频 wbi 版本会拒）
        r = s.get(f"{API}/x/player/playurl", params={
            "bvid": bvid, "cid": cid, "qn": qn, "fnval": 4048,
            "fnver": 0, "fourk": 1}, timeout=20).json()
    if r.get("code") != 0:
        sys.exit(f"取播放地址失败 code={r.get('code')} msg={r.get('message')}"
                 f"（1080P+/4K/大会员内容需要有效 SESSDATA）")
    return r["data"]


def pgc_playurl(s: requests.Session, ep_id: str, cid: int, qn: int = 127) -> dict:
    r = s.get(f"{API}/pgc/player/web/playurl", params={
        "ep_id": ep_id, "cid": cid, "qn": qn, "fnval": 4048,
        "fnver": 0, "fourk": 1}, timeout=20).json()
    if r.get("code") != 0:
        sys.exit(f"取番剧播放地址失败 code={r.get('code')} msg={r.get('message')}"
                 f"（需要大会员 cookie）")
    return r.get("result") or r.get("data") or {}


def tv_playurl(aid: int, cid: int, qn: int = 127,
               tv_sess: requests.Session = None, timeout: int = 12) -> dict:
    """Query Bilibili TV (云视听小电视) UGC playurl endpoint for watermark-free streams."""
    sess = tv_sess or new_tv_session()
    params = app_sign({
        "avid": str(aid),
        "cid": str(cid),
        "qn": str(qn),
        "fnval": "4048",
        "fnver": "0",
        "fourk": "1",
        "platform": "android",
        "mobi_app": "android_tv_yst",
        "build": "102801",
    })
    for base in (TV_API, TV_API_FALLBACK):
        try:
            r = sess.get(f"{base}/x/tv/ugc/playurl", params=params, timeout=timeout)
            if not r.text.lstrip().startswith("{"):
                continue
            data = r.json()
            if data.get("code") == 0:
                return data
        except Exception:  # noqa: BLE001
            continue
    return {}


def stream_id_from_url(url: str) -> str:
    if not url:
        return ""
    name = url.split("?", 1)[0].rsplit("/", 1)[-1]
    if "-" in name and name.endswith(".m4s"):
        return name.rsplit("-", 1)[-1].split(".", 1)[0]
    return ""


def extract_tv_clean_info(tv_data: dict) -> dict:
    """Inspect TV playurl response and return watermark-free DASH streams if available."""
    empty = {
        "has_clean": False,
        "clean_qns": [],
        "clean_dash": {},
        "accept_watermark": [],
        "accept_quality": [],
    }
    if not isinstance(tv_data, dict) or tv_data.get("code") not in (0, None):
        return empty
    aq = tv_data.get("accept_quality") or []
    aw = tv_data.get("accept_watermark") or []
    if not aq or not aw:
        return empty
    wm_map = {int(q): bool(wm) for q, wm in zip(aq, aw)}
    dash = tv_data.get("dash") or {}
    videos = dash.get("video") or []
    audios = dash.get("audio") or []
    clean_videos = [
        v for v in videos
        if v.get("id") and wm_map.get(int(v["id"])) is False
    ]
    if not clean_videos:
        return {
            **empty,
            "accept_watermark": [bool(x) for x in aw],
            "accept_quality": [int(x) for x in aq],
        }
    clean_qns = sorted({int(v["id"]) for v in clean_videos}, reverse=True)
    return {
        "has_clean": True,
        "clean_qns": clean_qns,
        "clean_dash": {"video": clean_videos, "audio": audios},
        "accept_watermark": [bool(x) for x in aw],
        "accept_quality": [int(x) for x in aq],
    }


def pick_streams(dash: dict, want_qn: int):
    videos = dash.get("video") or []
    audios = dash.get("audio") or []
    if not videos:
        sys.exit("返回里没有 DASH video 流（可能是互动视频/老 FLV 源），换 BBDown 或 yt-dlp 试")
    # 目标画质精确匹配 → 否则取 ≤ 目标的最高 → 否则全局最高
    exact = [v for v in videos if v.get("id") == want_qn]
    lower = [v for v in videos if v.get("id", 0) <= want_qn]
    pool = exact or lower or videos
    v = max(pool, key=lambda x: (x.get("id", 0), x.get("bandwidth", 0)))
    # 优先选 AVC/H.264（id=7 编码）兼容性最好，拿不到就接受 HEVC/AV1
    avc = [c for c in (v.get("codecs") or "").split(",") if "avc" in c] or [v.get("codecs", "")]
    a = max(audios, key=lambda x: x.get("bandwidth", 0)) if audios else None
    return v, a, avc[0]


# ---------------- 下载 ----------------
def download(s: requests.Session, url_list, path: str, cb=None):
    last = None
    for url in url_list:
        try:
            with s.get(url, stream=True, timeout=60) as r:
                r.raise_for_status()
                total = int(r.headers.get("Content-Length", 0))
                got = 0
                with open(path, "wb") as f:
                    for chunk in r.iter_content(1 << 18):
                        if not chunk:
                            continue
                        f.write(chunk)
                        got += len(chunk)
                        if cb:
                            cb(got, total)
                        elif total:
                            pct = got * 100 // total
                            print(f"\r  {os.path.basename(path)} {pct:3d}% "
                                  f"({got/1048576:.1f}/{total/1048576:.1f} MB)",
                                  end="", flush=True)
            print()
            if os.path.getsize(path) > 0:
                return
        except Exception as e:      # noqa: BLE001
            last = e
            print(f"\r  该 CDN 失败({e})，换备用地址…")
    sys.exit(f"下载失败：{last}")


def _resolve_ffmpeg() -> str:
    import shutil
    env_ff = (os.environ.get("BILIFETCH_FFMPEG") or "").strip()
    if env_ff and os.path.isfile(env_ff):
        return env_ff
    here_dir = os.path.dirname(os.path.abspath(__file__))
    be_root = os.path.dirname(here_dir)
    app_root = os.path.dirname(be_root)
    for folder in (
        os.path.join(app_root, "resources", "app.asar.unpacked", "resources", "plugin"),
        os.path.join(be_root, "bin"),
    ):
        cand = os.path.join(folder, "ffmpeg.exe")
        if os.path.isfile(cand):
            return cand
    found = shutil.which("ffmpeg")
    if found:
        return found
    for folder in (
        r"D:\ffmpeg\bin",
        r"D:\Tools\ffmpeg\bin",
    ):
        cand = os.path.join(folder, "ffmpeg.exe")
        if os.path.isfile(cand):
            return cand
    return "ffmpeg"


def merge(video: str, audio: str, dst: str):
    cmd = [_resolve_ffmpeg(), "-y", "-loglevel", "error", "-i", video]
    if audio:
        cmd += ["-i", audio]
    cmd += ["-c", "copy", "-movflags", "+faststart", dst]
    try:
        subprocess.run(cmd, check=True)
    except FileNotFoundError:
        sys.exit("找不到 ffmpeg，请装好并加入 PATH，或手动执行：\n  " + " ".join(cmd))
    except subprocess.CalledProcessError as e:
        sys.exit(f"ffmpeg 合并失败：{e}")


def safe(name: str) -> str:
    for ch in '\\/:*?"<>|':
        name = name.replace(ch, "_")
    return name.strip()[:120]


def save_extras(s: requests.Session, bvid: str, cid: int, base: str,
                want_sub: bool, want_danmaku: bool):
    if want_danmaku:
        try:
            x = s.get(f"{API}/x/v1/dm/list.so", params={"oid": cid}, timeout=20)
            with open(base + ".danmaku.xml", "wb") as f:
                f.write(x.content)
            out("  弹幕 → " + base + ".danmaku.xml")
        except Exception as e:  # noqa: BLE001
            out(f"  弹幕跳过：{e}")
    if want_sub:
        try:
            v2 = s.get(f"{API}/x/player/v2",
                       params={"bvid": bvid, "cid": cid}, timeout=20).json()
            subs = ((v2.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
            for item in subs:
                url = item.get("subtitle_url", "")
                if url.startswith("//"):
                    url = "https:" + url
                if not url:
                    continue
                js = s.get(url, timeout=20).json()
                body = js.get("body") or []
                txt = "\n".join(f"{int(c['from'])//60:02d}:{int(c['from'])%60:02d} "
                                f"{c['content']}" for c in body)
                p = f"{base}.{item.get('lan', 'sub')}.srt"
                with open(p, "w", encoding="utf-8") as f:
                    f.write(txt)
                out("  字幕 → " + p)
        except Exception as e:  # noqa: BLE001
            out(f"  字幕跳过：{e}")


# ---------------- 主流程 ----------------
def main():
    ap = argparse.ArgumentParser(description="B站无水印高清视频下载（DASH 原始流）")
    ap.add_argument("target", help="BV号 / av号 / ep号")
    ap.add_argument("-q", "--qn", type=int, default=127,
                    help="目标画质 127/120/116/112/80/64/32（默认 127 取最高）")
    ap.add_argument("-p", "--part", type=int, default=1, help="第几 P，从 1 开始")
    ap.add_argument("-o", "--outdir", default=".", help="输出目录")
    ap.add_argument("--cookie", help="cookie 文件路径或直接给 SESSDATA=xxx;bili_jct=yyy")
    ap.add_argument("--info", action="store_true", help="只列出可用画质")
    ap.add_argument("--sub", action="store_true", help="同时下载字幕")
    ap.add_argument("--danmaku", action="store_true", help="同时下载弹幕 XML")
    args = ap.parse_args()

    cookie = None
    if args.cookie:
        cookie = (open(args.cookie, encoding="utf-8").read()
                  if os.path.isfile(args.cookie) else args.cookie)

    os.makedirs(args.outdir, exist_ok=True)
    s = new_session(cookie)
    t = args.target.strip()

    if t.lower().startswith("ep"):
        info = bangumi_info(s, t)
        bvid, cid = info["bvid"], info["cid"]
        title = f"{info['title']}_{info['pages'][0]['page']}"
        data = pgc_playurl(s, info["ep_id"], cid, args.qn)
    else:
        if t.lower().startswith("av"):
            r = s.get(f"{API}/x/web-interface/view",
                      params={"aid": t[2:]}, timeout=15).json()
            bvid = (r.get("data") or {}).get("bvid")
            if not bvid:
                sys.exit("av 号解析失败")
        else:
            bvid = t
        info = video_info(s, bvid)
        pages = info["pages"]
        idx = max(0, min(args.part - 1, len(pages) - 1))
        cid = pages[idx]["cid"]
        title = info["title"]
        if len(pages) > 1:
            title += "_P%d_%s" % (pages[idx]["page"], pages[idx]["part"])
        data = playurl(s, bvid, cid, args.qn)

    dash = data.get("dash") or {}
    if not dash:
        sys.exit("该稿件没有返回 DASH（可能需登录 / 是互动视频），建议改用 BBDown")

    video, audio, codec = pick_streams(dash, args.qn)
    out(f"\n标题: {title}")
    out(f"bv: {bvid}  cid: {cid}")
    out("可选画质: " + ", ".join(
        f"{QUALITY.get(v['id'], v['id'])}({v.get('width')}x{v.get('height')},{v.get('codecs','?')})"
        for v in sorted(dash.get("video") or [], key=lambda x: -x.get("id", 0))))

    if args.info:
        return

    out(f"选定: {QUALITY.get(video['id'], video['id'])} "
        f"{video.get('width')}x{video.get('height')} {codec} "
        f"{video.get('bandwidth', 0)//1000} kbps")
    if audio:
        out(f"音频: {audio.get('codecs')} {audio.get('bandwidth', 0)//1000} kbps")

    base = os.path.join(args.outdir, safe(title))
    vtmp, atmp = base + ".video.m4s", base + ".audio.m4s"
    dst = base + ".mp4"

    urls = lambda st: [st.get("baseUrl") or st.get("base_url")] + \
                      list(st.get("backupUrl") or st.get("backup_url") or [])
    out("下载视频流…")
    download(s, [u for u in urls(video) if u], vtmp)
    if audio:
        out("下载音频流…")
        download(s, [u for u in urls(audio) if u], atmp)

    out("合并…")
    merge(vtmp, atmp, dst)
    for f in (vtmp, atmp):
        if os.path.exists(f):
            os.remove(f)

    save_extras(s, bvid, cid, base, args.sub, args.danmaku)

    # 封面
    try:
        pic = info.get("pic") or ""
        if pic.startswith("//"):
            pic = "https:" + pic
        if pic:
            with s.get(pic, timeout=30) as r:
                r.raise_for_status()
                with open(base + ".cover.jpg", "wb") as f:
                    f.write(r.content)
            out("  封面 → " + base + ".cover.jpg")
    except Exception:  # noqa: BLE001
        pass

    out(f"\n完成 → {dst}  ({os.path.getsize(dst)/1048576:.1f} MB)")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
