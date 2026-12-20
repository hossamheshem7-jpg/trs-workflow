# -*- coding: utf-8 -*-
"""Excel importer for the TRS equipment asset list (multi-sheet workbook)."""
import json
import re
import warnings
from datetime import date, datetime

import openpyxl

from db import (
    SEED_XLSX,
    SOURCE_XLSX,
    get_db,
    normalize_serial,
    now_str,
    site_label,
)

YARD_BY_HEADER = {"cairo": "Cairo", "ghareb": "Ghareb", "abu rudies": "Abu Rudies"}
YARD_NAMES = {"Cairo": "يارد القاهرة", "Ghareb": "يارد غارب", "Abu Rudies": "يارد أبورديس"}

SHEET_META = {
    "Power Units": ("Power Units", "وحدات الطاقة الهيدروليكية (Power Units)"),
    "Power Tongs": ("Power Tongs", "مفاتيح الطاقة (Power Tongs)"),
    "Slip Type Elevators": ("Slip Type Elevators", "Slip Type Elevators"),
    "Single Joint Elevators.": ("Single Joint Elevators", "Single Joint Elevators"),
    "Rotary Hand Slips": ("Rotary Hand Slips", "Rotary Hand Slips"),
    "Safety Clamps": ("Safety Clamps", "Safety Clamps"),
    "Tool Boxes": ("Tool Boxes", "صناديق الأدوات (Tool Boxes)"),
    "JAM UNITS": ("JAM Units", "وحدات JAM (JAM Units)"),
    "Casing Spider": ("Casing Spider", "Casing Spider Elevators-Slips"),
    "Side Doors": ("Side Doors", "Side Door Elevators"),
    "Air Slips": ("Air Slips", "Air Slips"),
    "F.M.S": ("F.M.S", "Flush Mounted Slips (F.M.S)"),
    "Fill up tools": ("Fill Up Tools", "Fill Up Tools"),
    "Control Panel": ("Control Panel", "لوحات التحكم (Control Panel)"),
    "Bowl Slips": ("Bowl Slips", "Bowls (Bowl Slips)"),
}

DEFAULT_DESC = {
    "JAM UNITS": "JAM Unit",
    "Bowl Slips": "Bowl (Bushing)",
    "Fill up tools": "Fill Up Tools",
    "Air Slips": "Air Slips",
}

NON_RIG_CODES = {"GH", "ZM", "LIBYA"}
BULK_SHEETS = {"Drift", "Stab Guide", "Thread Protector"}


# ----------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------
def clean(value):
    if value is None:
        return None
    if isinstance(value, str):
        s = " ".join(value.split()).strip()
        return s or None
    return value


def text_of(value):
    v = clean(value)
    if v is None:
        return None
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def serial_text(value):
    v = clean(value)
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return text_of(v)
    s = str(v).strip()
    if not s or not any(ch.isdigit() for ch in s):
        return None
    low = s.lower()
    if low.startswith(("total", "missing", "home page")):
        return None
    return s


def parse_date(value):
    """Return (iso_date_or_None, raw_was_unknown)."""
    if value is None:
        return None, False
    if isinstance(value, datetime):
        return value.date().isoformat(), False
    if isinstance(value, date):
        return value.isoformat(), False
    s = str(value).strip()
    if not s:
        return None, False
    if s in ("???", "?", "-", "--"):
        return None, True
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%m/%d/%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat(), False
        except ValueError:
            continue
    return None, False


def to_number(value):
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", "") if value is not None else ""
    try:
        return float(s)
    except ValueError:
        return 0.0


def classify_header(header):
    """Map an Excel header to a target field."""
    h = header.strip()
    hl = h.lower()
    if hl in YARD_BY_HEADER:
        return ("loc", YARD_BY_HEADER[hl])
    if hl in ("item", "no"):
        return ("item", None)
    if any(k in hl for k in ("s.n", "serial", "seriel")):
        return ("serial", None)
    if hl in ("description", "desription"):
        return ("description", None)
    if hl == "size":
        return ("size", None)
    if hl == "type":
        return ("model_type", None)
    if "capacity" in hl:
        return ("capacity", None)
    if hl == "brand":
        return ("brand", None)
    if "dimensions" in hl:
        return ("dimensions", None)
    if hl == "engine type":
        return ("engine_type", None)
    if hl == "starter type":
        return ("starter_type", None)
    if hl == "safety door":
        return ("safety_door", None)
    if hl.startswith("remark"):
        return ("remarks", None)
    if hl == "inspection date":
        return ("inspection_date", None)
    if hl == "due date":
        return ("due_date", None)
    if hl == "inspection category":
        return ("inspection_category", None)
    if hl.startswith("total") or hl in ("needs", "quantity", "column1"):
        return ("skip", None)
    return ("extra", h)


# ----------------------------------------------------------------------------
# reference data helpers (categories / yards / sites)
# ----------------------------------------------------------------------------
def ensure_category(conn, sheet_title):
    if sheet_title in SHEET_META:
        name, name_ar = SHEET_META[sheet_title]
    else:
        name = sheet_title.rstrip(".").strip()
        name_ar = name
    row = conn.execute("SELECT * FROM categories WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
    if row:
        if name_ar and not row["name_ar"]:
            conn.execute("UPDATE categories SET name_ar = ? WHERE id = ?", (name_ar, row["id"]))
        return row["id"], name
    order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 AS n FROM categories").fetchone()["n"]
    cur = conn.execute(
        "INSERT INTO categories(name, name_ar, sort_order) VALUES(?, ?, ?)", (name, name_ar, order)
    )
    return cur.lastrowid, name


def get_yard(conn, code):
    row = conn.execute("SELECT * FROM yards WHERE code = ? COLLATE NOCASE", (code,)).fetchone()
    if row:
        return row
    cur = conn.execute(
        "INSERT INTO yards(name, code, notes) VALUES(?, ?, ?)",
        (YARD_NAMES.get(code, code), code, None),
    )
    return conn.execute("SELECT * FROM yards WHERE id = ?", (cur.lastrowid,)).fetchone()


def get_or_create_site(conn, yard, raw_code):
    """Resolve a raw location cell value to a site id under the given yard."""
    code_clean = " ".join(str(raw_code).split()).strip()
    if not code_clean:
        return None, False
    if code_clean.upper() == "YARD":
        code = "YARD"
        name = "داخل اليارد (YARD)"
        stype = "yard"
    else:
        code = code_clean
        name = code_clean
        stype = "other" if code_clean.upper() in NON_RIG_CODES else "rig"
    row = conn.execute(
        "SELECT id FROM sites WHERE yard_id = ? AND code = ? COLLATE NOCASE", (yard["id"], code)
    ).fetchone()
    if row:
        return row["id"], False
    cur = conn.execute(
        "INSERT INTO sites(code, name, yard_id, owner_id, site_type, active, notes, created_at, updated_at) "
        "VALUES(?, ?, ?, ?, ?, 1, ?, ?, ?)",
        (code, name, yard["id"], yard["owner_id"], stype, "أُنشئ تلقائياً من استيراد Excel — يُستكمل النوع/الأونر عند الحاجة", now_str(), now_str()),
    )
    return cur.lastrowid, True


# ----------------------------------------------------------------------------
# bulk items
# ----------------------------------------------------------------------------
def upsert_bulk(conn, category, description, size, quantity, site_id, yard_id, notes, source, stats):
    rows = conn.execute(
        "SELECT * FROM bulk_items WHERE category = ? AND COALESCE(source, '') = ?",
        (category, source or ""),
    ).fetchall()
    match = None
    for r in rows:
        if (
            (r["description"] or "") == (description or "")
            and (r["size"] or "") == (size or "")
            and r["site_id"] == site_id
        ):
            match = r
            break
    now = now_str()
    if match:
        conn.execute(
            "UPDATE bulk_items SET quantity = ?, yard_id = ?, notes = ?, updated_at = ? WHERE id = ?",
            (quantity, yard_id, notes, now, match["id"]),
        )
        stats["updated"] += 1
    else:
        conn.execute(
            "INSERT INTO bulk_items(category, description, size, quantity, site_id, yard_id, notes, source, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (category, description, size, quantity, site_id, yard_id, notes, source, now),
        )
        stats["added"] += 1
    stats["rows"] += 1
    stats["total_qty"] += quantity


def import_bulk_sheets(conn, wb, warnings_list):
    results = []

    # Drift
    if "Drift" in wb.sheetnames:
        ws = wb["Drift"]
        yard = get_yard(conn, "Abu Rudies")
        site_id, _ = get_or_create_site(conn, yard, "YARD")
        stats = {"sheet": "Drift", "category": "Drift", "rows": 0, "added": 0, "updated": 0, "total_qty": 0.0}
        for r in range(3, ws.max_row + 1):
            desc = text_of(ws.cell(r, 2).value) or "Teflon Drift"
            size = text_of(ws.cell(r, 3).value)
            if not size:
                continue
            qty = to_number(ws.cell(r, 5).value)
            upsert_bulk(
                conn, "Drift", desc, size, qty, site_id, yard["id"],
                "كميات بدون أرقام تسلسلية — شيت Drift", "Drift", stats,
            )
        results.append(stats)

    # Stab Guide
    if "Stab Guide" in wb.sheetnames:
        ws = wb["Stab Guide"]
        yard = get_yard(conn, "Abu Rudies")
        site_id, _ = get_or_create_site(conn, yard, "YARD")
        stats = {"sheet": "Stab Guide", "category": "Stab Guide", "rows": 0, "added": 0, "updated": 0, "total_qty": 0.0}
        for r in range(3, ws.max_row + 1):
            desc = text_of(ws.cell(r, 2).value) or "Stab Guide"
            size = text_of(ws.cell(r, 3).value)
            if not size:
                continue
            qty = to_number(ws.cell(r, 5).value)
            upsert_bulk(
                conn, "Stab Guide", desc, size, qty, site_id, yard["id"],
                "كميات بدون أرقام تسلسلية — شيت Stab Guide", "Stab Guide", stats,
            )
        results.append(stats)

    # Thread Protectors
    if "Thread Protector" in wb.sheetnames:
        ws = wb["Thread Protector"]
        stats = {"sheet": "Thread Protector", "category": "Thread Protectors", "rows": 0, "added": 0, "updated": 0, "total_qty": 0.0}
        for r in range(3, ws.max_row + 1):
            size = text_of(ws.cell(r, 2).value)
            if not size:
                continue
            qty = to_number(ws.cell(r, 1).value)  # عمود NO يمثل الكمية
            remarks = text_of(ws.cell(r, 4).value)
            notes = ("الموقع غير محدد في الملف — الكمية من عمود NO"
                     + (f" — {remarks}" if remarks else ""))
            upsert_bulk(conn, "Thread Protectors", "Thread Protector", size, qty, None, None, notes,
                        "Thread Protector", stats)
        results.append(stats)
        warnings_list.append(
            "شيت Thread Protector: الكميات مأخوذة من عمود NO (1, 2, 5, 9, 14) والموقع غير مسجل — راجعها من صفحة الكميات."
        )

    # Air Slips hidden inserts table
    if "Air Slips" in wb.sheetnames:
        ws = wb["Air Slips"]
        stats = {"sheet": "Air Slips Inserts", "category": "Air Slips Inserts", "rows": 0, "added": 0, "updated": 0, "total_qty": 0.0}
        for r in range(9, ws.max_row + 1):
            desc = text_of(ws.cell(r, 2).value)
            if not desc:
                continue
            qty = to_number(ws.cell(r, 3).value)
            needs = text_of(ws.cell(r, 4).value)
            notes = "جدول Inserts المخفي في شيت Air Slips — بدون موقع"
            if needs:
                notes += f" — Needs: {needs}"
            upsert_bulk(conn, "Air Slips Inserts", desc, None, qty, None, None, notes,
                        "Air Slips Inserts", stats)
        results.append(stats)

    return results


# ----------------------------------------------------------------------------
# main importer
# ----------------------------------------------------------------------------
def import_workbook(path, filename, user_id=None):
    """Import the TRS workbook. Returns a JSON-serializable report dict."""
    warnings.filterwarnings("ignore")
    wb = openpyxl.load_workbook(path, data_only=True)
    conn = get_db()
    report = {
        "filename": filename,
        "imported_at": now_str(),
        "sheets": [],
        "bulk": [],
        "new_sites": [],
        "moved": [],
        "conflicts": [],
        "warnings": [],
        "errors": [],
        "totals": {
            "serialized_rows": 0, "new": 0, "updated": 0, "moved": 0,
            "located": 0, "unassigned": 0, "conflicts": 0, "needs_inspection": 0,
            "new_sites": 0, "bulk_rows": 0,
        },
    }
    try:
        # 1) bulk quantity sheets first (no serialized loop for them)
        report["bulk"] = import_bulk_sheets(conn, wb, report["warnings"])

        # 2) serialized sheets
        for ws in wb.worksheets:
            title = ws.title
            if title == "Home Page" or title in BULK_SHEETS:
                continue

            # find header row
            hr = None
            col_class = {}
            for r in range(1, min(8, ws.max_row) + 1):
                found = {}
                has_key = False
                for c in range(1, ws.max_column + 1):
                    h = text_of(ws.cell(r, c).value)
                    if not h:
                        continue
                    kind, val = classify_header(h)
                    found[c] = (kind, val, h)
                    if kind in ("serial", "loc"):
                        has_key = True
                if has_key:
                    hr = r
                    col_class = found
                    break
            if hr is None:
                continue

            serial_col = next((c for c, (k, v, h) in col_class.items() if k == "serial"), None)
            if serial_col is None:
                continue
            loc_cols = {c: v for c, (k, v, h) in col_class.items() if k == "loc"}
            field_cols = {kind: c for c, (kind, v, h) in col_class.items() if kind not in ("loc", "serial", "item", "skip", "extra")}
            extra_cols = {c: h for c, (k, v, h) in col_class.items() if k == "extra"}

            cat_id, cat_name = ensure_category(conn, title)
            default_desc = DEFAULT_DESC.get(title, cat_name)
            yard_cache = {}
            site_cache = {}

            st = {
                "sheet": title, "category": cat_name, "rows": 0, "new": 0, "updated": 0,
                "moved": 0, "located": 0, "conflicts": 0, "skipped": 0, "note": None,
            }
            due_before = 0
            date_rows = 0

            for r_idx, row in enumerate(
                ws.iter_rows(min_row=hr + 1, max_row=ws.max_row, values_only=True), start=hr + 1
            ):
                def cell(c):
                    if c is None or c - 1 >= len(row):
                        return None
                    return row[c - 1]

                if title == "Air Slips" and text_of(cell(1)) and text_of(cell(1)).lower() == "inserts":
                    break

                # stop when hitting totals text rows
                first_text = (text_of(cell(1)) or "").lower()
                desc_cell = text_of(cell(field_cols.get("description"))) if field_cols.get("description") else None
                if first_text.startswith(("total", "missing")) or (desc_cell or "").lower().startswith(("total", "missing")):
                    continue

                serial = serial_text(cell(serial_col))
                values = {}
                for field, c in field_cols.items():
                    if field in ("inspection_date", "due_date"):
                        continue
                    if field == "description":
                        continue
                    values[field] = text_of(cell(c))

                shifted = False
                if not serial:
                    # known pattern: Slip Type Elevators row 39 (shifted one column left)
                    if serial_col >= 4:
                        prev_serial = serial_text(cell(serial_col - 1))
                        # A real serial (not a bare numeric capacity) must contain a letter
                        if prev_serial and any(ch.isalpha() for ch in prev_serial):
                            # make sure there is a location value in this row
                            has_loc = any(
                                text_of(cell(c)) and not str(text_of(cell(c))).replace(".", "", 1).isdigit()
                                for c in loc_cols
                            )
                            if has_loc:
                                serial = prev_serial
                                shifted = True
                                if not values.get("model_type"):
                                    values["model_type"] = text_of(cell(serial_col - 3))
                                if not values.get("capacity"):
                                    values["capacity"] = text_of(cell(serial_col - 2))
                if not serial:
                    continue

                desc_val = text_of(cell(field_cols["description"])) if field_cols.get("description") else None
                if shifted:
                    # In shifted rows the description column holds the Type value
                    desc_val = None
                if not desc_val:
                    desc_val = default_desc
                values["description"] = desc_val

                # locations
                locs = []
                for c, yard_code in loc_cols.items():
                    v = text_of(cell(c))
                    if not v:
                        continue
                    if re.fullmatch(r"\d+(\.\d+)?", v):
                        continue
                    if yard_code not in yard_cache:
                        yard_cache[yard_code] = get_yard(conn, yard_code)
                    yard = yard_cache[yard_code]
                    key_cache = (yard["id"], v.upper())
                    if key_cache not in site_cache:
                        site_id, created = get_or_create_site(conn, yard, v)
                        site_cache[key_cache] = site_id
                        if created:
                            report["new_sites"].append({"yard": yard["name"], "code": v})
                    locs.append((yard_code, yard["name"], v, site_cache[key_cache]))

                # dates
                insp_raw = cell(field_cols["inspection_date"]) if field_cols.get("inspection_date") else None
                due_raw = cell(field_cols["due_date"]) if field_cols.get("due_date") else None
                insp_date, insp_unknown = parse_date(insp_raw)
                due_date, due_unknown = parse_date(due_raw)
                values["inspection_date"] = insp_date
                values["due_date"] = due_date
                if field_cols.get("inspection_category"):
                    values["inspection_category"] = text_of(cell(field_cols["inspection_category"]))

                # need inspection detection (in any cell of the row)
                need_insp = any(
                    isinstance(v, str) and "need inspection" in v.lower() for v in row
                )
                if insp_unknown or due_unknown:
                    need_insp = True
                if insp_date and due_date:
                    date_rows += 1
                    if due_date < insp_date:
                        due_before += 1

                # extra attributes
                extra = {}
                for c, h in extra_cols.items():
                    v = text_of(cell(c))
                    if v is not None:
                        extra[h] = v
                extra_json = json.dumps(extra, ensure_ascii=False) if extra else None

                serial = " ".join(str(serial).split())
                serial_key = normalize_serial(serial)
                if not serial_key:
                    continue

                site_id = locs[0][3] if locs else None
                new_site_id = site_id
                needs_review = 1 if len(locs) > 1 else 0
                review_note = None
                if needs_review:
                    review_note = "تعارض موقع: " + " + ".join(f"{lc[2]} ({lc[1]})" for lc in locs)

                existing = conn.execute(
                    "SELECT * FROM equipment WHERE serial_key = ?", (serial_key,)
                ).fetchone()

                st["rows"] += 1
                report["totals"]["serialized_rows"] += 1
                if site_id:
                    st["located"] += 1
                    report["totals"]["located"] += 1
                else:
                    report["totals"]["unassigned"] += 1
                if needs_review:
                    st["conflicts"] += 1
                    report["totals"]["conflicts"] += 1
                    report["conflicts"].append({
                        "serial": serial, "sheet": title, "row": r_idx,
                        "locations": " + ".join(f"{lc[1]} / {lc[2]}" for lc in locs),
                    })
                if need_insp:
                    report["totals"]["needs_inspection"] += 1

                now = now_str()
                mapped = {
                    "category_id": cat_id,
                    "description": values.get("description"),
                    "size": values.get("size"),
                    "model_type": values.get("model_type"),
                    "capacity": values.get("capacity"),
                    "brand": values.get("brand"),
                    "dimensions": values.get("dimensions"),
                    "engine_type": values.get("engine_type"),
                    "starter_type": values.get("starter_type"),
                    "safety_door": values.get("safety_door"),
                    "remarks": values.get("remarks"),
                    "inspection_date": values.get("inspection_date"),
                    "due_date": values.get("due_date"),
                    "inspection_category": values.get("inspection_category"),
                    "extra_json": extra_json,
                }

                if existing is None:
                    status = "needs_inspection" if need_insp else ("located" if new_site_id else "unassigned")
                    conn.execute(
                        "INSERT INTO equipment(serial_no, serial_key, category_id, description, size, model_type, "
                        "capacity, brand, dimensions, engine_type, starter_type, safety_door, remarks, "
                        "inspection_date, due_date, inspection_category, status, current_site_id, needs_review, "
                        "review_note, notes, extra_json, source_sheet, source_row, active, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                        (
                            serial, serial_key, mapped["category_id"], mapped["description"], mapped["size"],
                            mapped["model_type"], mapped["capacity"], mapped["brand"], mapped["dimensions"],
                            mapped["engine_type"], mapped["starter_type"], mapped["safety_door"], mapped["remarks"],
                            mapped["inspection_date"], mapped["due_date"], mapped["inspection_category"],
                            status, new_site_id, needs_review, review_note, None, extra_json, title, r_idx,
                            now, now,
                        ),
                    )
                    st["new"] += 1
                    report["totals"]["new"] += 1
                else:
                    old_status = existing["status"]
                    if old_status in ("located", "unassigned", "needs_inspection"):
                        if need_insp:
                            status = "needs_inspection"
                        else:
                            status = "located" if new_site_id else "unassigned"
                    else:
                        status = old_status

                    old_site = existing["current_site_id"]
                    moved = old_site != new_site_id
                    changed = moved or (old_status != status)
                    for k, v in mapped.items():
                        old_v = existing[k]
                        if (old_v if old_v is not None else None) != v:
                            changed = True
                            break
                    if existing["needs_review"] != needs_review or (existing["review_note"] or None) != review_note:
                        changed = True
                    if existing["source_sheet"] != title or existing["source_row"] != r_idx:
                        changed = True

                    if moved:
                        from_text = site_label(conn, old_site)
                        to_text = site_label(conn, new_site_id)
                        reason = "تحديث من استيراد Excel"
                        conn.execute(
                            "INSERT INTO movements(equipment_id, from_site_id, to_site_id, from_text, to_text, "
                            "moved_at, reason, source, created_by) VALUES(?,?,?,?,?,?,?,?,?)",
                            (existing["id"], old_site, new_site_id, from_text, to_text, now, reason, "import", user_id),
                        )
                        st["moved"] += 1
                        report["totals"]["moved"] += 1
                        report["moved"].append({
                            "serial": serial, "from": from_text or "غير مسكّن",
                            "to": to_text or "غير مسكّن",
                        })

                    if changed:
                        conn.execute(
                            "UPDATE equipment SET serial_no = ?, category_id = ?, description = ?, size = ?, "
                            "model_type = ?, capacity = ?, brand = ?, dimensions = ?, engine_type = ?, "
                            "starter_type = ?, safety_door = ?, remarks = ?, inspection_date = ?, due_date = ?, "
                            "inspection_category = ?, status = ?, current_site_id = ?, needs_review = ?, "
                            "review_note = ?, extra_json = ?, source_sheet = ?, source_row = ?, updated_at = ? "
                            "WHERE id = ?",
                            (
                                serial, mapped["category_id"], mapped["description"], mapped["size"],
                                mapped["model_type"], mapped["capacity"], mapped["brand"], mapped["dimensions"],
                                mapped["engine_type"], mapped["starter_type"], mapped["safety_door"], mapped["remarks"],
                                mapped["inspection_date"], mapped["due_date"], mapped["inspection_category"],
                                status, new_site_id, needs_review, review_note, extra_json, title, r_idx, now,
                                existing["id"],
                            ),
                        )
                        st["updated"] += 1
                        report["totals"]["updated"] += 1

            if due_before:
                report["warnings"].append(
                    f"شيت {title}: {due_before} صف فيه تاريخ Due Date أقدم من Inspection Date (غالباً 2026-04-04 والمقصود 2027-04-04) — راجع التواريخ."
                )
            report["sheets"].append(st)

        # 3) finalize totals
        report["totals"]["new_sites"] = len(report["new_sites"])
        for b in report["bulk"]:
            report["totals"]["bulk_rows"] += b["rows"]

        cur = conn.execute(
            "INSERT INTO import_batches(filename, imported_at, user_id, summary_json, report_json) "
            "VALUES(?, ?, ?, ?, ?)",
            (
                filename, report["imported_at"], user_id,
                json.dumps(report["totals"], ensure_ascii=False),
                json.dumps(report, ensure_ascii=False),
            ),
        )
        report["batch_id"] = cur.lastrowid
        conn.commit()
        return report
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def ensure_initial_import():
    """Auto-import the bundled source workbook on first run (empty database)."""
    src = SOURCE_XLSX if SOURCE_XLSX.exists() else SEED_XLSX
    init_needed = False
    conn = get_db()
    try:
        n_eq = conn.execute("SELECT COUNT(*) AS c FROM equipment").fetchone()["c"]
        n_batches = conn.execute("SELECT COUNT(*) AS c FROM import_batches").fetchone()["c"]
        admin = conn.execute("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1").fetchone()
        init_needed = (n_eq == 0 and n_batches == 0 and src.exists())
    finally:
        conn.close()
    if init_needed:
        return import_workbook(str(src), src.name, admin["id"] if admin else None)
    return None
