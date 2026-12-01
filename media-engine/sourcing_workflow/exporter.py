"""Batch clip export (with optional 3-stage crop & watermark removal) and ledger writing."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from .bili_search import fetch_exact_bili_range
from .config import CACHE_DIR, DEFAULT_MASTER_XLSX, OUTPUT_DIR, ensure_shared_imports
from .excel_sync import backfill_master_workbook_copy, pick_next_slot, write_export_ledger
from .store import SourcingStore

ensure_shared_imports()

from wm_workflow.config import load_config  # noqa: E402
from wm_workflow.pipeline import run_video_pipeline  # noqa: E402
from wm_workflow.probe import probe_video  # noqa: E402


def _sanitize_name(name: str) -> str:
    cleaned = name
    for ch in '\\/:*?"<>|':
        cleaned = cleaned.replace(ch, "_")
    return cleaned.strip()


def _cut_and_crop(
    ffmpeg_exe: str,
    src: Path,
    dst: Path,
    start_s: float,
    end_s: float,
    crop_box: list[int] | None = None,
    crf: int = 15,
) -> None:
    """Extract [start_s, end_s] cleanly, optionally applying spatial 3-stage border crop."""
    dur = max(0.2, float(end_s) - float(start_s))
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{start_s:.3f}",
        "-i",
        str(src),
        "-t",
        f"{dur:.3f}",
    ]
    if crop_box and len(crop_box) == 4:
        cx, cy, cw, ch = (int(v) & ~1 for v in crop_box)
        if cw >= 64 and ch >= 64:
            cmd += ["-vf", f"crop={cw}:{ch}:{cx}:{cy}"]
    cmd += ["-c:v", "libx264", "-crf", str(int(crf)), "-preset", "veryfast", "-pix_fmt", "yuv420p"]
    kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    res = subprocess.run([*cmd, "-c:a", "copy", "-movflags", "+faststart", str(dst)], capture_output=True, text=True, **kw)
    if res.returncode != 0:
        res2 = subprocess.run(
            [*cmd, "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst)],
            capture_output=True,
            text=True,
            **kw,
        )
        if res2.returncode != 0:
            raise RuntimeError(f"FFmpeg 裁剪导出失败: {(res2.stderr or res.stderr).strip()}")
    if not dst.is_file() or dst.stat().st_size == 0:
        raise RuntimeError("切片导出文件为空，请检查开始/结束时间是否超出视频长度")


def export_approved_candidates(
    store: SourcingStore,
    candidate_ids: list[str] | None = None,
    category_filter: str | None = None,
    cat_stats_map: dict[str, dict[str, Any]] | None = None,
    out_root: Path = OUTPUT_DIR,
    master_xlsx: Path | str | None = DEFAULT_MASTER_XLSX,
    crf: int = 15,
) -> dict[str, Any]:
    """Export approved (or specified) candidates into <out_root>/<category>/<category><serial>.mp4 + ledger."""
    cfg = load_config()
    ffmpeg_exe = cfg["tools"]["ffmpeg_resolved"]
    ffprobe_exe = cfg["tools"]["ffprobe_resolved"]

    if candidate_ids:
        targets = [store.get_candidate(cid) for cid in candidate_ids]
        targets = [c for c in targets if c is not None]
    else:
        targets = store.list_candidates(category=category_filter, review_status="approved", limit=500)

    exported_items: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for c in targets:
        cid = c["id"]
        cat = c["category"]
        src = Path(c["local_path"])
        crop_box = c.get("crop_box")
        start_s = float(c.get("suggested_start") or 0.0)
        end_s = float(c.get("suggested_end") or 0.0)
        if end_s <= start_s:
            errors.append({"id": cid, "error": f"结束时间 ({end_s}) 必须大于开始时间 ({start_s})"})
            continue

        range_tmp_path: Path | None = None
        cut_src = src
        cut_start = start_s
        cut_end = end_s

        # If source was a 55s partial preview and user requested timestamp beyond cached end, fetch range on-demand
        need_refetch = not src.is_file()
        if not need_refetch:
            try:
                src_meta = probe_video(src, ffprobe_exe)
                if end_s > src_meta.duration + 0.4:
                    need_refetch = True
            except Exception:
                need_refetch = True

        if need_refetch and c.get("platform") == "bilibili" and str(c.get("source_key", "")).startswith("bili:BV"):
            bvid = c["source_key"].split(":", 1)[1]
            range_tmp_path = out_root / f"._range_{cid}.mp4"
            s0 = max(0.0, start_s - 1.5)
            min_res = int((c.get("metrics") or {}).get("height") or 720)
            if fetch_exact_bili_range(bvid, start_s, end_s, range_tmp_path, min_res=min_res):
                cut_src = range_tmp_path
                cut_start = start_s - s0
                cut_end = end_s - s0
            else:
                range_tmp_path.unlink(missing_ok=True)
                range_tmp_path = None

        if not cut_src.is_file():
            errors.append({"id": cid, "error": f"缓存原片不存在且在线按需拉取失败: {src}"})
            continue

        used_local, _ = store.get_used_serials_and_buckets(cat)
        serial = int(c.get("serial_no") or 0)
        if serial <= 0 or serial in used_local:
            stat = (cat_stats_map or {}).get(cat)
            serial = pick_next_slot(stat, used_local, c["duration_bucket"])

        safe_cat = _sanitize_name(cat)
        cat_dir = out_root / safe_cat
        final_path = cat_dir / f"{safe_cat}{serial}.mp4"

        try:
            need_wm = bool(c.get("has_watermark")) and not bool(c.get("is_tv_clean"))
            wm_qa_info: dict[str, Any] | None = None
            if need_wm:
                tmp_clip = cat_dir / f"._tmp_{cid}.mp4"
                _cut_and_crop(ffmpeg_exe, cut_src, tmp_clip, cut_start, cut_end, crop_box=crop_box, crf=12)
                try:
                    wm_box = tuple(int(x) for x in c["wm_box"]) if (c.get("wm_box") and not crop_box) else None
                    # Always let full-resolution calibration pick optimal route (avoid stale quick-preview route)
                    res_wm = run_video_pipeline(
                        input_path=tmp_clip,
                        output_path=final_path,
                        mode="auto",
                        manual_box=None,
                        crf=crf,
                        run_qa_check=True,
                        copy_if_clean=True,
                    )
                    used_manual = False
                    if res_wm.status in ("copied", "skipped_no_watermark") and wm_box is not None:
                        used_manual = True
                        res_wm = run_video_pipeline(
                            input_path=tmp_clip,
                            output_path=final_path,
                            mode="auto",
                            manual_box=wm_box,
                            crf=crf,
                            run_qa_check=True,
                            copy_if_clean=True,
                        )
                    # Safety retry: if QA failed, retry once with LaMa (+ manual_box if available)
                    if res_wm.qa and not res_wm.qa.get("passed", True):
                        retry_box = wm_box if (wm_box is not None and not used_manual) else None
                        if res_wm.route_used != "lama" or retry_box is not None:
                            res_retry = run_video_pipeline(
                                input_path=tmp_clip,
                                output_path=final_path,
                                mode="lama",
                                manual_box=retry_box,
                                crf=crf,
                                run_qa_check=True,
                                copy_if_clean=True,
                            )
                            if res_retry.qa and (
                                res_retry.qa.get("passed", False)
                                or res_retry.qa.get("dst_wm_corr_mean", 1.0) < res_wm.qa.get("dst_wm_corr_mean", 1.0)
                            ):
                                res_wm = res_retry
                    wm_qa_info = res_wm.qa
                finally:
                    tmp_clip.unlink(missing_ok=True)
            else:
                _cut_and_crop(ffmpeg_exe, cut_src, final_path, cut_start, cut_end, crop_box=crop_box, crf=crf)

            if wm_qa_info and not wm_qa_info.get("passed", True):
                errors.append(
                    {
                        "id": cid,
                        "error": (
                            f"去水印 QA 未通过 (corr={wm_qa_info.get('dst_wm_corr_mean')}, "
                            f"flagged={wm_qa_info.get('flagged_frames')})，请人工检查: {final_path}"
                        ),
                    }
                )
                continue

            updated = store.update_candidate_decision(
                cid,
                review_status="exported",
                serial_no=serial,
                export_path=str(final_path),
            )
            store.mark_seen(
                c["source_key"],
                c.get("platform", "bilibili"),
                cat,
                "exported",
                title=c["title"],
                author_id=c["author_id"],
                url=c["url"],
                phash=c.get("phash", ""),
                note=f"序号 {serial} ({c['duration_bucket']})",
            )
            if updated:
                updated["export_url"] = f"{c['url']}?t={start_s:.1f}" if "?" not in c["url"] else c["url"]
                exported_items.append(updated)
        except Exception as exc:
            errors.append({"id": cid, "error": str(exc)})
        finally:
            if range_tmp_path is not None:
                range_tmp_path.unlink(missing_ok=True)

    all_exported = store.list_candidates(category=category_filter, review_status="exported", limit=2000)
    for r in all_exported:
        st = float(r.get("suggested_start") or 0.0)
        r["export_url"] = f"{r['url']}?t={st:.1f}" if "?" not in r["url"] else r["url"]

    csv_path = out_root / "export_ledger.csv"
    xlsx_path = out_root / "export_ledger.xlsx"
    backfill_path: Path | None = None
    if all_exported:
        write_export_ledger(all_exported, csv_path, xlsx_path)
        if master_xlsx and Path(master_xlsx).is_file():
            backfill_path = backfill_master_workbook_copy(
                master_xlsx, all_exported, out_root / f"{Path(master_xlsx).stem}_自动回填.xlsx"
            )

    return {
        "exported_count": len(exported_items),
        "exported": exported_items,
        "errors": errors,
        "ledger_csv": str(csv_path) if all_exported else "",
        "ledger_xlsx": str(xlsx_path) if all_exported else "",
        "backfill_xlsx": str(backfill_path) if backfill_path else "",
    }


def cleanup_cache_files(store: SourcingStore, cache_dir: Path = CACHE_DIR) -> dict[str, Any]:
    """Delete cached video files for rejected, skipped, or already-exported sources."""
    active_paths = {
        str(Path(c["local_path"]).resolve())
        for c in store.list_candidates(limit=5000)
        if c.get("local_path") and c.get("review_status") in ("pending", "approved")
    }
    removed = 0
    freed_bytes = 0
    if cache_dir.is_dir():
        for p in cache_dir.iterdir():
            if not p.is_file():
                continue
            try:
                if str(p.resolve()) not in active_paths:
                    sz = p.stat().st_size
                    p.unlink(missing_ok=True)
                    removed += 1
                    freed_bytes += sz
            except OSError:
                pass
    return {"removed_files": removed, "freed_mb": round(freed_bytes / 1048576, 2)}
