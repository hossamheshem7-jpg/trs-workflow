# -*- coding: utf-8 -*-
"""Telegram bot (long polling) + notifications for TRS Workflow.

Run standalone:  python bot.py
Or it starts automatically inside run.py when a token is saved and enabled.
"""
import html
import re
import threading
import time
import traceback
from datetime import date, timedelta

import requests

import db as D

API_URL = "https://api.telegram.org/bot{token}/{method}"

STATUS_ALIASES = {
    "located": "located", "مسكن": "located", "مسكّن": "located",
    "under_maintenance": "under_maintenance", "maintenance": "under_maintenance", "صيانة": "under_maintenance",
    "idle": "idle", "متوقف": "idle", "متوقفة": "idle",
    "in_transit": "in_transit", "نقل": "in_transit",
    "out_of_service": "out_of_service", "خارج": "out_of_service",
    "needs_inspection": "needs_inspection", "فحص": "needs_inspection",
}
MTYPE_ALIASES = {
    "preventive": "preventive", "وقائية": "preventive",
    "corrective": "corrective", "طارئة": "corrective", "علاجية": "corrective",
    "major": "major", "كبرى": "major",
    "inspection": "inspection", "فحص": "inspection",
}
STATUS_EMOJI = {
    "located": "🟢", "unassigned": "⚪", "under_maintenance": "🟠", "idle": "🟡",
    "in_transit": "🔵", "out_of_service": "🔴", "needs_inspection": "🟣",
}
MSTATUS_EMOJI = {"open": "🔴", "in_progress": "🟠", "done": "🟢", "cancelled": "⚪"}


# ----------------------------------------------------------------------------
# low level API
# ----------------------------------------------------------------------------
def tg_call(token, method, timeout=30, **params):
    url = API_URL.format(token=token, method=method)
    resp = requests.post(url, json=params, timeout=timeout)
    return resp.json()


def send_message(token, chat_id, text):
    for chunk in _chunks(text, 3900):
        try:
            requests.post(
                API_URL.format(token=token, method="sendMessage"),
                json={"chat_id": chat_id, "text": chunk, "parse_mode": "HTML",
                      "disable_web_page_preview": True},
                timeout=12,
            )
        except Exception:
            pass


def _chunks(text, size):
    return [text[i:i + size] for i in range(0, len(text), size)] or [""]


# ----------------------------------------------------------------------------
# notifications from the web app
# ----------------------------------------------------------------------------
def notify_sync(text, yard_id=None, admin_only=False):
    try:
        conn = D.get_db()
        try:
            token = D.get_setting(conn, "telegram_bot_token", "")
            enabled = D.get_setting(conn, "telegram_enabled", "0")
            if not token or enabled != "1":
                return
            sql = "SELECT telegram_chat_id, role, yard_id FROM users WHERE active = 1 AND telegram_chat_id IS NOT NULL AND telegram_chat_id != ''"
            params = []
            if admin_only:
                sql += " AND role = 'admin'"
            elif yard_id:
                sql += " AND (role = 'admin' OR (role = 'yard_manager' AND yard_id = ?))"
                params.append(yard_id)
            else:
                sql += " AND role = 'admin'"
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        for r in rows:
            send_message(token, r["telegram_chat_id"], text)
    except Exception:
        pass


def notify_async(text, yard_id=None, admin_only=False):
    threading.Thread(target=notify_sync, args=(text, yard_id, admin_only), daemon=True).start()


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
def esc(v):
    return html.escape(str(v if v is not None else ""))


def _scope(user, alias="s"):
    if user["role"] != "admin":
        return f" AND {alias}.yard_id = ?", [user["yard_id"] or -1]
    return "", []


def _get_linked_user(conn, chat_id):
    return conn.execute(
        "SELECT * FROM users WHERE telegram_chat_id = ? AND active = 1", (str(chat_id),)
    ).fetchone()


def _eq_select():
    return """SELECT e.*, c.name AS category_name,
                     s.code AS site_code, s.name AS site_name, s.site_type,
                     y.name AS yard_name, y.id AS yard_id,
                     o.name AS owner_name
              FROM equipment e
              LEFT JOIN categories c ON c.id = e.category_id
              LEFT JOIN sites s ON s.id = e.current_site_id
              LEFT JOIN yards y ON y.id = s.yard_id
              LEFT JOIN owners o ON o.id = COALESCE(s.owner_id, y.owner_id)"""


def _where_clause(e):
    if e["site_code"]:
        return f"{e['yard_name']} / {e['site_code']}"
    return "غير مسكّن"


def _fmt_eq_short(e):
    return (
        f"• <code>{esc(e['serial_no'])}</code> — {esc(e['category_name'] or '')}"
        f" — {esc(_where_clause(e))} — {STATUS_EMOJI.get(e['status'], '')} {esc(D.STATUS_LABELS.get(e['status'], e['status']))}"
    )


def _fmt_eq_details(conn, e):
    lines = [
        f"<b>المعدة:</b> <code>{esc(e['serial_no'])}</code>",
        f"<b>التصنيف:</b> {esc(e['category_name'] or '—')}",
        f"<b>الوصف:</b> {esc(e['description'] or '—')}"
        + (f" — {esc(e['size'])}" if e["size"] else ""),
        f"<b>الحالة:</b> {STATUS_EMOJI.get(e['status'], '')} {esc(D.STATUS_LABELS.get(e['status'], e['status']))}",
        f"<b>الموقع:</b> {esc(_where_clause(e))}",
        f"<b>اليارد:</b> {esc(e['yard_name'] or '—')}",
        f"<b>الأونر:</b> {esc(e['owner_name'] or '—')}",
    ]
    if e["needs_review"]:
        lines.append(f"<b>⚠️ يحتاج مراجعة:</b> {esc(e['review_note'] or '')}")
    if e["inspection_date"] or e["due_date"]:
        lines.append(
            f"<b>الفحص:</b> {esc(e['inspection_date'] or '—')} — <b>الاستحقاق:</b> {esc(e['due_date'] or '—')}"
            + (f" ({esc(e['inspection_category'])})" if e["inspection_category"] else "")
        )
    last = conn.execute(
        "SELECT * FROM maintenance WHERE equipment_id = ? ORDER BY id DESC LIMIT 1", (e["id"],)
    ).fetchone()
    if last:
        lines.append(
            f"<b>آخر صيانة:</b> #{last['id']} {esc(D.MTYPE_LABELS.get(last['mtype'], last['mtype']))} — "
            f"{esc(last['title'])} ({esc(D.MSTATUS_LABELS.get(last['status'], last['status']))})"
            + (f" — {last['reported_at']}" if last["reported_at"] else "")
        )
    else:
        lines.append("<b>آخر صيانة:</b> لا يوجد سجل")
    if e["notes"]:
        lines.append(f"<b>ملاحظات:</b> {esc(e['notes'])}")
    return "\n".join(lines)


def _search_equipment(conn, user, q, limit=10):
    q_raw = q.strip()
    if not q_raw:
        return []
    norm = D.normalize_serial(q_raw)
    scope_sql, scope_params = _scope(user, "s")
    sql = (
        _eq_select()
        + " WHERE e.active = 1" + scope_sql
        + " AND (e.serial_key LIKE ? OR e.serial_no LIKE ? COLLATE NOCASE OR e.description LIKE ? COLLATE NOCASE)"
        + " ORDER BY CASE WHEN e.serial_key = ? THEN 0 ELSE 1 END, e.serial_no LIMIT ?"
    )
    params = list(scope_params) + [f"%{norm}%", f"%{q_raw}%", f"%{q_raw}%", norm, limit]
    return conn.execute(sql, params).fetchall()


def _resolve_equipment(conn, user, q):
    """Return (equipment, error_message)."""
    norm = D.normalize_serial(q)
    scope_sql, scope_params = _scope(user, "s")
    row = conn.execute(
        _eq_select() + " WHERE e.active = 1" + scope_sql + " AND e.serial_key = ?",
        scope_params + [norm],
    ).fetchone()
    if row:
        return row, None
    rows = conn.execute(
        _eq_select() + " WHERE e.active = 1" + scope_sql + " AND e.serial_key LIKE ? LIMIT 3",
        scope_params + [f"%{norm}%"],
    ).fetchall()
    if len(rows) == 1:
        return rows[0], None
    if len(rows) > 1:
        return None, "أكثر من معدة تطابق الرقم — اكتب رقم المعدة كامل."
    return None, "لم أجد المعدة المطلوبة (أو خارج نطاق صلاحيتك)."


def _help_text(linked=True):
    base = (
        "<b>أوامر البوت:</b>\n"
        "/eq رقم المعدة — استعلام عن معدة (مثال: <code>/eq SKPU 01</code>)\n"
        "/site كود الموقع — حصر معدات موقع/بريمة (مثال: <code>/site MDC-9</code>)\n"
        "/rigs — قائمة المواقع/البريمات وأعداد المعدات\n"
        "/maint — الصيانات المفتوحة\n"
        "/due — المعدات المستحقة للفحص خلال 30 يوم\n"
        "/status رقم المعدة الحالة — تحديث حالة\n"
        "  الحالات: located / under_maintenance / idle / in_transit / out_of_service / needs_inspection\n"
        "/move رقم المعدة كود_الموقع — نقل معدة (مثال: <code>/move SKPU 01 PN#4</code>)\n"
        "/mt رقم المعدة | النوع | الوصف — تسجيل صيانة (النوع: corrective / preventive / major / inspection)\n"
        "/addrig [اليارد] الكود [الاسم] — إضافة بريمة/موقع (للأدمن: اكتب اليارد أولاً)\n"
    )
    if linked:
        return base + "\n/link كود — إعادة ربط الحساب"
    return (
        "مرحباً بك في بوت إدارة المعدات والصيانات.\n"
        "لربط حسابك: افتح الموقع → الملف الشخصي → انسخ كود الربط، ثم أرسل:\n"
        "<code>/link 123456</code>\n\n" + base
    )


# ----------------------------------------------------------------------------
# update handling
# ----------------------------------------------------------------------------
def handle_update(token, update):
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat_id = msg.get("chat", {}).get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id or not text:
        return

    conn = D.get_db()
    try:
        if text.startswith("/"):
            parts = text.split(None, 1)
            cmd = parts[0].split("@")[0].lower()
            args = parts[1].strip() if len(parts) > 1 else ""
        else:
            cmd, args = "", text
        user = _get_linked_user(conn, chat_id)

        if cmd in ("/start", "/help"):
            send_message(token, chat_id, _help_text(linked=bool(user)))
            return

        if cmd == "/link":
            if not args:
                send_message(token, chat_id, "أرسل كود الربط بعد الأمر: <code>/link 123456</code>")
                return
            target = conn.execute(
                "SELECT * FROM users WHERE link_code = ? AND active = 1", (args.strip(),)
            ).fetchone()
            if not target:
                send_message(token, chat_id, "❌ كود الربط غير صحيح أو منتهي. اطلب كوداً جديداً من صفحة الملف الشخصي.")
                return
            other = conn.execute(
                "SELECT * FROM users WHERE telegram_chat_id = ? AND active = 1 AND id != ?",
                (str(chat_id), target["id"]),
            ).fetchone()
            if other:
                send_message(token, chat_id, f"❌ هذا التليجرام مرتبط بالفعل بحساب آخر ({esc(other['full_name'])}).")
                return
            conn.execute(
                "UPDATE users SET telegram_chat_id = ?, link_code = NULL WHERE id = ?",
                (str(chat_id), target["id"]),
            )
            conn.commit()
            send_message(
                token, chat_id,
                f"✅ تم ربط الحساب: <b>{esc(target['full_name'])}</b> ({esc(D.ROLE_LABELS.get(target['role'], target['role']))}).\n"
                + _help_text(True),
            )
            return

        if not user:
            send_message(
                token, chat_id,
                "هذا الحساب غير مرتبط. افتح الموقع → الملف الشخصي → انسخ كود الربط ثم أرسل:\n<code>/link الكود</code>",
            )
            return

        # ---- linked commands ----
        if cmd in ("/eq", "/equipment", "/معدة"):
            if not args:
                send_message(token, chat_id, "اكتب رقم المعدة بعد الأمر، مثال: <code>/eq SKPU 01</code>")
                return
            rows = _search_equipment(conn, user, args, limit=10)
            if not rows:
                send_message(token, chat_id, "لم أجد نتائج مطابقة (أو خارج نطاق صلاحيتك).")
                return
            if len(rows) == 1 or D.normalize_serial(args) == rows[0]["serial_key"]:
                send_message(token, chat_id, _fmt_eq_details(conn, rows[0]))
            else:
                out = [f"<b>نتائج البحث ({len(rows)}):</b>"] + [_fmt_eq_short(e) for e in rows]
                if len(rows) == 10:
                    out.append("… اكتب رقم المعدة كامل لنتيجة أدق.")
                send_message(token, chat_id, "\n".join(out))

        elif cmd in ("/sites", "/rigs", "/site", "/مواقع"):
            scope_sql, scope_params = _scope(user, "s")
            if not args:
                rows = conn.execute(
                    f"""SELECT y.name AS yard_name, s.id, s.code, s.name, s.site_type,
                               (SELECT COUNT(*) FROM equipment e WHERE e.current_site_id = s.id AND e.active = 1) AS eq_count
                        FROM sites s JOIN yards y ON y.id = s.yard_id
                        WHERE s.active = 1 {scope_sql.replace('s.yard_id', 's.yard_id')}
                        ORDER BY y.id, s.site_type, s.code""",
                    scope_params,
                ).fetchall()
                lines = ["<b>المواقع والبريمات:</b>"]
                last_yard = None
                for r in rows:
                    if r["yard_name"] != last_yard:
                        lines.append(f"\n<b>{esc(r['yard_name'])}</b>")
                        last_yard = r["yard_name"]
                    kind = "" if r["site_type"] == "rig" else f" ({esc(D.SITE_TYPE_LABELS.get(r['site_type'], r['site_type']))})"
                    lines.append(f"• <code>{esc(r['code'])}</code>{kind} — {r['eq_count']} معدة")
                send_message(token, chat_id, "\n".join(lines))
            else:
                site = conn.execute(
                    f"""SELECT s.*, y.name AS yard_name, COALESCE(so.name, o.name) AS owner_name
                        FROM sites s JOIN yards y ON y.id = s.yard_id
                        LEFT JOIN owners o ON o.id = y.owner_id
                        LEFT JOIN owners so ON so.id = s.owner_id
                        WHERE (s.code = ? COLLATE NOCASE OR s.name LIKE ? COLLATE NOCASE) {scope_sql}""",
                    [args.strip(), f"%{args.strip()}%"] + scope_params,
                ).fetchone()
                if not site:
                    send_message(token, chat_id, "لم أجد الموقع (أو خارج نطاق صلاحيتك). استخدم /rigs لعرض القائمة.")
                    return
                eqs = conn.execute(
                    _eq_select() + " WHERE e.active = 1 AND e.current_site_id = ? ORDER BY e.serial_no",
                    (site["id"],),
                ).fetchall()
                lines = [
                    f"<b>الموقع:</b> {esc(site['yard_name'])} / <code>{esc(site['code'])}</code> — {esc(site['name'])}",
                    f"<b>النوع:</b> {esc(D.SITE_TYPE_LABELS.get(site['site_type'], site['site_type']))} — <b>الأونر:</b> {esc(site['owner_name'] or '—')}",
                    f"<b>عدد المعدات:</b> {len(eqs)}",
                ]
                cats = {}
                for e in eqs:
                    k = e["category_name"] or "غير مصنف"
                    cats[k] = cats.get(k, 0) + 1
                if cats:
                    lines.append("<b>حسب التصنيف:</b> " + "، ".join(f"{esc(k)}: {v}" for k, v in cats.items()))
                if eqs:
                    lines.append("\n<b>المعدات:</b>")
                    for e in eqs[:30]:
                        lines.append(f"• <code>{esc(e['serial_no'])}</code> — {STATUS_EMOJI.get(e['status'], '')} {esc(D.STATUS_LABELS.get(e['status'], e['status']))}")
                    if len(eqs) > 30:
                        lines.append(f"… و{len(eqs) - 30} معدة أخرى.")
                send_message(token, chat_id, "\n".join(lines))

        elif cmd == "/unassigned":
            if user["role"] != "admin":
                send_message(token, chat_id, "هذا الأمر متاح لمدير العمليات والصيانة فقط.")
                return
            rows = conn.execute(
                _eq_select() + " WHERE e.active = 1 AND e.current_site_id IS NULL ORDER BY e.serial_no LIMIT 20"
            ).fetchall()
            cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM equipment WHERE active = 1 AND current_site_id IS NULL"
            ).fetchone()["c"]
            lines = [f"<b>غير المسكّن: {cnt} معدة</b>"]
            lines += [_fmt_eq_short(e) for e in rows]
            if cnt > 20:
                lines.append(f"… و{cnt - 20} أخرى. اعرضها من الموقع.")
            send_message(token, chat_id, "\n".join(lines))

        elif cmd in ("/addrig", "/addsite", "/بريمة_جديدة"):
            if not args:
                if user["role"] == "admin":
                    send_message(
                        token, chat_id,
                        "إضافة موقع/بريمة:\n<code>/addrig YARD CODE [الاسم]</code>\n"
                        "مثال: <code>/addrig Ghareb MDC-12 بريمة MDC-12</code>",
                    )
                else:
                    send_message(
                        token, chat_id,
                        "إضافة موقع/بريمة في ياردك:\n<code>/addrig CODE [الاسم]</code>\n"
                        "مثال: <code>/addrig MDC-12 بريمة MDC-12</code>",
                    )
                return
            parts = args.split(None, 2)
            if user["role"] == "admin":
                if len(parts) < 2:
                    send_message(token, chat_id, "الصيغة: <code>/addrig Ghareb MDC-12 بريمة MDC-12</code>")
                    return
                yard_q, code, name = parts[0], parts[1], (parts[2] if len(parts) > 2 else "")
                yard = conn.execute(
                    "SELECT * FROM yards WHERE code = ? COLLATE NOCASE OR name LIKE ?",
                    (yard_q, f"%{yard_q}%"),
                ).fetchone()
                if not yard:
                    yards = conn.execute("SELECT name, code FROM yards ORDER BY id").fetchall()
                    lines = ["⚠️ اليارد غير موجود. الياردات المتاحة:"]
                    lines += [f"• <code>{esc(y['code'])}</code> — {esc(y['name'])}" for y in yards]
                    send_message(token, chat_id, "\n".join(lines))
                    return
            else:
                if not user["yard_id"]:
                    send_message(token, chat_id, "حسابك غير مرتبط بيارد. راجع مدير النظام.")
                    return
                yard = conn.execute("SELECT * FROM yards WHERE id = ?", (user["yard_id"],)).fetchone()
                code = parts[0]
                name = " ".join(parts[1:]) if len(parts) > 1 else ""
            code = code.strip()
            if not code or len(code) > 40:
                send_message(token, chat_id, "كود الموقع غير صالح (حتى 40 حرفاً بدون مسافات).")
                return
            name = name.strip() or code
            existing = conn.execute(
                "SELECT id FROM sites WHERE yard_id = ? AND code = ? COLLATE NOCASE",
                (yard["id"], code),
            ).fetchone()
            if existing:
                send_message(
                    token, chat_id,
                    f"الموقع <code>{esc(code)}</code> موجود بالفعل في {esc(yard['name'])}.",
                )
                return
            now = D.now_str()
            conn.execute(
                "INSERT INTO sites(code, name, yard_id, owner_id, site_type, active, notes, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (code, name, yard["id"], None, "rig", 1,
                 f"أُضيف عبر تليجرام بواسطة {user['full_name']}", now, now),
            )
            conn.commit()
            owner_row = conn.execute(
                "SELECT o.name FROM yards y LEFT JOIN owners o ON o.id = y.owner_id WHERE y.id = ?",
                (yard["id"],),
            ).fetchone()
            owner_name = owner_row["name"] if owner_row and owner_row["name"] else "بدون أونر"
            send_message(
                token, chat_id,
                f"✅ تمت إضافة الموقع/البريمة:\n"
                f"<b>{esc(yard['name'])}</b> / <code>{esc(code)}</code> — {esc(name)}\n"
                f"<b>الأونر:</b> {esc(owner_name)}\n"
                f"لعرضه: <code>/site {esc(code)}</code>",
            )

        elif cmd in ("/maint", "/maintenance", "/صيانة"):
            scope_sql, scope_params = _scope(user, "cur")
            rows = conn.execute(
                f"""SELECT m.*, e.serial_no, y.name AS yard_name, s.code AS site_code
                    FROM maintenance m JOIN equipment e ON e.id = m.equipment_id
                    LEFT JOIN sites cur ON cur.id = e.current_site_id
                    LEFT JOIN yards y ON y.id = cur.yard_id
                    LEFT JOIN sites s ON s.id = m.site_id
                    WHERE m.status IN ('open', 'in_progress') {scope_sql.replace('cur.yard_id', 'cur.yard_id')}
                    ORDER BY m.id DESC LIMIT 20""",
                scope_params,
            ).fetchall()
            if not rows:
                send_message(token, chat_id, "✅ لا توجد صيانات مفتوحة.")
                return
            lines = [f"<b>الصيانات المفتوحة ({len(rows)}):</b>"]
            for m in rows:
                lines.append(
                    f"#{m['id']} {MSTATUS_EMOJI.get(m['status'], '')} <code>{esc(m['serial_no'])}</code> — "
                    f"{esc(D.MTYPE_LABELS.get(m['mtype'], m['mtype']))}: {esc(m['title'])}"
                    + (f" — {esc(m['reported_at'])}" if m["reported_at"] else "")
                )
            send_message(token, chat_id, "\n".join(lines))

        elif cmd == "/due":
            scope_sql, scope_params = _scope(user, "s")
            limit_date = (date.today() + timedelta(days=30)).isoformat()
            rows = conn.execute(
                _eq_select() + " WHERE e.active = 1" + scope_sql
                + " AND e.due_date IS NOT NULL AND e.due_date != '' AND e.due_date <= ? ORDER BY e.due_date LIMIT 25",
                scope_params + [limit_date],
            ).fetchall()
            if not rows:
                send_message(token, chat_id, "✅ لا توجد معدات مستحقة للفحص خلال 30 يوماً.")
                return
            lines = [f"<b>مستحقة للفحص ({len(rows)}):</b>"]
            for e in rows:
                lines.append(
                    f"• <code>{esc(e['serial_no'])}</code> — استحقاق {esc(e['due_date'])} — {esc(_where_clause(e))}"
                )
            send_message(token, chat_id, "\n".join(lines))

        elif cmd == "/status":
            if not args:
                send_message(token, chat_id, "الصيغة: <code>/status SKPU 01 under_maintenance</code>")
                return
            tokens = args.rsplit(None, 1)
            if len(tokens) < 2:
                send_message(token, chat_id, "الصيغة: <code>/status SKPU 01 under_maintenance</code>")
                return
            q, st_raw = tokens[0], tokens[1]
            new_status = STATUS_ALIASES.get(st_raw.lower()) or STATUS_ALIASES.get(st_raw)
            if not new_status:
                send_message(token, chat_id, "حالة غير معروفة. الحالات: located / under_maintenance / idle / in_transit / out_of_service / needs_inspection")
                return
            eq, err = _resolve_equipment(conn, user, q)
            if not eq:
                send_message(token, chat_id, esc(err))
                return
            old_label = D.STATUS_LABELS.get(eq["status"], eq["status"])
            conn.execute("UPDATE equipment SET status = ?, updated_at = ? WHERE id = ?", (new_status, D.now_str(), eq["id"]))
            conn.commit()
            send_message(
                token, chat_id,
                f"✅ تم تحديث حالة <code>{esc(eq['serial_no'])}</code>: {esc(old_label)} → <b>{esc(D.STATUS_LABELS.get(new_status, new_status))}</b>",
            )

        elif cmd == "/move":
            tokens = args.rsplit(None, 1)
            if len(tokens) < 2:
                send_message(token, chat_id, "الصيغة: <code>/move SKPU 01 PN#4</code>")
                return
            q, site_code = tokens[0], tokens[1]
            eq, err = _resolve_equipment(conn, user, q)
            if not eq:
                send_message(token, chat_id, esc(err))
                return
            scope_sql, scope_params = _scope(user, "s")
            site = conn.execute(
                f"SELECT s.*, y.name AS yard_name FROM sites s JOIN yards y ON y.id = s.yard_id WHERE s.code = ? COLLATE NOCASE {scope_sql}",
                [site_code] + scope_params,
            ).fetchone()
            if not site:
                send_message(token, chat_id, "الموقع غير موجود (أو خارج نطاق صلاحيتك). استخدم /rigs للقائمة.")
                return
            old_site_id = eq["current_site_id"]
            if old_site_id == site["id"]:
                send_message(token, chat_id, "المعدة موجودة بالفعل في هذا الموقع.")
                return
            from_text = D.site_label(conn, old_site_id)
            to_text = f"{site['yard_name']} / {site['code']}"
            now = D.now_str()
            conn.execute("UPDATE equipment SET current_site_id = ?, status = ?, needs_review = 0, review_note = NULL, updated_at = ? WHERE id = ?",
                         (site["id"], "needs_inspection" if eq["status"] == "needs_inspection" else "located", now, eq["id"]))
            conn.execute(
                "INSERT INTO movements(equipment_id, from_site_id, to_site_id, from_text, to_text, moved_at, reason, source, created_by) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (eq["id"], old_site_id, site["id"], from_text, to_text, now, "نقل عبر تليجرام", "bot", user["id"]),
            )
            conn.commit()
            send_message(token, chat_id, f"✅ تم نقل <code>{esc(eq['serial_no'])}</code> من {esc(from_text or 'غير مسكّن')} إلى <b>{esc(to_text)}</b>")

        elif cmd in ("/mt", "/maintenance_new", "/صيانة_جديدة"):
            parts = [p.strip() for p in args.split("|")] if args else []
            if not parts or not parts[0]:
                send_message(token, chat_id, "الصيغة: <code>/mt SKPU 01 | corrective | تغيير خرطوم</code>")
                return
            q = parts[0]
            if len(parts) == 2:
                mtype_raw, title = "corrective", parts[1]
            elif len(parts) >= 3:
                mtype_raw, title = parts[1], " | ".join(parts[2:])
            else:
                send_message(token, chat_id, "الصيغة: <code>/mt SKPU 01 | corrective | تغيير خرطوم</code>")
                return
            mtype = MTYPE_ALIASES.get(mtype_raw.lower()) or MTYPE_ALIASES.get(mtype_raw)
            if not mtype:
                send_message(token, chat_id, "نوع الصيانة غير معروف: corrective / preventive / major / inspection")
                return
            if not title:
                send_message(token, chat_id, "اكتب وصف/عنوان الصيانة.")
                return
            eq, err = _resolve_equipment(conn, user, q)
            if not eq:
                send_message(token, chat_id, esc(err))
                return
            now = D.now_str()
            cur = conn.execute(
                "INSERT INTO maintenance(equipment_id, site_id, mtype, title, status, priority, reported_at, created_by, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (eq["id"], eq["current_site_id"], mtype, title, "open", "normal", date.today().isoformat(), user["id"], now, now),
            )
            if eq["current_site_id"]:
                conn.execute("UPDATE equipment SET status = 'under_maintenance', updated_at = ? WHERE id = ?", (now, eq["id"]))
            conn.commit()
            send_message(
                token, chat_id,
                f"✅ تم تسجيل صيانة #{cur.lastrowid} للمعدة <code>{esc(eq['serial_no'])}</code>: "
                f"{esc(D.MTYPE_LABELS.get(mtype, mtype))} — {esc(title)} (مفتوحة)",
            )

        else:
            send_message(token, chat_id, _help_text(True))

    except Exception:
        traceback.print_exc()
        try:
            send_message(token, chat_id, "⚠️ حدث خطأ غير متوقع أثناء تنفيذ الأمر.")
        except Exception:
            pass
    finally:
        conn.close()


# ----------------------------------------------------------------------------
# polling loop
# ----------------------------------------------------------------------------
def poll_loop(stop_event=None):
    offset = None
    while not (stop_event and stop_event.is_set()):
        token = ""
        enabled = "0"
        try:
            conn = D.get_db()
            try:
                token = D.get_setting(conn, "telegram_bot_token", "") or ""
                enabled = D.get_setting(conn, "telegram_enabled", "0") or "0"
            finally:
                conn.close()
            if not token or enabled != "1":
                time.sleep(3)
                continue

            # heartbeat + bot username
            try:
                me = tg_call(token, "getMe", timeout=10)
                conn = D.get_db()
                try:
                    D.set_setting(conn, "bot_heartbeat", D.now_str())
                    if me.get("ok"):
                        D.set_setting(conn, "bot_username", me["result"].get("username", ""))
                    conn.commit()
                finally:
                    conn.close()
            except Exception:
                pass

            params = {"timeout": 20}
            if offset is not None:
                params["offset"] = offset
            url = API_URL.format(token=token, method="getUpdates")
            updates = []
            try:
                resp = requests.get(url, params=params, timeout=35)
                data = resp.json()
                if data.get("ok"):
                    updates = data.get("result", [])
            except requests.RequestException:
                time.sleep(2)
                continue

            conn = D.get_db()
            try:
                D.set_setting(conn, "bot_heartbeat", D.now_str())
                conn.commit()
            finally:
                conn.close()

            for u in updates:
                offset = u.get("update_id", 0) + 1
                try:
                    handle_update(token, u)
                except Exception:
                    traceback.print_exc()
        except Exception:
            traceback.print_exc()
            time.sleep(3)


def run_bot_forever():
    poll_loop()


if __name__ == "__main__":
    D.init_db()
    print("Telegram bot polling started...")
    poll_loop()
