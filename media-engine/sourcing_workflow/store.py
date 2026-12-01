"""SQLite deduplication, candidate review queue, and export ledger persistence."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .config import DB_PATH


class SourcingStore:
    """Thread-safe SQLite store for source dedup, author caps, and candidate review."""

    def __init__(self, db_path: Path | str = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS seen_sources (
                    source_key TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    author_id TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    phash TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_seen_author_cat
                    ON seen_sources(category, author_id);

                CREATE TABLE IF NOT EXISTS candidates (
                    id TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    duration_bucket TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    author_id TEXT NOT NULL DEFAULT '',
                    author_name TEXT NOT NULL DEFAULT '',
                    duration_sec REAL NOT NULL DEFAULT 0.0,
                    is_tv_clean INTEGER NOT NULL DEFAULT 0,
                    local_path TEXT NOT NULL DEFAULT '',
                    preview_path TEXT NOT NULL DEFAULT '',
                    qa_passed INTEGER NOT NULL DEFAULT 0,
                    reject_reason TEXT NOT NULL DEFAULT '',
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    suggested_start REAL NOT NULL DEFAULT 0.0,
                    suggested_end REAL NOT NULL DEFAULT 0.0,
                    crop_box_json TEXT NOT NULL DEFAULT 'null',
                    has_watermark INTEGER NOT NULL DEFAULT 0,
                    wm_corner TEXT NOT NULL DEFAULT '',
                    wm_box_json TEXT NOT NULL DEFAULT 'null',
                    wm_route TEXT NOT NULL DEFAULT 'auto',
                    phash TEXT NOT NULL DEFAULT '',
                    serial_no INTEGER NOT NULL DEFAULT 0,
                    review_status TEXT NOT NULL DEFAULT 'pending',
                    export_path TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_cand_cat_status
                    ON candidates(category, review_status, qa_passed);
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def bulk_upsert_master_sources(self, rows: list[dict[str, Any]]) -> int:
        """Seed SQLite dedup store from historical rows in the master Excel workbook."""
        now = time.time()
        inserted = 0
        with self._lock:
            cur = self._conn.cursor()
            for r in rows:
                sk = r["source_key"]
                existing = cur.execute(
                    "SELECT status FROM seen_sources WHERE source_key=?", (sk,)
                ).fetchone()
                if existing is not None:
                    continue
                cur.execute(
                    """
                    INSERT INTO seen_sources
                      (source_key, platform, category, status, title, author_id, url, phash, note, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                    """,
                    (
                        sk,
                        r.get("platform", ""),
                        r.get("category", ""),
                        r.get("status", "master_sheet"),
                        r.get("title", ""),
                        r.get("author_id", ""),
                        r.get("url", ""),
                        r.get("note", ""),
                        now,
                    ),
                )
                inserted += 1
            self._conn.commit()
        return inserted

    def is_source_seen(self, source_key: str) -> str | None:
        """Return existing status if source_key was already processed/imported, else None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM seen_sources WHERE source_key=?", (source_key,)
            ).fetchone()
            return str(row["status"]) if row else None

    def count_author_in_category(self, category: str, author_id: str) -> int:
        """Count non-rejected sources already queued/exported for this author in a category."""
        if not author_id:
            return 0
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM (
                    SELECT source_key FROM seen_sources
                    WHERE category=? AND author_id=? AND status IN ('exported', 'master_sheet')
                    UNION
                    SELECT source_key FROM candidates
                    WHERE category=? AND author_id=? AND review_status IN ('pending', 'approved', 'exported')
                      AND qa_passed=1
                )
                """,
                (category, author_id, category, author_id),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def find_similar_phash(self, category: str, phash_hex: str, max_hamming: int = 8) -> dict[str, Any] | None:
        """Check if an already-kept candidate/export in this category looks visually near-identical."""
        if not phash_hex:
            return None
        try:
            target = int(phash_hex, 16)
        except ValueError:
            return None
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, source_key, title, phash FROM candidates
                WHERE category=? AND phash != '' AND review_status IN ('pending', 'approved', 'exported')
                """,
                (category,),
            ).fetchall()
            for r in rows:
                try:
                    val = int(r["phash"], 16)
                except ValueError:
                    continue
                dist = (target ^ val).bit_count()
                if dist <= max_hamming:
                    return {"id": r["id"], "source_key": r["source_key"], "title": r["title"], "dist": dist}
        return None

    def mark_seen(
        self,
        source_key: str,
        platform: str,
        category: str,
        status: str,
        title: str = "",
        author_id: str = "",
        url: str = "",
        phash: str = "",
        note: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO seen_sources
                  (source_key, platform, category, status, title, author_id, url, phash, note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                  category=excluded.category,
                  status=excluded.status,
                  title=CASE WHEN excluded.title != '' THEN excluded.title ELSE seen_sources.title END,
                  author_id=CASE WHEN excluded.author_id != '' THEN excluded.author_id ELSE seen_sources.author_id END,
                  url=CASE WHEN excluded.url != '' THEN excluded.url ELSE seen_sources.url END,
                  phash=CASE WHEN excluded.phash != '' THEN excluded.phash ELSE seen_sources.phash END,
                  note=excluded.note,
                  updated_at=excluded.updated_at
                """,
                (source_key, platform, category, status, title, author_id, url, phash, note, time.time()),
            )
            self._conn.commit()

    def upsert_candidate(self, cand: dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO candidates (
                    id, category, duration_bucket, platform, source_key, url, title,
                    author_id, author_name, duration_sec, is_tv_clean,
                    local_path, preview_path, qa_passed, reject_reason, metrics_json,
                    suggested_start, suggested_end, crop_box_json,
                    has_watermark, wm_corner, wm_box_json, wm_route, phash,
                    serial_no, review_status, export_path, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    duration_bucket=excluded.duration_bucket,
                    is_tv_clean=excluded.is_tv_clean,
                    local_path=excluded.local_path,
                    preview_path=excluded.preview_path,
                    qa_passed=excluded.qa_passed,
                    reject_reason=excluded.reject_reason,
                    metrics_json=excluded.metrics_json,
                    suggested_start=excluded.suggested_start,
                    suggested_end=excluded.suggested_end,
                    crop_box_json=excluded.crop_box_json,
                    has_watermark=excluded.has_watermark,
                    wm_corner=excluded.wm_corner,
                    wm_box_json=excluded.wm_box_json,
                    wm_route=excluded.wm_route,
                    phash=excluded.phash,
                    updated_at=excluded.updated_at
                """,
                (
                    cand["id"],
                    cand["category"],
                    cand["duration_bucket"],
                    cand.get("platform", "bilibili"),
                    cand["source_key"],
                    cand["url"],
                    cand["title"],
                    cand.get("author_id", ""),
                    cand.get("author_name", ""),
                    float(cand.get("duration_sec", 0.0)),
                    int(bool(cand.get("is_tv_clean", False))),
                    cand.get("local_path", ""),
                    cand.get("preview_path", ""),
                    int(bool(cand.get("qa_passed", False))),
                    cand.get("reject_reason", ""),
                    json.dumps(cand.get("metrics") or {}, ensure_ascii=False),
                    float(cand.get("suggested_start", 0.0)),
                    float(cand.get("suggested_end", 0.0)),
                    json.dumps(cand.get("crop_box")),
                    int(bool(cand.get("has_watermark", False))),
                    cand.get("wm_corner", ""),
                    json.dumps(cand.get("wm_box")),
                    cand.get("wm_route", "auto"),
                    cand.get("phash", ""),
                    int(cand.get("serial_no", 0)),
                    cand.get("review_status", "pending"),
                    cand.get("export_path", ""),
                    now,
                    now,
                ),
            )
            self._conn.commit()

    def _row_to_cand(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["is_tv_clean"] = bool(d["is_tv_clean"])
        d["qa_passed"] = bool(d["qa_passed"])
        d["has_watermark"] = bool(d["has_watermark"])
        d["metrics"] = json.loads(d.pop("metrics_json", "{}") or "{}")
        d["crop_box"] = json.loads(d.pop("crop_box_json", "null") or "null")
        d["wm_box"] = json.loads(d.pop("wm_box_json", "null") or "null")
        return d

    def get_candidate(self, cid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()
            return self._row_to_cand(row) if row else None

    def list_candidates(
        self,
        category: str | None = None,
        review_status: str | None = None,
        only_qa_passed: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM candidates WHERE 1=1"
        args: list[Any] = []
        if category:
            sql += " AND category=?"
            args.append(category)
        if review_status:
            sql += " AND review_status=?"
            args.append(review_status)
        if only_qa_passed:
            sql += " AND qa_passed=1"
        sql += " ORDER BY updated_at DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
            return [self._row_to_cand(r) for r in rows]

    def update_candidate_decision(
        self,
        cid: str,
        review_status: str | None = None,
        suggested_start: float | None = None,
        suggested_end: float | None = None,
        crop_box: list[int] | None = None,
        clear_crop: bool = False,
        has_watermark: bool | None = None,
        wm_route: str | None = None,
        serial_no: int | None = None,
        duration_bucket: str | None = None,
        export_path: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            cur_row = self.get_candidate(cid)
            if not cur_row:
                return None
            sets = ["updated_at=?"]
            vals: list[Any] = [time.time()]
            if review_status is not None:
                sets.append("review_status=?")
                vals.append(review_status)
            if suggested_start is not None:
                sets.append("suggested_start=?")
                vals.append(float(suggested_start))
            if suggested_end is not None:
                sets.append("suggested_end=?")
                vals.append(float(suggested_end))
            if clear_crop:
                sets.append("crop_box_json='null'")
            elif crop_box is not None:
                sets.append("crop_box_json=?")
                vals.append(json.dumps(crop_box))
            if has_watermark is not None:
                sets.append("has_watermark=?")
                vals.append(int(bool(has_watermark)))
            if wm_route is not None:
                sets.append("wm_route=?")
                vals.append(wm_route)
            if serial_no is not None:
                sets.append("serial_no=?")
                vals.append(int(serial_no))
            if duration_bucket is not None:
                sets.append("duration_bucket=?")
                vals.append(duration_bucket)
            if export_path is not None:
                sets.append("export_path=?")
                vals.append(export_path)
            vals.append(cid)
            self._conn.execute(f"UPDATE candidates SET {', '.join(sets)} WHERE id=?", vals)
            self._conn.commit()
            return self.get_candidate(cid)

    def get_used_serials_and_buckets(self, category: str) -> tuple[set[int], dict[str, int]]:
        """Return serial numbers and duration bucket counts already exported locally for a category."""
        serials: set[int] = set()
        buckets = {"4-10s": 0, "10-20s": 0, "20-30s": 0, "30-40s": 0}
        with self._lock:
            rows = self._conn.execute(
                "SELECT serial_no, duration_bucket FROM candidates WHERE category=? AND review_status='exported'",
                (category,),
            ).fetchall()
            for r in rows:
                sn = int(r["serial_no"] or 0)
                if sn > 0:
                    serials.add(sn)
                b = r["duration_bucket"]
                if b in buckets:
                    buckets[b] += 1
        return serials, buckets

    def stats_overview(self) -> dict[str, int]:
        with self._lock:
            seen_total = self._conn.execute("SELECT COUNT(*) FROM seen_sources").fetchone()[0]
            exported = self._conn.execute("SELECT COUNT(*) FROM candidates WHERE review_status='exported'").fetchone()[0]
            pending_qa = self._conn.execute("SELECT COUNT(*) FROM candidates WHERE review_status='pending' AND qa_passed=1").fetchone()[0]
            approved = self._conn.execute("SELECT COUNT(*) FROM candidates WHERE review_status='approved'").fetchone()[0]
            return {
                "seen_sources": int(seen_total),
                "pending_review": int(pending_qa),
                "approved": int(approved),
                "exported": int(exported),
            }
