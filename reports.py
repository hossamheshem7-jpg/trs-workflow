# -*- coding: utf-8 -*-
"""Excel report builders (RTL styled workbooks)."""
from io import BytesIO
from datetime import datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from db import (
    ACCEPTANCE_LABELS,
    MSTATUS_LABELS,
    MTYPE_LABELS,
    PRIORITY_LABELS,
    SITE_TYPE_LABELS,
    SOURCE_LABELS,
    STATUS_LABELS,
    get_db,
    now_str,
    today_str,
)

HEADER_FILL = PatternFill("solid", fgColor="1F4E5F")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
TITLE_FONT = Font(color="1F4E5F", bold=True, size=14)
THIN = Side(style="thin", color="D9E2E8")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
RIGHT = Alignment(horizontal="right", vertical="center", wrap_text=False)


def _add_sheet(wb, title, headers, rows, widths=None, first=False, subtitle=None):
    ws = wb.active if first else wb.create_sheet()
    ws.title = title[:31]
    ws.sheet_view.rightToLeft = True
    start = 1
    if subtitle:
        ws.cell(1, 1, subtitle).font = TITLE_FONT
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max(1, len(headers)))
        ws.cell(1, 1).alignment = RIGHT
        start = 3
    for ci, h in enumerate(headers, start=1):
        c = ws.cell(start, ci, h)
        c.fill = HEADER_FILL
        c.font = HEADER_FONT
        c.alignment = CENTER
        c.border = BORDER
    for ri, row in enumerate(rows, start=start + 1):
        for ci, val in enumerate(row, start=1):
            c = ws.cell(ri, ci, val)
            c.border = BORDER
            c.alignment = RIGHT
    ws.freeze_panes = ws.cell(start + 1, 1)
    ws.auto_filter.ref = f"A{start}:{get_column_letter(max(1, len(headers)))}{start + max(0, len(rows))}"
    # widths
    for ci, h in enumerate(headers, start=1):
        if widths and ci <= len(widths) and widths[ci - 1]:
            w = widths[ci - 1]
        else:
            maxlen = len(str(h)) + 2
            for row in rows[:400]:
                if ci - 1 < len(row) and row[ci - 1] is not None:
                    maxlen = max(maxlen, min(50, len(str(row[ci - 1])) + 2))
            w = max(10, min(45, maxlen))
        ws.column_dimensions[get_column_letter(ci)].width = w
    return ws


def _buffer(wb):
    bio = BytesIO()
    wb.save(bio)
    bio.seek(0)
    return bio


def _scope_clause(yard_id, alias="s"):
    if yard_id:
        return f" AND {alias}.yard_id = ?"
    return ""


def export_full(yard_id=None):
    conn = get_db()
    try:
        p = [] if not yard_id else [yard_id]
        scope = _scope_clause(yard_id)

        eq_where = "e.active = 1" + (" AND s.yard_id = ?" if yard_id else "")
        params = [yard_id] if yard_id else []
        equipment = conn.execute(
            f"""SELECT e.*, c.name AS category_name, s.code AS site_code, s.name AS site_name,
                       y.name AS yard_name, o.name AS owner_name
                FROM equipment e
                LEFT JOIN categories c ON c.id = e.category_id
                LEFT JOIN sites s ON s.id = e.current_site_id
                LEFT JOIN yards y ON y.id = s.yard_id
                LEFT JOIN owners o ON o.id = COALESCE(s.owner_id, y.owner_id)
                WHERE {eq_where}
                ORDER BY COALESCE(c.sort_order, 999), c.name, y.name, s.code, e.serial_no""",
            params,
        ).fetchall()

        total = len(equipment)
        by_status = {}
        for r in equipment:
            by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        located = sum(1 for r in equipment if r["current_site_id"])
        unassigned = sum(1 for r in equipment if not r["current_site_id"])
        review = sum(1 for r in equipment if r["needs_review"])
        due_soon = sum(
            1 for r in equipment
            if r["due_date"] and r["due_date"] <= _add_days(30)
        )

        wb = Workbook()

        # --- Summary
        summary_rows = [
            ["تاريخ التقرير", now_str()],
            ["النطاق", "كل الياردات" if not yard_id else f"يارد محدد (ID={yard_id})"],
            ["إجمالي المعدات النشطة", total],
            ["معدات مسكّنة (لها موقع)", located],
            ["معدات غير مسكّنة", unassigned],
            ["تحتاج مراجعة (تعارض مواقع)", review],
            ["تحت الصيانة", by_status.get("under_maintenance", 0)],
            ["تحتاج فحص", by_status.get("needs_inspection", 0)],
            ["متوقفة", by_status.get("idle", 0)],
            ["تحت النقل", by_status.get("in_transit", 0)],
            ["خارج الخدمة", by_status.get("out_of_service", 0)],
            ["فحص مستحق خلال 30 يوم أو متأخر", due_soon],
        ]
        _add_sheet(wb, "الملخص", ["البند", "القيمة"], summary_rows, widths=[42, 30], first=True,
                   subtitle="TRS – تقرير المعدات والصيانات")
        ws = wb["الملخص"]
        ws.cell(len(summary_rows) + 4, 1, "حسب اليارد").font = TITLE_FONT
        start = len(summary_rows) + 5
        hdr = ["اليارد", "الأونر", "عدد المواقع", "عدد المعدات", "تحتاج مراجعة", "تحت الصيانة"]
        for ci, h in enumerate(hdr, start=1):
            c = ws.cell(start, ci, h)
            c.fill = HEADER_FILL; c.font = HEADER_FONT; c.alignment = CENTER; c.border = BORDER
        yr = conn.execute(
            f"""SELECT y.id, y.name, o.name AS owner_name,
                       (SELECT COUNT(*) FROM sites s WHERE s.yard_id = y.id) AS sites_count,
                       (SELECT COUNT(*) FROM equipment e JOIN sites s ON s.id = e.current_site_id
                         WHERE s.yard_id = y.id AND e.active = 1) AS eq_count,
                       (SELECT COUNT(*) FROM equipment e JOIN sites s ON s.id = e.current_site_id
                         WHERE s.yard_id = y.id AND e.active = 1 AND e.needs_review = 1) AS review_count,
                       (SELECT COUNT(*) FROM equipment e JOIN sites s ON s.id = e.current_site_id
                         WHERE s.yard_id = y.id AND e.active = 1 AND e.status = 'under_maintenance') AS maint_count
                FROM yards y LEFT JOIN owners o ON o.id = y.owner_id
                {"WHERE y.id = ?" if yard_id else ""} ORDER BY y.id""",
            p,
        ).fetchall()
        for i, r in enumerate(yr, start=start + 1):
            vals = [r["name"], r["owner_name"] or "—", r["sites_count"], r["eq_count"], r["review_count"], r["maint_count"]]
            for ci, v in enumerate(vals, start=1):
                c = ws.cell(i, ci, v); c.border = BORDER; c.alignment = RIGHT
        for col, w in zip("ABCDEF", [24, 26, 14, 14, 16, 16]):
            ws.column_dimensions[col].width = w

        # --- Equipment
        headers = [
            "#", "رقم المعدة (Serial)", "التصنيف (Category)", "الوصف", "المقاس (Size)",
            "النوع/الموديل", "السعة (Capacity)", "الماركة (Brand)", "اليارد (Yard)",
            "الموقع/البريمة (Site)", "الأونر (Owner)", "الحالة (Status)",
            "تاريخ الفحص (Inspection)", "تاريخ الاستحقاق (Due)", "فئة الفحص",
            "يحتاج مراجعة", "ملاحظة المراجعة", "ملاحظات", "Engine Type", "Starter Type",
            "Safety Door", "الأبعاد (Dimensions)", "Remarks", "المصدر", "آخر تحديث",
        ]
        rows = []
        for i, r in enumerate(equipment, start=1):
            rows.append([
                i, r["serial_no"], r["category_name"] or "", r["description"] or "", r["size"] or "",
                r["model_type"] or "", r["capacity"] or "", r["brand"] or "", r["yard_name"] or "",
                r["site_code"] or "", r["owner_name"] or "", STATUS_LABELS.get(r["status"], r["status"]),
                r["inspection_date"] or "", r["due_date"] or "", r["inspection_category"] or "",
                "نعم" if r["needs_review"] else "", r["review_note"] or "", r["notes"] or "",
                r["engine_type"] or "", r["starter_type"] or "", r["safety_door"] or "",
                r["dimensions"] or "", r["remarks"] or "", f"{r['source_sheet'] or ''}#{r['source_row'] or ''}",
                r["updated_at"] or "",
            ])
        _add_sheet(wb, "المعدات", headers, rows)

        # --- By yard
        rows = [[r["name"], r["owner_name"] or "—", r["sites_count"], r["eq_count"], r["review_count"], r["maint_count"]] for r in yr]
        _add_sheet(wb, "حسب اليارد", ["اليارد", "الأونر", "عدد المواقع", "عدد المعدات", "تحتاج مراجعة", "تحت الصيانة"], rows)

        # --- By site
        sites = conn.execute(
            f"""SELECT y.name AS yard_name, s.code, s.name, s.site_type, s.active,
                       COALESCE(so.name, o.name) AS owner_name,
                       (SELECT COUNT(*) FROM equipment e WHERE e.current_site_id = s.id AND e.active = 1) AS eq_count,
                       (SELECT COUNT(*) FROM equipment e WHERE e.current_site_id = s.id AND e.active = 1 AND e.needs_review = 1) AS review_count,
                       (SELECT COUNT(*) FROM equipment e WHERE e.current_site_id = s.id AND e.active = 1 AND e.status = 'under_maintenance') AS maint_count
                FROM sites s JOIN yards y ON y.id = s.yard_id
                LEFT JOIN owners o ON o.id = y.owner_id
                LEFT JOIN owners so ON so.id = s.owner_id
                WHERE 1=1 {scope.replace('s.yard_id', 's.yard_id')}
                ORDER BY y.id, s.site_type, s.code""",
            p,
        ).fetchall()
        rows = [
            [r["yard_name"], r["code"], r["name"], SITE_TYPE_LABELS.get(r["site_type"], r["site_type"]),
             r["owner_name"] or "—", r["eq_count"], r["review_count"], r["maint_count"], "نشط" if r["active"] else "معطل"]
            for r in sites
        ]
        _add_sheet(wb, "حسب الموقع", ["اليارد", "كود الموقع", "الاسم", "النوع", "الأونر", "عدد المعدات", "تحتاج مراجعة", "تحت الصيانة", "الحالة"], rows)

        # --- By owner
        owners = conn.execute(
            f"""SELECT o.name,
                       (SELECT COUNT(*) FROM sites s WHERE COALESCE(s.owner_id, (SELECT owner_id FROM yards y WHERE y.id = s.yard_id)) = o.id) AS sites_count,
                       (SELECT COUNT(*) FROM equipment e JOIN sites s ON s.id = e.current_site_id
                         WHERE COALESCE(s.owner_id, (SELECT owner_id FROM yards y WHERE y.id = s.yard_id)) = o.id AND e.active = 1
                         {"AND s.yard_id = ?" if yard_id else ""}) AS eq_count
                FROM owners o ORDER BY o.id""",
            p,
        ).fetchall()
        _add_sheet(wb, "حسب الأونر", ["الأونر", "عدد المواقع", "عدد المعدات"],
                   [[r["name"], r["sites_count"], r["eq_count"]] for r in owners])

        # --- By category
        cats = conn.execute(
            f"""SELECT COALESCE(c.name, 'غير مصنف') AS name,
                       COUNT(*) AS total,
                       SUM(CASE WHEN e.current_site_id IS NOT NULL THEN 1 ELSE 0 END) AS located,
                       SUM(CASE WHEN e.current_site_id IS NULL THEN 1 ELSE 0 END) AS unassigned,
                       SUM(CASE WHEN e.status = 'under_maintenance' THEN 1 ELSE 0 END) AS maint,
                       SUM(CASE WHEN e.status = 'needs_inspection' THEN 1 ELSE 0 END) AS insp,
                       SUM(CASE WHEN e.needs_review = 1 THEN 1 ELSE 0 END) AS review
                FROM equipment e LEFT JOIN categories c ON c.id = e.category_id
                LEFT JOIN sites s ON s.id = e.current_site_id
                WHERE {eq_where} GROUP BY COALESCE(c.name, 'غير مصنف') ORDER BY total DESC""",
            params,
        ).fetchall()
        _add_sheet(wb, "حسب التصنيف", ["التصنيف", "الإجمالي", "مسكّن", "غير مسكّن", "تحت الصيانة", "يحتاج فحص", "يحتاج مراجعة"],
                   [[r["name"], r["total"], r["located"], r["unassigned"], r["maint"], r["insp"], r["review"]] for r in cats])

        # --- Unassigned
        rows = [[r["serial_no"], r["category_name"] or "", r["description"] or "",
                 STATUS_LABELS.get(r["status"], r["status"]), r["remarks"] or "", r["notes"] or ""]
                for r in equipment if not r["current_site_id"]]
        _add_sheet(wb, "غير المسكنة", ["رقم المعدة", "التصنيف", "الوصف", "الحالة", "Remarks", "ملاحظات"], rows)

        # --- Due soon
        rows = []
        for r in equipment:
            if r["due_date"] and r["due_date"] <= _add_days(30):
                rows.append([r["serial_no"], r["category_name"] or "", r["yard_name"] or "",
                             r["site_code"] or "", r["inspection_date"] or "", r["due_date"] or "",
                             STATUS_LABELS.get(r["status"], r["status"])])
        rows.sort(key=lambda x: x[5])
        _add_sheet(wb, "مستحقة الفحص", ["رقم المعدة", "التصنيف", "اليارد", "الموقع", "تاريخ الفحص", "تاريخ الاستحقاق", "الحالة"], rows)

        # --- Maintenance
        maint = conn.execute(
            f"""SELECT m.*, e.serial_no, c.name AS category_name, y.name AS yard_name, s.code AS site_code,
                       u.full_name AS created_by_name
                FROM maintenance m JOIN equipment e ON e.id = m.equipment_id
                LEFT JOIN categories c ON c.id = e.category_id
                LEFT JOIN sites cur ON cur.id = e.current_site_id
                LEFT JOIN yards y ON y.id = cur.yard_id
                LEFT JOIN sites s ON s.id = m.site_id
                LEFT JOIN users u ON u.id = m.created_by
                WHERE 1=1 {('AND cur.yard_id = ?' if yard_id else '')}
                ORDER BY m.id DESC""",
            p,
        ).fetchall()
        rows = [
            [m["id"], m["serial_no"], m["category_name"] or "", m["yard_name"] or "", m["site_code"] or "",
             MTYPE_LABELS.get(m["mtype"], m["mtype"]), m["title"], MSTATUS_LABELS.get(m["status"], m["status"]),
             PRIORITY_LABELS.get(m["priority"], m["priority"]), m["reported_at"] or "", m["started_at"] or "",
             m["completed_at"] or "", m["cost"] or 0, m["parts"] or "", m["vendor"] or "", m["notes"] or "",
             m["created_by_name"] or "", m["created_at"] or "",
             m["charge_to"] or "", m["unit_name"] or "", m["unit_no"] or "", m["hours_km"] or "",
             m["location_text"] or "", m["ordered_by"] or "", m["approved_by"] or "",
             m["inspection_result"] or "", m["work_done"] or "", m["material_req"] or "",
             m["work_completed_by"] or "", ACCEPTANCE_LABELS.get(m["acceptance"], m["acceptance"] or ""),
             m["ncr_no"] or "", m["checked_by"] or "", m["check_date"] or ""]
            for m in maint
        ]
        _add_sheet(wb, "الصيانات", ["#", "رقم المعدة", "التصنيف", "اليارد", "الموقع", "النوع", "العنوان", "الحالة",
                                     "الأولوية", "تاريخ البلاغ", "البدء", "الانتهاء", "التكلفة", "قطع الغيار",
                                     "الورشة/المقاول", "ملاحظات", "أنشأها", "تاريخ الإنشاء",
                                     "Charge To", "Unit Name", "Unit No.", "Hours / Km", "Locations", "Ordered By",
                                     "Approved By", "Inspection Result", "Description of Work Completed",
                                     "Material Requisition No & date", "Work Completed By", "Repair Acceptance",
                                     "NCR No.", "Work Checked By", "Check Date"], rows)

        # --- Movements
        movs = conn.execute(
            f"""SELECT mv.*, e.serial_no, u.full_name AS user_name, fs.code AS from_code, fy.name AS from_yard,
                       ts.code AS to_code, ty.name AS to_yard
                FROM movements mv JOIN equipment e ON e.id = mv.equipment_id
                LEFT JOIN users u ON u.id = mv.created_by
                LEFT JOIN sites fs ON fs.id = mv.from_site_id LEFT JOIN yards fy ON fy.id = fs.yard_id
                LEFT JOIN sites ts ON ts.id = mv.to_site_id LEFT JOIN yards ty ON ty.id = ts.yard_id
                WHERE 1=1 {('AND (fy.id = ? OR ty.id = ?)' if yard_id else '')}
                ORDER BY mv.id DESC""",
            ([yard_id, yard_id] if yard_id else []),
        ).fetchall()
        rows = [
            [mv["moved_at"] or "", mv["serial_no"],
             (f"{mv['from_yard']} / {mv['from_code']}" if mv["from_code"] else (mv["from_text"] or "غير مسكّن")),
             (f"{mv['to_yard']} / {mv['to_code']}" if mv["to_code"] else (mv["to_text"] or "غير مسكّن")),
             mv["reason"] or "", SOURCE_LABELS.get(mv["source"], mv["source"]), mv["user_name"] or "—"]
            for mv in movs
        ]
        _add_sheet(wb, "الحركات", ["التاريخ", "رقم المعدة", "من", "إلى", "السبب", "المصدر", "بواسطة"], rows)

        # --- Bulk
        bulk_where = "1=1" + (" AND COALESCE(bs.yard_id, b.yard_id) = ?" if yard_id else "")
        bulk = conn.execute(
            f"""SELECT b.*, y.name AS yard_name, s.code AS site_code
                FROM bulk_items b
                LEFT JOIN sites s ON s.id = b.site_id
                LEFT JOIN yards y ON y.id = COALESCE(s.yard_id, b.yard_id)
                LEFT JOIN sites bs ON bs.id = b.site_id
                WHERE {bulk_where} ORDER BY b.category, b.id""",
            p,
        ).fetchall()
        rows = [[b["category"], b["description"] or "", b["size"] or "", b["quantity"], b["yard_name"] or "—",
                 b["site_code"] or "—", b["notes"] or ""] for b in bulk]
        _add_sheet(wb, "الكميات", ["التصنيف", "الوصف", "المقاس", "الكمية", "اليارد", "الموقع", "ملاحظات"], rows)

        return _buffer(wb)
    finally:
        conn.close()


def _add_days(days):
    from datetime import date, timedelta
    return (date.today() + timedelta(days=days)).isoformat()


def export_table(sheet_title, headers, rows):
    wb = Workbook()
    _add_sheet(wb, sheet_title, headers, rows, first=True)
    return _buffer(wb)
