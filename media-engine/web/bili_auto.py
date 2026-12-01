#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bili_auto.py —— B站 URL / 本地视频 → 无水印高清成品（集成 Temporal+LaMa 智能路由与 QA 质检）

  python bili_auto.py https://www.bilibili.com/video/BV1xx411c7mD
  python bili_auto.py BV1xx411c7mD -q 80                 # 指定 1080P
  python bili_auto.py "D:\\视频\\Videos\\11月16日.mp4"   # 本地视频直接去水印
  python bili_auto.py "D:\\视频\\Videos\\待处理" -r      # 本地目录批量去水印
  python bili_auto.py "D:\\视频\\Videos\\11月16日.mp4" --inspect  # 仅检测水印与路由

流程：
  1. B站链接 → 解析(BV/av/ep/b23短链) → DASH video+audio 下载 → ffmpeg -c copy 合并
     或 本地视频/目录 → 直接进入检测
  2. 集成 wm_workflow：四角亮/暗双极性检测 + Alpha 标定 + 位移分析
  3. 自动路由：镜头移动→时域 Homography+DIS光流+谐波校正+LaMa兜底；静态/纯不透明→LaMa 语义修复
  4. 无锁 FFmpeg 封装（保留原音频与色彩参数） + 自动 QA 质检对比图
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

import requests

import bili_dl as core
import wm_bridge

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL = os.path.join(HERE, "models", "lama_fp32.onnx")
DEFAULT_COOKIE = os.path.join(HERE, "cookie_v.txt")

QN_ALIAS = {"best": 127, "8k": 127, "4k": 120, "1080p+": 112, "1080p": 80,
            "720p": 64, "480p": 32, "360p": 16}


# ─────────────────────────── URL 解析 ───────────────────────────
def resolve(url: str, s: requests.Session):
    """把各种 B站 链接/裸号解析成 (kind, payload, part)"""
    u = url.strip()
    if u.startswith("BV") or u.startswith("bv"):
        return ("video", u, 1)
    if re.match(r"^av\d+$", u, re.I):
        return ("video", u, 1)

    # 短链
    if "b23.tv" in u:
        try:
            r = s.head(u, allow_redirects=True, timeout=20)
            u = r.url
        except Exception:
            r = s.get(u, allow_redirects=True, timeout=20)
            u = r.url
        print(f"  短链 → {u}")

    m = re.search(r"ep(\d+)", u)
    if m and "bangumi" in u:
        return ("bangumi", "ep" + m.group(1), 1)
    m = re.search(r"(BV[0-9A-Za-z]{10})", u)
    if m:
        p = re.search(r"[?&]p=(\d+)", u)
        return ("video", m.group(1), int(p.group(1)) if p else 1)
    m = re.search(r"[?&]aid=(\d+)", u)
    if m:
        return ("video", "av" + m.group(1), 1)
    raise SystemExit(f"认不出的链接: {url}")


# ─────────────────────────── 画质 ───────────────────────────
def probe(s, kind, payload, part):
    if kind == "bangumi":
        info = core.bangumi_info(s, payload)
        return info, info["cid"]
    if payload.lower().startswith("av"):
        r = s.get(f"{core.API}/x/web-interface/view",
                  params={"aid": payload[2:]}, timeout=15).json()
        bv = (r.get("data") or {}).get("bvid")
        if not bv:
            raise SystemExit("av 号解析失败")
        payload = bv
    info = core.video_info(s, payload)
    pages = info["pages"]
    idx = max(0, min(part - 1, len(pages) - 1))
    return info, pages[idx]["cid"]


def get_dash(s, kind, payload, bvid, cid, ep_id=None):
    if kind == "bangumi":
        data = core.pgc_playurl(s, ep_id, cid, 127)
    else:
        data = core.playurl(s, bvid, cid, 127)
    return data.get("dash") or {}


def probe_tv_clean(aid, cid, qn: int = 127) -> dict:
    """Safely probe Bilibili TV endpoint for watermark-free (e.g. 100070) streams."""
    if not aid or not cid:
        return {
            "has_clean": False,
            "clean_qns": [],
            "clean_dash": {},
            "accept_watermark": [],
            "accept_quality": [],
        }
    try:
        tv_data = core.tv_playurl(int(aid), int(cid), qn=qn)
        return core.extract_tv_clean_info(tv_data)
    except Exception:  # noqa: BLE001
        return {
            "has_clean": False,
            "clean_qns": [],
            "clean_dash": {},
            "accept_watermark": [],
            "accept_quality": [],
        }


def list_tiers(dash):
    """去重列出可用档位，按画质降序（同画质优先 AVC，其次码率）"""
    best = {}
    for v in dash.get("video") or []:
        q = v["id"]
        cur = best.get(q)
        is_avc = "avc" in (v.get("codecs") or "")
        cur_avc = bool(cur and "avc" in (cur.get("codecs") or ""))
        score = (1 if is_avc else 0, v.get("bandwidth", 0))
        cur_score = (1 if cur_avc else 0, cur.get("bandwidth", 0)) if cur else (-1, -1)
        if score > cur_score:
            best[q] = v
    rows = sorted(best.values(), key=lambda x: -x["id"])
    return rows


def list_combined_tiers(web_dash: dict, tv_clean: dict | None = None) -> list[dict]:
    """Merge TV watermark-free tiers (preferred where available) with Web DASH tiers."""
    web_rows = list_tiers(web_dash or {})
    tv_dash = (tv_clean or {}).get("clean_dash") or {}
    tv_rows = list_tiers(tv_dash) if (tv_clean or {}).get("has_clean") else []
    tv_by_qn = {int(r["id"]): r for r in tv_rows}
    web_by_qn = {int(r["id"]): r for r in web_rows}

    merged = []
    for q in sorted(set(tv_by_qn) | set(web_by_qn), reverse=True):
        if q in tv_by_qn:
            row = dict(tv_by_qn[q])
            row["_source"] = "tv_clean"
            row["_clean"] = True
            u = row.get("base_url") or row.get("baseUrl") or ""
            row["_stream_id"] = core.stream_id_from_url(u) or "100070"
        else:
            row = dict(web_by_qn[q])
            row["_source"] = "web"
            row["_clean"] = False
            u = row.get("base_url") or row.get("baseUrl") or ""
            row["_stream_id"] = core.stream_id_from_url(u)
        merged.append(row)
    return merged


def select_download_source(web_dash: dict, tv_clean: dict | None, want_qn: int):
    """Select the best tier and return (dash_to_use, tier_row, use_tv_clean)."""
    rows = list_combined_tiers(web_dash, tv_clean)
    if not rows:
        return None, None, False
    clean_rows = [r for r in rows if r.get("_clean")]
    if want_qn == 127 and clean_rows:
        tier = clean_rows[0]
    else:
        exact = [r for r in rows if r["id"] == want_qn]
        if exact:
            tier = exact[0]
        else:
            lower = [r for r in rows if r["id"] <= want_qn]
            tier = lower[0] if lower else (clean_rows[0] if clean_rows else rows[0])
    use_tv = bool(tier.get("_clean") and (tv_clean or {}).get("clean_dash"))
    dash = tv_clean["clean_dash"] if use_tv else web_dash
    return dash, tier, use_tv


def pick_tier(rows, want, interactive):
    if want and want != "ask":
        qn = QN_ALIAS.get(want.lower(), None)
        if qn is None:
            qn = int(want)
        exact = [r for r in rows if r["id"] == qn]
        if exact:
            return exact[0]
        lower = [r for r in rows if r["id"] <= qn]
        return (max(lower, key=lambda x: x["id"]) if lower else rows[0])
    if interactive and sys.stdin.isatty() and len(rows) > 1:
        print("\n  可用画质:")
        for i, r in enumerate(rows, 1):
            print("    [%d] %-8s %dx%d  %5dk  %s"
                  % (i, core.QUALITY.get(r["id"], r["id"]), r.get("width"),
                     r.get("height"), r.get("bandwidth", 0) // 1000,
                     r.get("codecs", "")))
        sel = input("  选择 [1-%d，回车取最高]: " % len(rows)).strip()
        if sel.isdigit() and 1 <= int(sel) <= len(rows):
            return rows[int(sel) - 1]
    return rows[0]


def download_streams(s, dash, tier, base, cb_v=None, cb_a=None):
    videos = [v for v in (dash.get("video") or []) if v["id"] == tier["id"]]
    # 同档位多编码时优先 AVC
    avc = [v for v in videos if "avc" in (v.get("codecs") or "")]
    v = max(avc or videos, key=lambda x: x.get("bandwidth", 0))
    audios = dash.get("audio") or []
    a = max(audios, key=lambda x: x.get("bandwidth", 0)) if audios else None

    print(f"  已选: {core.QUALITY.get(v['id'], v['id'])} "
          f"{v.get('width')}x{v.get('height')} {v.get('codecs')} "
          f"{v.get('bandwidth', 0)//1000}kbps")

    def urls(st):
        return [x for x in ([st.get("baseUrl") or st.get("base_url")] +
                            list(st.get("backupUrl") or st.get("backup_url") or [])) if x]

    vt, at = base + ".v.m4s", base + ".a.m4s"
    core.download(s, urls(v), vt, cb=cb_v)
    if a:
        core.download(s, urls(a), at, cb=cb_a)
    return vt, at, v


# ─────────────────────────── 水印检测与修复（接入 wm_workflow） ───────────────────────────
def detect_watermark(path, verbose=True):
    """调用 wm_workflow 四角亮/暗双极性检测，返回 (x, y, w, h) 或 None"""
    info = wm_bridge.inspect_video(path)
    ana = info["analysis"]
    if not ana.get("detected"):
        if verbose:
            print("  水印检测: 未发现（画面四角无稳定水印结构）")
        return None
    box = tuple(ana["box"])
    if verbose:
        print(
            f"  水印检测: {ana['corner']} 角 ({ana['polarity']}) box={box} "
            f"| 半透明={ana['is_semitransparent']} | 位移={ana['pan_range_px']}px "
            f"| 推荐路线={ana['recommended_route']}"
        )
    return box


def fix_video(src, dst, box=None, mode="auto", crf=17, preset="medium",
              run_qa=True, on_progress=None):
    """调用 wm_workflow 执行 Temporal+LaMa 混合修复、无锁 FFmpeg 封装与 QA 质检"""
    def _cb(stage, cur, total):
        if on_progress:
            on_progress(stage, cur, total)
        elif cur == total or cur % 50 == 0:
            print(f"    [{stage}] {cur}/{total}", flush=True)

    return wm_bridge.run_watermark_workflow(
        input_path=src,
        output_path=dst,
        mode=mode,
        box=tuple(box) if box else None,
        crf=crf,
        preset=preset,
        run_qa_check=run_qa,
        progress_cb=_cb,
    )


def _print_qa(res):
    qa = res.qa
    if not qa:
        return
    print(
        f"  QA 质检: passed={qa['passed']} | "
        f"轮廓相关性 {qa['src_wm_corr_mean']} -> {qa['dst_wm_corr_mean']} | "
        f"边缘比 {qa['src_edge_ratio_mean']} -> {qa['dst_edge_ratio_mean']}"
    )
    if qa.get("verify_sheet_path"):
        print(f"  质检对比图: {qa['verify_sheet_path']}")


# ─────────────────────────── 主流程 ───────────────────────────
def handle_local_file(path_str, args):
    p = Path(path_str).resolve()
    print(f"\n=== 本地视频: {p}")
    box = tuple(args.box) if args.box else None
    if args.inspect:
        info = wm_bridge.inspect_video(p, box=box)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return

    out_p = None
    if args.outdir and args.outdir != "out":
        out_dir = Path(args.outdir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        out_p = out_dir / f"{p.stem}_无水印.mp4"

    res = wm_bridge.run_watermark_workflow(
        input_path=p,
        output_path=out_p,
        mode=args.mode,
        box=box,
        crf=args.crf,
        preset=args.preset,
        run_qa_check=not args.no_qa,
        progress_cb=lambda st, c, tot: print(f"    [{st}] {c}/{tot}", flush=True) if (c == tot or c % 50 == 0) else None,
    )
    if res.status == "skipped_no_watermark":
        print("  无水印，跳过修复。")
        return
    print(f"  路线: {res.route_used} | 用时: {res.elapsed_sec}s | 成品: {res.output_path}")
    _print_qa(res)


def handle_local_dir(dir_str, args):
    d = Path(dir_str).resolve()
    print(f"\n=== 本地目录批量处理: {d} (recursive={args.recursive})")
    out_dir = Path(args.outdir).resolve() if (args.outdir and args.outdir != "out") else None
    results, summary_path = wm_bridge.run_batch_watermark_workflow(
        input_dir=d,
        output_dir=out_dir,
        recursive=args.recursive,
        mode=args.mode,
        crf=args.crf,
        preset=args.preset,
        run_qa_check=not args.no_qa,
        progress_cb=lambda vi, vt, name, st, c, tot: (
            print(f"    [{vi}/{vt} {name}] {st}: {c}/{tot}", flush=True)
            if (c == tot or c % 50 == 0) else None
        ),
    )
    print(f"  批量完成: {len(results)} 个视频 | 汇总: {summary_path}")
    for r in results:
        qa_tag = f"QA={'PASS' if (r.qa and r.qa.get('passed')) else 'CHECK'}" if r.qa else "-"
        print(f"    - {Path(r.input_path).name}: {r.status} ({r.route_used}) {qa_tag} -> {r.output_path}")


def handle_one(url, s, args):
    print(f"\n=== {url}")
    kind, payload, part = resolve(url, s)
    info, cid = probe(s, kind, payload, part)
    bvid = info.get("bvid") or (payload if kind == "video" else "")
    title = info["title"]
    if kind == "video" and len(info.get("pages") or []) > 1:
        p = info["pages"][max(0, min(part - 1, len(info["pages"]) - 1))]
        title += f"_P{p['page']}_{p['part']}"
    print(f"  标题: {title}")
    print(f"  cid: {cid}  bvid: {bvid}")

    web_dash = get_dash(s, kind, payload, bvid, cid,
                        ep_id=info.get("ep_id") if kind == "bangumi" else None)
    tv_clean = probe_tv_clean(info.get("aid"), cid) if (kind == "video" and info.get("aid")) else {
        "has_clean": False, "clean_qns": [], "clean_dash": {}, "accept_watermark": [], "accept_quality": []
    }
    rows = list_combined_tiers(web_dash, tv_clean)
    if not rows:
        print("  !! 没有返回 DASH（可能是互动视频/付费内容）")
        return
    if (not args.q or args.q == "best") and tv_clean.get("has_clean"):
        dash, tier, use_tv_clean = select_download_source(web_dash, tv_clean, 127)
    else:
        tier = pick_tier(rows, args.q, not args.yes)
        dash, tier, use_tv_clean = select_download_source(web_dash, tv_clean, tier["id"])

    os.makedirs(args.outdir, exist_ok=True)
    base = os.path.join(args.outdir, core.safe(title))

    if use_tv_clean:
        sid = tier.get("_stream_id") or "100070"
        print(f"  ✓ 已找到 B站原生无水印源（TV 端 {sid} 流），直接无损下载并跳过 AI 去水印")
        dl_sess = core.new_tv_session()
    else:
        if kind == "video":
            print("  源流探测: 未命中 TV 端无水印源，回落至 Web 原流")
        dl_sess = s

    vt, at, vinfo = download_streams(dl_sess, dash, tier, base)
    raw = base + ".mp4"
    print("  合并…")
    core.merge(vt, at, raw)
    for f in (vt, at):
        if os.path.exists(f):
            os.remove(f)
    print(f"  原片: {raw}  ({os.path.getsize(raw)/1048576:.1f} MB)")

    if use_tv_clean or args.no_fix:
        return
    box = tuple(args.box) if args.box else None
    if args.inspect:
        print(json.dumps(wm_bridge.inspect_video(raw, box=box), ensure_ascii=False, indent=2))
        return

    clean = base + "_clean.mp4"
    res = fix_video(
        raw, clean, box=box, mode=args.mode,
        crf=args.crf, preset=args.preset, run_qa=not args.no_qa,
    )
    if res.status == "skipped_no_watermark":
        print("  无水印，保留原片。")
        return
    print(f"  路线: {res.route_used} | 成品: {res.output_path}  ({os.path.getsize(res.output_path)/1048576:.1f} MB)")
    _print_qa(res)
    if not args.keep_raw and os.path.exists(raw):
        os.remove(raw)
        print("  已删除带水印中间件（--keep-raw 可保留）")


def main():
    ap = argparse.ArgumentParser(description="B站 URL / 本地视频 → 无水印高清成品（支持 Temporal+LaMa 与 QA）")
    ap.add_argument("urls", nargs="+", help="B站链接/BV号/ep号，或本地视频路径/目录")
    ap.add_argument("-q", "--q", default="best",
                    help="画质: best/1080p/720p/480p 或 qn 数字；ask 交互选择")
    ap.add_argument("-o", "--outdir", default="out")
    ap.add_argument("--cookie", default=DEFAULT_COOKIE,
                    help="cookie 文件路径或 'k=v; k=v' 串")
    ap.add_argument("--box", nargs=4, type=int, default=None,
                    metavar=("X", "Y", "W", "H"), help="手动指定水印框，跳过检测")
    ap.add_argument("--mode", choices=["auto", "temporal", "lama", "unblend"], default="auto",
                    help="去水印路线（默认 auto 自动在 Temporal 光流与 LaMa 间路由）")
    ap.add_argument("--inspect", action="store_true", help="仅检测水印位置与推荐路线，不执行修复")
    ap.add_argument("-r", "--recursive", action="store_true", help="本地目录模式递归子目录")
    ap.add_argument("--no-fix", action="store_true", help="只下载，不修水印")
    ap.add_argument("--no-qa", action="store_true", help="跳过 QA 自动质检对比图")
    ap.add_argument("--keep-raw", action="store_true", help="保留带水印原片")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--crf", type=int, default=17)
    ap.add_argument("--preset", default="medium")
    ap.add_argument("--limit", type=int, default=0, help="保留兼容参数")
    ap.add_argument("-y", "--yes", action="store_true", help="不交互，直接取最高画质")
    args = ap.parse_args()

    local_targets = [u for u in args.urls if os.path.exists(u)]
    remote_targets = [u for u in args.urls if not os.path.exists(u)]

    for target in local_targets:
        try:
            if os.path.isdir(target):
                handle_local_dir(target, args)
            else:
                handle_local_file(target, args)
        except Exception as e:  # noqa: BLE001
            print(f"  !! 本地处理失败 ({target}): {e}")

    if not remote_targets:
        return

    ck = None
    if args.cookie:
        if os.path.isfile(args.cookie):
            with open(args.cookie, encoding="utf-8") as f:
                ck = f.read().strip()
        else:
            ck = args.cookie
    s = core.new_session(ck)
    if ck:
        try:
            r = s.get(f"{core.API}/x/web-interface/nav", timeout=15).json()
            d = r.get("data") or {}
            if d.get("isLogin"):
                print(f"登录态: {d.get('uname')}  vip={d.get('vipStatus')}")
            else:
                print("登录态: 未登录（画质上限 480P）")
        except Exception:
            pass

    for u in remote_targets:
        try:
            handle_one(u, s, args)
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"  !! 处理失败: {e}")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
