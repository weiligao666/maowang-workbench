"""High-level coordinator uniting master Excel sync, B站 sourcing, hard QA, and export."""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from .bili_search import (
    download_single_bili_item,
    get_bili_session,
    search_eligible_bili_items,
)
from .config import BUCKET_ORDER, CACHE_DIR, DEFAULT_MASTER_XLSX, DURATION_BUCKETS, ensure_runtime_dirs
from .excel_sync import extract_source_identity, parse_master_workbook, pick_next_slot
from .exporter import export_approved_candidates
from .inspector import inspect_candidate
from .rules import DEFAULT_RULES, CategoryRule, get_rule
from .store import SourcingStore

_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".flv"}


def sync_master_and_get_summary(
    xlsx_path: Path | str | None = DEFAULT_MASTER_XLSX,
    store: SourcingStore | None = None,
    collector: str | None = None,
) -> dict[str, Any]:
    """Import master Excel dedup keys into SQLite and compute remaining category quotas."""
    ensure_runtime_dirs()
    st = store or SourcingStore()
    cat_stats: dict[str, dict[str, Any]] = {}
    imported = 0

    xp = Path(xlsx_path) if xlsx_path else DEFAULT_MASTER_XLSX
    if xp.is_file():
        seeds, cat_stats = parse_master_workbook(xp, collector=collector)
        imported = st.bulk_upsert_master_sources(seeds)
    else:
        for cname, rule in DEFAULT_RULES.items():
            cat_stats[cname] = {
                "category": cname,
                "sheet": rule.group,
                "target_total": rule.target_total,
                "filled_urls": 0,
                "passed": 0,
                "rework": 0,
                "empty_slots": rule.target_total,
                "vacant_serials": list(range(1, rule.target_total + 1)),
                "bucket_filled": {b: 0 for b in BUCKET_ORDER},
                "bucket_vacant": {b: [] for b in BUCKET_ORDER},
                "bucket_target": {b: rule.target_total // 4 for b in BUCKET_ORDER},
                "needed_total": rule.target_total,
                "bucket_needed": {b: rule.target_total // 4 for b in BUCKET_ORDER},
                "top_needed_bucket": "10-20s",
            }

    # Merge local exported counts into vacancy computation
    categories_out: list[dict[str, Any]] = []
    for cname, rule in DEFAULT_RULES.items():
        cs = cat_stats.get(cname) or {
            "category": cname,
            "sheet": rule.group,
            "target_total": rule.target_total,
            "filled_urls": 0,
            "passed": 0,
            "rework": 0,
            "empty_slots": rule.target_total,
            "vacant_serials": list(range(1, rule.target_total + 1)),
            "bucket_filled": {b: 0 for b in BUCKET_ORDER},
            "bucket_vacant": {b: [] for b in BUCKET_ORDER},
            "bucket_target": {b: rule.target_total // 4 for b in BUCKET_ORDER},
            "needed_total": rule.target_total,
            "bucket_needed": {b: rule.target_total // 4 for b in BUCKET_ORDER},
            "top_needed_bucket": "10-20s",
        }
        used_local, b_local = st.get_used_serials_and_buckets(cname)
        b_needed = {}
        for b in BUCKET_ORDER:
            b_needed[b] = max(0, cs["bucket_target"][b] - cs["bucket_filled"][b] - b_local.get(b, 0))
        top_b = max(BUCKET_ORDER, key=lambda b: b_needed[b])
        categories_out.append(
            {
                "category": cname,
                "group": rule.group,
                "target_total": cs["target_total"],
                "passed": cs["passed"],
                "rework": cs["rework"],
                "filled_urls": cs["filled_urls"],
                "local_exported": sum(b_local.values()),
                "needed_total": max(0, cs["needed_total"] - sum(b_local.values())),
                "bucket_needed": b_needed,
                "top_needed_bucket": top_b,
                "default_keywords": rule.search_keywords,
                "audit_tips": rule.audit_tips,
                "exemptions": {
                    "static": rule.allow_static_image,
                    "audio_only": rule.allow_audio_only,
                    "low_fi": rule.allow_low_fi,
                },
            }
        )

    return {
        "xlsx_path": str(xp) if xp.is_file() else "",
        "newly_imported_dedup": imported,
        "store_stats": st.stats_overview(),
        "categories": categories_out,
        "cat_stats_map": cat_stats,
    }


def _evaluate_and_store_candidate(
    it: dict[str, Any],
    category: str,
    rule: CategoryRule,
    eff_bucket: str,
    cat_stat: dict[str, Any] | None,
    reserved_serials: set[int],
    serial_lock: threading.Lock,
    store: SourcingStore,
) -> dict[str, Any]:
    """Run hard QA + pHash cluster dedup + assign serial slot and persist candidate row."""
    cid = uuid.uuid4().hex[:12]
    rep = inspect_candidate(
        it["local_path"],
        rule=rule,
        target_bucket=eff_bucket,
        sub_cues=it.get("sub_cues"),
        preview_id=cid,
    )

    with serial_lock:
        if rep.qa_passed and rep.phash:
            dup = store.find_similar_phash(category, rep.phash, max_hamming=6)
            if dup:
                rep.qa_passed = False
                rep.reject_reason = f"画面结构与同批/已选视频高度相似 ({dup['source_key']})"

        serial_no = 0
        if rep.qa_passed:
            serial_no = pick_next_slot(cat_stat, reserved_serials, rep.duration_bucket)
            reserved_serials.add(serial_no)
            store.mark_seen(
                it["source_key"],
                it.get("platform", "bilibili"),
                category,
                "pending_review",
                title=it["title"],
                author_id=it.get("author_id", ""),
                url=it["url"],
                phash=rep.phash,
            )
        else:
            store.mark_seen(
                it["source_key"],
                it.get("platform", "bilibili"),
                category,
                "rejected_qa",
                title=it["title"],
                author_id=it.get("author_id", ""),
                url=it["url"],
                phash=rep.phash,
                note=rep.reject_reason,
            )

    cand_record = {
        "id": cid,
        "category": category,
        "duration_bucket": rep.duration_bucket,
        "platform": it.get("platform", "bilibili"),
        "source_key": it["source_key"],
        "url": it["url"],
        "title": it["title"],
        "author_id": it.get("author_id", ""),
        "author_name": it.get("author", ""),
        "duration_sec": float(it.get("duration_sec") or rep.duration_sec),
        "is_tv_clean": bool(it.get("is_tv_clean", False)),
        "local_path": it["local_path"],
        "preview_path": rep.preview_path,
        "qa_passed": rep.qa_passed,
        "reject_reason": rep.reject_reason,
        "metrics": rep.to_metrics_dict(),
        "suggested_start": rep.suggested_start,
        "suggested_end": rep.suggested_end,
        "crop_box": rep.crop_box,
        "has_watermark": rep.has_watermark,
        "wm_corner": rep.wm_corner,
        "wm_box": rep.wm_box,
        "wm_route": rep.wm_route,
        "phash": rep.phash,
        "serial_no": serial_no,
        "review_status": "pending" if rep.qa_passed else "rejected_qa",
        "export_path": "",
    }
    store.upsert_candidate(cand_record)
    return cand_record


def run_batch_search_and_inspect(
    category: str,
    target_bucket: str = "auto",
    keywords: list[str] | None = None,
    count: int = 5,
    xlsx_path: Path | str | None = DEFAULT_MASTER_XLSX,
    store: SourcingStore | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    collector: str | None = None,
    serial_overrides: list[int] | None = None,
) -> dict[str, Any]:
    """Pipelined search, partial download, and hard-QA inspection for Bilibili candidates."""
    ensure_runtime_dirs()
    st = store or SourcingStore()
    summary = sync_master_and_get_summary(xlsx_path=xlsx_path, store=st, collector=collector)
    cat_stat = summary["cat_stats_map"].get(category)
    rule: CategoryRule = get_rule(category)

    eff_bucket = target_bucket
    if not eff_bucket or eff_bucket == "auto":
        eff_bucket = (cat_stat or {}).get("top_needed_bucket") or "10-20s"
    bmin, _ = DURATION_BUCKETS.get(eff_bucket, (4.0, 10.0))

    if serial_overrides:
        cat_stat = dict(cat_stat or {})
        bv = dict(cat_stat.get("bucket_vacant") or {})
        bv[eff_bucket] = list(serial_overrides) + list(bv.get(eff_bucket) or [])
        cat_stat["bucket_vacant"] = bv
        cat_stat["vacant_serials"] = list(serial_overrides) + list(cat_stat.get("vacant_serials") or [])

    sess = get_bili_session()
    picked = search_eligible_bili_items(
        sess,
        category,
        rule,
        st,
        keywords=keywords,
        max_candidates=max(1, min(20, int(count))),
        min_dur_sec=max(4.5, bmin + 2.5),
        progress_cb=progress_cb,
    )

    used_local, _ = st.get_used_serials_and_buckets(category)
    existing_pending = st.list_candidates(category=category, review_status="pending", limit=200)
    reserved_serials = set(used_local) | {int(c.get("serial_no") or 0) for c in existing_pending if c.get("serial_no")}
    serial_lock = threading.Lock()

    passed_cands: list[dict[str, Any]] = []
    rejected_cands: list[dict[str, Any]] = []
    dl_count = 0

    if picked:
        # Overlap DASH downloads (2 threads) with inspection (2 threads) for 35-50% faster batch completion
        with ThreadPoolExecutor(max_workers=2) as dl_ex, ThreadPoolExecutor(max_workers=2) as qa_ex:
            dl_futs = {
                dl_ex.submit(download_single_bili_item, sess, it, category, rule, st, CACHE_DIR): it
                for it in picked
            }
            qa_futs = []
            done_dl = 0
            for fut in as_completed(dl_futs):
                done_dl += 1
                dl_item = fut.result()
                if dl_item is None:
                    continue
                dl_count += 1
                dl_item["source_key"] = f"bili:{dl_item['bvid']}"
                dl_item["platform"] = "bilibili"
                dl_item["author_id"] = dl_item.get("mid", "")
                if progress_cb:
                    progress_cb(
                        f"[{done_dl}/{len(picked)}] 拉取完成，并行体检与切片 {dl_item['bvid']}…",
                        done_dl - 1,
                        len(picked),
                    )
                qa_futs.append(
                    qa_ex.submit(
                        _evaluate_and_store_candidate,
                        dl_item,
                        category,
                        rule,
                        eff_bucket,
                        cat_stat,
                        reserved_serials,
                        serial_lock,
                        st,
                    )
                )

            for qf in as_completed(qa_futs):
                cand_record = qf.result()
                if cand_record["qa_passed"]:
                    passed_cands.append(cand_record)
                else:
                    rejected_cands.append(cand_record)

    return {
        "category": category,
        "target_bucket": eff_bucket,
        "downloaded": dl_count,
        "passed_count": len(passed_cands),
        "rejected_count": len(rejected_cands),
        "passed": passed_cands,
        "rejected": rejected_cands,
    }


def ingest_local_videos_for_sourcing(
    category: str,
    input_path: Path | str,
    target_bucket: str = "auto",
    source_urls: list[str] | None = None,
    xlsx_path: Path | str | None = DEFAULT_MASTER_XLSX,
    store: SourcingStore | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    collector: str | None = None,
) -> dict[str, Any]:
    """Ingest external/local videos (e.g. Douyin/Kuaishou downloaded by 魔王工作台) into sourcing QA & review."""
    ensure_runtime_dirs()
    st = store or SourcingStore()
    summary = sync_master_and_get_summary(xlsx_path=xlsx_path, store=st, collector=collector)
    cat_stat = summary["cat_stats_map"].get(category)
    rule: CategoryRule = get_rule(category)

    eff_bucket = target_bucket
    if not eff_bucket or eff_bucket == "auto":
        eff_bucket = (cat_stat or {}).get("top_needed_bucket") or "10-20s"

    p = Path(str(input_path).strip().strip('"'))
    files: list[Path] = []
    if p.is_file() and p.suffix.lower() in _VIDEO_EXTS:
        files = [p]
    elif p.is_dir():
        files = sorted(f for f in p.glob("*") if f.is_file() and f.suffix.lower() in _VIDEO_EXTS)[:30]
    else:
        raise FileNotFoundError(f"本地导入路径不存在或无支持视频: {p}")

    used_local, _ = st.get_used_serials_and_buckets(category)
    existing_pending = st.list_candidates(category=category, review_status="pending", limit=200)
    reserved_serials = set(used_local) | {int(c.get("serial_no") or 0) for c in existing_pending if c.get("serial_no")}
    serial_lock = threading.Lock()

    passed_cands: list[dict[str, Any]] = []
    rejected_cands: list[dict[str, Any]] = []
    skipped_dups = 0

    for idx, fpath in enumerate(files, 1):
        url_hint = (source_urls[idx - 1].strip() if source_urls and idx - 1 < len(source_urls) else "")
        if url_hint:
            plat, sk = extract_source_identity(url_hint)
            if sk and st.is_source_seen(sk):
                skipped_dups += 1
                continue
        else:
            plat = "local"
            sk = f"local:{fpath.stem}"
            url_hint = str(fpath)

        if progress_cb:
            progress_cb(f"[{idx}/{len(files)}] 体检本地/外部视频: {fpath.name}…", idx - 1, len(files))

        item = {
            "source_key": sk,
            "platform": plat,
            "url": url_hint,
            "title": fpath.stem,
            "author_id": "",
            "author": "本地/抖快导入",
            "local_path": str(fpath),
            "is_tv_clean": False,
        }
        cand = _evaluate_and_store_candidate(
            item, category, rule, eff_bucket, cat_stat, reserved_serials, serial_lock, st
        )
        if cand["qa_passed"]:
            passed_cands.append(cand)
        else:
            rejected_cands.append(cand)

    return {
        "category": category,
        "target_bucket": eff_bucket,
        "imported_total": len(files),
        "skipped_dups": skipped_dups,
        "passed_count": len(passed_cands),
        "rejected_count": len(rejected_cands),
        "passed": passed_cands,
        "rejected": rejected_cands,
    }


def export_by_ids_or_approved(
    candidate_ids: list[str] | None = None,
    category: str | None = None,
    xlsx_path: Path | str | None = DEFAULT_MASTER_XLSX,
    store: SourcingStore | None = None,
    crf: int = 15,
    collector: str | None = None,
) -> dict[str, Any]:
    """Export approved candidates using exact vacant master sheet slots and create backfilled workbook copy."""
    st = store or SourcingStore()
    xp = Path(xlsx_path) if xlsx_path else DEFAULT_MASTER_XLSX
    summary = sync_master_and_get_summary(xlsx_path=xp, store=st, collector=collector)
    return export_approved_candidates(
        store=st,
        candidate_ids=candidate_ids,
        category_filter=category,
        cat_stats_map=summary["cat_stats_map"],
        master_xlsx=xp,
        crf=crf,
    )
