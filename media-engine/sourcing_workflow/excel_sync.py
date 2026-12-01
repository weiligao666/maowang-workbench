"""Master Excel parser (XML-safe against WPS/Feishu hex color quirks) & export ledger writer."""

from __future__ import annotations

import csv
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from .config import BUCKET_ORDER
from .rules import DEFAULT_RULES

NS_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
NS_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
_AVID_RE = re.compile(r"av(\d+)", re.I)
_DY_ID_RE = re.compile(r"(?:modal_id=|/video/)(\d{15,22})")
_DY_SHORT_RE = re.compile(r"v\.douyin\.com/([0-9A-Za-z_-]+)")
_XHS_RE = re.compile(r"xiaohongshu\.com/(?:explore|search_result|discovery/item)/([0-9a-f]{24})")
_KS_RE = re.compile(r"kuaishou\.com/(?:short-video|f)/([0-9A-Za-z_-]+)")
_YT_RE = re.compile(r"(?:youtube\.com/(?:watch\?v=|shorts/)|youtu\.be/)([0-9A-Za-z_-]{11})")


def _col_idx(ref: str) -> int:
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + (ord(ch.upper()) - ord("A") + 1)
    return n


def extract_source_identity(url: str) -> tuple[str, str]:
    """Normalize platform link into stable (platform, source_key) for dedup."""
    u = (url or "").strip()
    if not u:
        return ("", "")
    m = _BVID_RE.search(u)
    if m:
        return ("bilibili", f"bili:{m.group(1)}")
    m = _AVID_RE.search(u)
    if m and "bilibili" in u.lower():
        return ("bilibili", f"bili_av:{m.group(1)}")
    m = _DY_ID_RE.search(u)
    if m:
        return ("douyin", f"dy:{m.group(1)}")
    m = _DY_SHORT_RE.search(u)
    if m:
        return ("douyin", f"dy_short:{m.group(1)}")
    m = _XHS_RE.search(u)
    if m:
        return ("xiaohongshu", f"xhs:{m.group(1)}")
    m = _KS_RE.search(u)
    if m:
        return ("kuaishou", f"ks:{m.group(1)}")
    m = _YT_RE.search(u)
    if m:
        return ("youtube", f"yt:{m.group(1)}")
    cleaned = u.split("#", 1)[0].split("?", 1)[0].rstrip("/")
    if "douyin" in u.lower():
        return ("douyin", f"url:{cleaned}")
    if "bilibili" in u.lower():
        return ("bilibili", f"url:{cleaned}")
    return ("other", f"url:{cleaned}")


def read_xlsx_rows(xlsx_path: Path | str) -> dict[str, list[dict[int, str]]]:
    """Read all worksheets from an .xlsx file cleanly via stdlib XML parser."""
    p = Path(xlsx_path)
    if not p.is_file():
        raise FileNotFoundError(f"Excel 文件不存在: {p}")
    result: dict[str, list[dict[int, str]]] = {}
    with zipfile.ZipFile(p, "r") as z:
        strings: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall(f"{NS_MAIN}si"):
                strings.append("".join(t.text or "" for t in si.iter(f"{NS_MAIN}t")))

        wb_root = ET.fromstring(z.read("xl/workbook.xml"))
        wb_rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        rid_to_target = {r.attrib["Id"]: r.attrib["Target"] for r in wb_rels}

        for sh in wb_root.iter(f"{NS_MAIN}sheet"):
            name = sh.attrib["name"]
            rid = sh.attrib[f"{NS_REL}id"]
            target = "xl/" + rid_to_target[rid].lstrip("/")
            if target.startswith("xl/xl/"):
                target = target[3:]
            if target not in z.namelist():
                continue
            sroot = ET.fromstring(z.read(target))
            rows: list[dict[int, str]] = []
            for row in sroot.iter(f"{NS_MAIN}row"):
                cells: dict[int, str] = {}
                for c in row.findall(f"{NS_MAIN}c"):
                    ref = c.attrib.get("r", "")
                    t = c.attrib.get("t", "")
                    v_el = c.find(f"{NS_MAIN}v")
                    is_el = c.find(f"{NS_MAIN}is")
                    val = ""
                    if t == "s" and v_el is not None and v_el.text is not None:
                        val = strings[int(v_el.text)]
                    elif t == "inlineStr" and is_el is not None:
                        val = "".join(x.text or "" for x in is_el.iter(f"{NS_MAIN}t"))
                    elif v_el is not None and v_el.text is not None:
                        val = v_el.text
                    if val != "":
                        cells[_col_idx(ref)] = val.strip()
                if cells:
                    rows.append(cells)
            result[name] = rows
    return result


def parse_master_workbook(
    xlsx_path: Path | str,
    collector: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Extract existing dedup sources and per-category quota/vacancy stats from master Excel."""
    sheets = read_xlsx_rows(xlsx_path)
    col_filter = (collector or "").strip()

    targets: dict[str, int] = {k: 200 for k in DEFAULT_RULES}
    if "寻源清单" in sheets:
        for r in sheets["寻源清单"]:
            for cat_col, cnt_col in ((1, 2), (4, 5)):
                cname = (r.get(cat_col) or "").strip()
                if cname:
                    try:
                        targets[cname] = int(float(r.get(cnt_col) or 200))
                    except ValueError:
                        targets[cname] = 200

    cat_stats: dict[str, dict[str, Any]] = {}

    def _ensure_cat(cname: str, sheet_name: str = "") -> dict[str, Any]:
        if cname not in cat_stats:
            t_total = targets.get(cname, 200)
            per_bucket_target = max(1, t_total // 4)
            cat_stats[cname] = {
                "category": cname,
                "sheet": sheet_name or DEFAULT_RULES.get(cname, None) and DEFAULT_RULES[cname].group or "",
                "target_total": t_total,
                "filled_urls": 0,
                "passed": 0,
                "rework": 0,
                "empty_slots": 0,
                "vacant_serials": [],
                "used_serials": set(),
                "bucket_filled": {b: 0 for b in BUCKET_ORDER},
                "bucket_vacant": {b: [] for b in BUCKET_ORDER},
                "bucket_target": {b: per_bucket_target for b in BUCKET_ORDER},
                "collector_rows": 0,
            }
        return cat_stats[cname]

    for cname in targets:
        _ensure_cat(cname)

    seed_sources: list[dict[str, Any]] = []
    # Check whether requested collector actually exists in the workbook before narrowing vacancies
    collector_present = False
    if col_filter:
        for rows in sheets.values():
            for r in rows[1:]:
                if (r.get(6) or "").strip() == col_filter:
                    collector_present = True
                    break
            if collector_present:
                break

    for sname, rows in sheets.items():
        if not rows:
            continue
        h_row = rows[0]
        if (h_row.get(1) or "").strip() != "类目" and (h_row.get(2) or "").strip() != "源链接":
            continue
        delivered_col = next((c for c, hv in h_row.items() if "已交付链接" in (hv or "")), None)
        for r in rows[1:]:
            cname = (r.get(1) or "").strip()
            if not cname:
                continue
            st = _ensure_cat(cname, sname)
            url = (r.get(2) or "").strip()
            dur = (r.get(5) or "").strip()
            row_collector = (r.get(6) or "").strip()
            serial_raw = (r.get(4) or "").strip()
            serial = int(float(serial_raw)) if serial_raw.replace(".", "", 1).isdigit() else 0
            res_str = (r.get(10) or "").strip()
            note = (r.get(11) or r.get(8) or "").strip()

            is_empty = not url
            is_rework = "返修" in res_str
            is_passed = "通过" in res_str
            row_matches_collector = (not col_filter) or (not collector_present) or (row_collector == col_filter)

            if row_matches_collector and collector_present and col_filter:
                st["collector_rows"] += 1

            if is_empty:
                if row_matches_collector:
                    st["empty_slots"] += 1
                    if serial > 0:
                        st["vacant_serials"].append(serial)
                    if dur in BUCKET_ORDER and serial > 0:
                        st["bucket_vacant"][dur].append(serial)
            else:
                if row_matches_collector:
                    st["filled_urls"] += 1
                if serial > 0:
                    st["used_serials"].add(serial)
                if is_rework:
                    if row_matches_collector:
                        st["rework"] += 1
                        if serial > 0:
                            st["vacant_serials"].append(serial)
                        if dur in BUCKET_ORDER and serial > 0:
                            st["bucket_vacant"][dur].append(serial)
                else:
                    if row_matches_collector:
                        if is_passed:
                            st["passed"] += 1
                        if dur in BUCKET_ORDER:
                            st["bucket_filled"][dur] += 1

                plat, sk = extract_source_identity(url)
                if sk:
                    seed_sources.append(
                        {
                            "source_key": sk,
                            "platform": plat,
                            "category": cname,
                            "status": "master_rework" if is_rework else "master_sheet",
                            "url": url,
                            "note": note,
                        }
                    )

            if delivered_col:
                d_url = (r.get(delivered_col) or "").strip()
                if d_url:
                    d_plat, d_sk = extract_source_identity(d_url)
                    if d_sk:
                        seed_sources.append(
                            {
                                "source_key": d_sk,
                                "platform": d_plat,
                                "category": cname,
                                "status": "master_delivered",
                                "url": d_url,
                                "note": "已交付链接",
                            }
                        )

    for st in cat_stats.values():
        used = st.pop("used_serials")
        st["vacant_serials"] = sorted(set(st["vacant_serials"]))
        if not st["vacant_serials"] and not (col_filter and collector_present) and st["filled_urls"] < st["target_total"]:
            st["vacant_serials"] = [i for i in range(1, st["target_total"] + 1) if i not in used]
        for b in BUCKET_ORDER:
            st["bucket_vacant"][b] = sorted(set(st["bucket_vacant"][b]))
        if col_filter and collector_present:
            st["target_total"] = st["collector_rows"]
            for b in BUCKET_ORDER:
                st["bucket_target"][b] = st["bucket_filled"][b] + len(st["bucket_vacant"][b])
        st["needed_total"] = max(0, st["target_total"] - st["filled_urls"] + st["rework"])
        st["bucket_needed"] = {
            b: max(0, st["bucket_target"][b] - st["bucket_filled"][b])
            for b in BUCKET_ORDER
        }
        st["top_needed_bucket"] = max(BUCKET_ORDER, key=lambda b: st["bucket_needed"][b])

    return seed_sources, cat_stats


def pick_next_slot(cat_stat: dict[str, Any] | None, used_local: set[int], bucket: str) -> int:
    """Choose the best serial number matching the master sheet's vacant slot for a bucket."""
    if cat_stat:
        for sn in (cat_stat.get("bucket_vacant") or {}).get(bucket) or []:
            if sn not in used_local:
                return int(sn)
        for sn in cat_stat.get("vacant_serials") or []:
            if sn not in used_local:
                return int(sn)
        start = max(1, int(cat_stat.get("filled_urls") or 0) + 1)
    else:
        start = 1
    sn = start
    while sn in used_local:
        sn += 1
    return sn


def write_export_ledger(records: list[dict[str, Any]], csv_path: Path, xlsx_path: Path) -> None:
    """Write exported slice metadata in both UTF-8-SIG CSV and master-compatible XLSX."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    headers = [
        "类目",
        "源链接",
        "切片",
        "序号",
        "时长",
        "来源平台",
        "UP主",
        "真清晰度评分",
        "左/右声道dB",
        "起始秒",
        "结束秒",
        "去水印",
        "导出路径",
    ]

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(headers)
        for r in records:
            m = r.get("metrics") or {}
            audio_desc = f"{m.get('left_rms_db', '?')}/{m.get('right_rms_db', '?')}"
            w.writerow(
                [
                    r["category"],
                    r["export_url"],
                    Path(r["export_path"]).name if r.get("export_path") else "",
                    r.get("serial_no", ""),
                    r["duration_bucket"],
                    r.get("platform", "bilibili"),
                    r.get("author_name", ""),
                    m.get("sharpness_p25", ""),
                    audio_desc,
                    round(float(r.get("suggested_start", 0.0)), 2),
                    round(float(r.get("suggested_end", 0.0)), 2),
                    "是" if r.get("has_watermark") else "否",
                    r.get("export_path", ""),
                ]
            )

    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "寻源导出台账"
    ws.append(headers)
    for r in records:
        m = r.get("metrics") or {}
        audio_desc = f"{m.get('left_rms_db', '?')}/{m.get('right_rms_db', '?')}"
        ws.append(
            [
                r["category"],
                r["export_url"],
                Path(r["export_path"]).name if r.get("export_path") else "",
                int(r.get("serial_no", 0) or 0),
                r["duration_bucket"],
                r.get("platform", "bilibili"),
                r.get("author_name", ""),
                m.get("sharpness_p25", ""),
                audio_desc,
                round(float(r.get("suggested_start", 0.0)), 2),
                round(float(r.get("suggested_end", 0.0)), 2),
                "是" if r.get("has_watermark") else "否",
                r.get("export_path", ""),
            ]
        )
    wb.save(str(xlsx_path))


def _fix_xlsx_rgb_attr(m: re.Match[str]) -> str:
    h = m.group(1)
    fixed = ("FF" + h.zfill(6)) if len(h) <= 6 else h.zfill(8)
    return f'rgb="{fixed}"'


def backfill_master_workbook_copy(
    master_xlsx: Path | str,
    exported_records: list[dict[str, Any]],
    out_xlsx: Path | str,
) -> Path | None:
    """Safely write exported rows into matching blank/rework slots on a copy of the master workbook."""
    src_p = Path(master_xlsx)
    if not src_p.is_file() or not exported_records:
        return None
    import openpyxl

    buf = io.BytesIO()
    with zipfile.ZipFile(src_p, "r") as zin, zipfile.ZipFile(buf, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename.endswith(".xml") and b'rgb="' in data:
                txt = data.decode("utf-8", errors="replace")
                txt = re.sub(r'rgb="([0-9A-Fa-f]{1,8})"', _fix_xlsx_rgb_attr, txt)
                data = txt.encode("utf-8")
            zout.writestr(item, data)
    buf.seek(0)
    wb = openpyxl.load_workbook(buf)

    by_cat_serial: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for idx, r in enumerate(exported_records):
        rec_copy = dict(r)
        rec_copy.setdefault("_rid", str(rec_copy.get("id") or f"__rec_{idx}"))
        by_cat_serial.setdefault((rec_copy["category"], int(rec_copy.get("serial_no") or 0)), []).append(rec_copy)

    placed_ids: set[str] = set()
    for sname in wb.sheetnames:
        ws = wb[sname]
        if ws.max_row < 2:
            continue
        h1 = str(ws.cell(1, 1).value or "").strip()
        h2 = str(ws.cell(1, 2).value or "").strip()
        if h1 != "类目" and h2 != "源链接":
            continue

        # First pass: exact (category, serial_no) match onto empty or rework slot
        cat_empty_rows: dict[str, list[int]] = {}
        for row_idx in range(2, ws.max_row + 1):
            cname = str(ws.cell(row_idx, 1).value or "").strip()
            if not cname:
                continue
            cur_url = str(ws.cell(row_idx, 2).value or "").strip()
            res_txt = str(ws.cell(row_idx, 10).value or "").strip()
            ser_raw = str(ws.cell(row_idx, 4).value or "").strip()
            ser = int(float(ser_raw)) if ser_raw.replace(".", "", 1).isdigit() else 0

            matched = by_cat_serial.get((cname, ser))
            if matched and (not cur_url or "返修" in res_txt):
                rec = next((x for x in matched if x["_rid"] not in placed_ids), None)
                if rec:
                    ws.cell(row_idx, 2, rec.get("export_url") or rec.get("url") or "")
                    ws.cell(row_idx, 3, Path(rec.get("export_path") or rec.get("export_filename") or "").name)
                    ws.cell(row_idx, 4, int(rec.get("serial_no") or ser or 0))
                    ws.cell(row_idx, 5, rec.get("duration_bucket") or "")
                    placed_ids.add(rec["_rid"])
                    continue
            if not cur_url or "返修" in res_txt:
                cat_empty_rows.setdefault(cname, []).append(row_idx)

        # Second pass: assign remaining records for category into available vacant/rework rows
        for (cname, _), recs in by_cat_serial.items():
            slots = cat_empty_rows.get(cname) or []
            for rec in recs:
                if rec["_rid"] in placed_ids or not slots:
                    continue
                r_i = slots.pop(0)
                ws.cell(r_i, 2, rec.get("export_url") or rec.get("url") or "")
                ws.cell(r_i, 3, Path(rec.get("export_path") or rec.get("export_filename") or "").name)
                ws.cell(r_i, 4, int(rec.get("serial_no") or 0))
                ws.cell(r_i, 5, rec.get("duration_bucket") or "")
                placed_ids.add(rec["_rid"])

    out_p = Path(out_xlsx)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(out_p))
    return out_p
