"""Bilibili WBI keyword search, metadata pre-filtering, CC subtitle fetch, and clean download."""

from __future__ import annotations

import html
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from .config import CACHE_DIR, GLOBAL_AI_EXCLUDE_TERMS, ensure_shared_imports
from .rules import CategoryRule
from .store import SourcingStore

ensure_shared_imports()

import bili_auth  # type: ignore  # noqa: E402
import bili_auto  # type: ignore  # noqa: E402
import bili_dl as core  # type: ignore  # noqa: E402

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def parse_bili_duration(raw_dur: Any) -> float:
    """Parse Bilibili duration like '4:57' or '1:02:05' or int seconds into float seconds."""
    if raw_dur is None:
        return 0.0
    if isinstance(raw_dur, (int, float)):
        return float(raw_dur)
    s = str(raw_dur).strip()
    if not s:
        return 0.0
    if ":" not in s:
        try:
            return float(s)
        except ValueError:
            return 0.0
    parts = [float(p) for p in s.split(":") if p.strip()]
    if len(parts) == 2:
        return parts[0] * 60.0 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600.0 + parts[1] * 60.0 + parts[2]
    return 0.0


def _clean_text(s: str) -> str:
    return _HTML_TAG_RE.sub("", html.unescape(s or "")).strip()


def get_bili_session(cookie_file: str | Path | None = None):
    """Create a Bilibili web session reusing local cookie_v.txt if available."""
    cpath = Path(cookie_file) if cookie_file else (Path(core.__file__).resolve().parent / "cookie_v.txt")
    ck = bili_auth.read_cookie_file(str(cpath)) if cpath.is_file() else ""
    sess = core.new_session(ck)
    try:
        sess.get("https://www.bilibili.com/", timeout=10)
    except Exception:
        pass
    return sess


def search_bilibili_videos(
    sess,
    keyword: str,
    page: int = 1,
    page_size: int = 20,
    order: str = "totalrank",
    duration_filter: int = 1,
) -> list[dict[str, Any]]:
    """Query Bilibili WBI search API (duration_filter=1 -> <10min videos by default)."""
    img, sub = core.wbi_keys(sess)
    params = {
        "search_type": "video",
        "keyword": keyword,
        "page": int(page),
        "page_size": int(page_size),
        "order": order,
    }
    if duration_filter in (1, 2, 3, 4):
        params["duration"] = int(duration_filter)
    signed = core.wbi_sign(params, img, sub)
    r = sess.get(f"{core.API}/x/web-interface/wbi/search/type", params=signed, timeout=15).json()
    if r.get("code") != 0:
        raise RuntimeError(f"B站搜索接口返回错误 code={r.get('code')} msg={r.get('message')}")
    raw_list = (r.get("data") or {}).get("result") or []
    items: list[dict[str, Any]] = []
    for it in raw_list:
        bvid = (it.get("bvid") or "").strip()
        if not bvid:
            continue
        items.append(
            {
                "bvid": bvid,
                "aid": it.get("aid") or 0,
                "mid": str(it.get("mid") or ""),
                "author": (it.get("author") or "").strip(),
                "title": _clean_text(it.get("title") or ""),
                "description": _clean_text(it.get("description") or ""),
                "tag": _clean_text(it.get("tag") or ""),
                "typename": (it.get("typename") or "").strip(),
                "duration_sec": parse_bili_duration(it.get("duration")),
                "play": int(it.get("play") or 0),
                "pic": ("https:" + it["pic"]) if str(it.get("pic") or "").startswith("//") else (it.get("pic") or ""),
                "url": f"https://www.bilibili.com/video/{bvid}",
            }
        )
    return items


def check_metadata_eligibility(
    item: dict[str, Any],
    rule: CategoryRule,
    store: SourcingStore,
    min_dur: float = 4.0,
    max_dur: float = 600.0,
) -> tuple[bool, str]:
    """Pre-download metadata filter: dedup, author cap, AI keywords, negative rules, duration."""
    bvid = item["bvid"]
    sk = f"bili:{bvid}"
    seen_st = store.is_source_seen(sk)
    if seen_st:
        return False, f"已在历史库/查重库中 ({seen_st})"

    mid = str(item.get("mid") or "")
    if mid and store.count_author_in_category(rule.name, mid) >= rule.max_per_author:
        return False, f"同 UP 主 ({item.get('author') or mid}) 在本类目已达配额上限"

    dur = float(item.get("duration_sec") or 0.0)
    if dur < min_dur:
        return False, f"总时长过短 ({dur:.1f}s < {min_dur:.0f}s)"
    if dur > max_dur:
        return False, f"源片过长 ({dur:.0f}s > {max_dur:.0f}s)"

    blob = " ".join([item.get("title", ""), item.get("tag", ""), item.get("description", "")]).lower()
    for term in GLOBAL_AI_EXCLUDE_TERMS:
        if term in blob:
            return False, f"标题/标签疑似 AI 内容 ({term})"
    for term in rule.exclude_keywords:
        t_low = term.lower().strip()
        if t_low and t_low in blob:
            return False, f"命中类目排除词 ({term})"

    return True, ""


def fetch_cc_subtitle_cues(sess, bvid: str, cid: int) -> list[dict[str, Any]]:
    """Fetch Bilibili CC subtitle timing cues when present (useful for speech pause alignment)."""
    try:
        v2 = sess.get(f"{core.API}/x/player/v2", params={"bvid": bvid, "cid": cid}, timeout=12).json()
        subs = ((v2.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
        for sub in subs:
            u = sub.get("subtitle_url") or ""
            if u.startswith("//"):
                u = "https:" + u
            if not u:
                continue
            data = sess.get(u, timeout=12).json()
            body = data.get("body") or []
            cues = [
                {"from": float(c.get("from", 0.0)), "to": float(c.get("to", 0.0)), "content": str(c.get("content", ""))}
                for c in body
                if c.get("to") is not None
            ]
            if cues:
                return cues
    except Exception:
        pass
    return []


def _dash_headers(use_tv: bool) -> str:
    hdr = f"User-Agent: {core.TV_UA if use_tv else core.UA}\r\n"
    if not use_tv:
        hdr += f"Referer: {core.REFERER}\r\nOrigin: https://www.bilibili.com\r\n"
    return hdr


def _pick_dash_stream_pair(dash: dict, tier: dict) -> tuple[dict | None, dict | None]:
    videos = [v for v in (dash.get("video") or []) if v.get("id") == tier.get("id")]
    avc = [v for v in videos if "avc" in (v.get("codecs") or "")]
    v = max(avc or videos, key=lambda x: x.get("bandwidth", 0)) if videos else None
    audios = dash.get("audio") or []
    a = max(audios, key=lambda x: x.get("bandwidth", 0)) if audios else None
    return v, a


def _partial_fetch_dash(
    dash: dict,
    tier: dict,
    use_tv: bool,
    dst: Path,
    start_s: float = 0.0,
    dur_s: float = 55.0,
) -> bool:
    """Use FFmpeg HTTP range seek to grab only [start_s, start_s + dur_s] from DASH streams."""
    v, a = _pick_dash_stream_pair(dash, tier)
    if not v:
        return False
    v_url = v.get("baseUrl") or v.get("base_url")
    a_url = (a.get("baseUrl") or a.get("base_url")) if a else ""
    if not v_url:
        return False

    ffmpeg = core._resolve_ffmpeg()
    hdr = _dash_headers(use_tv)
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-headers", hdr]
    if start_s > 0.1:
        cmd += ["-ss", f"{start_s:.2f}"]
    cmd += ["-t", f"{dur_s:.2f}", "-i", v_url]
    if a_url:
        cmd += ["-headers", hdr]
        if start_s > 0.1:
            cmd += ["-ss", f"{start_s:.2f}"]
        cmd += ["-t", f"{dur_s:.2f}", "-i", a_url]
    cmd += ["-c", "copy", "-movflags", "+faststart", str(dst)]
    kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=35, **kw)
        return res.returncode == 0 and dst.is_file() and dst.stat().st_size > 20_000
    except Exception:
        return False


def fetch_exact_bili_range(bvid: str, start_s: float, end_s: float, dst: Path, min_res: int = 720) -> bool:
    """On-demand high-res HTTP range fetch when user slides slice past the 55s partial cache."""
    sess = get_bili_session()
    try:
        info, cid = bili_auto.probe(sess, "video", bvid, 1)
        aid = info.get("aid")
        web_dash = bili_auto.get_dash(sess, "video", bvid, bvid, cid)
        tv_clean = bili_auto.probe_tv_clean(aid, cid) if aid else {"has_clean": False}
        want_qn = 80 if min_res >= 720 else 64
        dash_use, tier, use_tv = bili_auto.select_download_source(web_dash, tv_clean, want_qn=want_qn)
        if not tier or not dash_use:
            return False
        s0 = max(0.0, start_s - 1.5)
        dur = max(6.0, (end_s - s0) + 2.0)
        return _partial_fetch_dash(dash_use, tier, use_tv, dst, start_s=s0, dur_s=dur)
    except (Exception, SystemExit):
        return False


def search_eligible_bili_items(
    sess,
    category: str,
    rule: CategoryRule,
    store: SourcingStore,
    keywords: list[str] | None = None,
    max_candidates: int = 8,
    min_dur_sec: float = 4.0,
    max_source_dur: float = 600.0,
    progress_cb: Callable[[str, int, int], None] | None = None,
) -> list[dict[str, Any]]:
    """Search Bilibili with deep pagination + multi-sort rotation to bypass heavily populated master sheets."""
    q_list = [q.strip() for q in (keywords or rule.search_keywords or [category.split("-")[-1]]) if q.strip()]
    picked: list[dict[str, Any]] = []
    seen_in_batch: set[str] = set()
    author_in_batch: dict[str, int] = {}

    if progress_cb:
        progress_cb(f"多轮深度检索 B站候选 ({len(q_list)} 组关键词)…", 0, max_candidates)

    sort_orders = ("totalrank", "click", "stow", "pubdate")
    for order_idx, order in enumerate(sort_orders):
        if len(picked) >= max_candidates:
            break
        max_pages = 3 if order_idx == 0 else 4
        for q in q_list:
            if len(picked) >= max_candidates:
                break
            for page in range(1, max_pages + 1):
                if len(picked) >= max_candidates:
                    break
                try:
                    hits = search_bilibili_videos(sess, q, page=page, page_size=20, order=order, duration_filter=1)
                except Exception:
                    break
                if not hits:
                    break
                for it in hits:
                    bvid = it["bvid"]
                    if bvid in seen_in_batch:
                        continue
                    seen_in_batch.add(bvid)
                    ok, _ = check_metadata_eligibility(it, rule, store, min_dur=min_dur_sec, max_dur=max_source_dur)
                    if not ok:
                        continue
                    mid = str(it.get("mid") or "")
                    if mid and author_in_batch.get(mid, 0) >= rule.max_per_author:
                        continue
                    if mid:
                        author_in_batch[mid] = author_in_batch.get(mid, 0) + 1
                    picked.append(it)
                    if len(picked) >= max_candidates:
                        break
                time.sleep(0.2)
    return picked


def download_single_bili_item(
    sess,
    it: dict[str, Any],
    category: str,
    rule: CategoryRule,
    store: SourcingStore,
    cache_dir: Path = CACHE_DIR,
) -> dict[str, Any] | None:
    """Probe streams and fetch partial preview clip (<=55s for long videos) or full short video."""
    bvid = it["bvid"]
    local_mp4 = cache_dir / f"{bvid}.mp4"
    base = str(cache_dir / f"{bvid}_tmp")
    try:
        info, cid = bili_auto.probe(sess, "video", bvid, 1)
        aid = info.get("aid") or it.get("aid")
        real_dur = float(info.get("duration") or it.get("duration_sec") or 0.0)
        web_dash = bili_auto.get_dash(sess, "video", bvid, bvid, cid)
        tv_clean = bili_auto.probe_tv_clean(aid, cid) if aid else {"has_clean": False}

        # Cap at 1080P (80) unless higher is strictly free/clean; 720P (64) saves bandwidth on 720p rules
        want_qn = 80 if (rule.min_resolution >= 1080 or tv_clean.get("has_clean")) else 80
        dash_use, tier, use_tv = bili_auto.select_download_source(web_dash, tv_clean, want_qn=want_qn)
        if not tier or not dash_use:
            store.mark_seen(f"bili:{bvid}", "bilibili", category, "rejected_meta", it["title"], it["mid"], it["url"], note="无可用DASH流")
            return None
        h_px = int(tier.get("height") or 0)
        w_px = int(tier.get("width") or 0)
        if min(w_px, h_px) < rule.min_resolution:
            store.mark_seen(f"bili:{bvid}", "bilibili", category, "rejected_meta", it["title"], it["mid"], it["url"], note=f"最高分辨率不足 ({w_px}x{h_px})")
            return None

        cached_partial = False
        if not (local_mp4.is_file() and local_mp4.stat().st_size > 10_000):
            # For long videos (> 75s), try lightweight partial HTTP range download of first 55s first!
            got_partial = False
            if real_dur > 75.0:
                got_partial = _partial_fetch_dash(dash_use, tier, use_tv, local_mp4, start_s=0.0, dur_s=55.0)
                cached_partial = got_partial
            if not got_partial:
                dl_sess = core.new_tv_session() if use_tv else sess
                vt, at, _ = bili_auto.download_streams(dl_sess, dash_use, tier, base)
                try:
                    core.merge(vt, at, str(local_mp4))
                finally:
                    for tmpf in (vt, at):
                        if tmpf and Path(tmpf).is_file():
                            Path(tmpf).unlink(missing_ok=True)

        sub_cues = fetch_cc_subtitle_cues(sess, bvid, cid) if rule.need_speech else []
        out = dict(it)
        out["aid"] = aid
        out["cid"] = cid
        out["duration_sec"] = real_dur
        out["is_tv_clean"] = bool(use_tv)
        out["local_path"] = str(local_mp4)
        out["cached_partial"] = cached_partial
        out["sub_cues"] = sub_cues
        return out
    except (Exception, SystemExit) as exc:
        for ext in (".v.m4s", ".a.m4s"):
            Path(base + ext).unlink(missing_ok=True)
        store.mark_seen(f"bili:{bvid}", "bilibili", category, "rejected_meta", it["title"], it["mid"], it["url"], note=f"下载失败: {exc}")
        return None


def collect_and_download_candidates(
    category: str,
    rule: CategoryRule,
    store: SourcingStore,
    keywords: list[str] | None = None,
    max_candidates: int = 8,
    min_dur_sec: float = 4.0,
    max_source_dur: float = 600.0,
    cache_dir: Path = CACHE_DIR,
    progress_cb: Callable[[str, int, int], None] | None = None,
) -> list[dict[str, Any]]:
    """Search Bilibili across deep pages & sort orders, filter dupes, and download candidates."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    sess = get_bili_session()
    picked = search_eligible_bili_items(
        sess,
        category,
        rule,
        store,
        keywords=keywords,
        max_candidates=max_candidates,
        min_dur_sec=min_dur_sec,
        max_source_dur=max_source_dur,
        progress_cb=progress_cb,
    )
    downloaded: list[dict[str, Any]] = []
    for idx, it in enumerate(picked, 1):
        if progress_cb:
            progress_cb(f"[{idx}/{len(picked)}] 拉取 {it['bvid']} ({it['title'][:24]})…", idx - 1, len(picked))
        dl = download_single_bili_item(sess, it, category, rule, store, cache_dir=cache_dir)
        if dl is not None:
            downloaded.append(dl)
    return downloaded
