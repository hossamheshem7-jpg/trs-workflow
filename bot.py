# -*- coding: utf-8 -*-
"""Telegram bot (long polling) + notifications for TRS Workflow.

Run standalone:  python bot.py
Or it starts automatically inside run.py when a token is saved and enabled.
"""
import html
import logging
import os
import re
import secrets
import threading
import time
import traceback
from datetime import date, timedelta

import requests

import db as D

API_URL = "https://api.telegram.org/bot{token}/{method}"
_LOG = logging.getLogger("trs.bot")

# Command menu shown in Telegram's / button (names must be a-z0-9_)
BOT_COMMANDS = [
    ("start", "بدء الاستخدام وفتح القائمة"),
    ("help", "المساعدة وأمثلة جاهزة"),
    ("eq", "الاستعلام عن معدة برقمها"),
    ("site", "معدات موقع أو بريمة معينة"),
    ("rigs", "قائمة المواقع والبريمات"),
    ("maint", "الصيانات المفتوحة"),
    ("my", "آخر تقاريري"),
    ("due", "المستحق للفحص خلال 30 يوماً"),
    ("report", "تسجيل صيانة برسالة حرة"),
    ("mt", "تسجيل صيانة منظمة"),
    ("move", "نقل معدة إلى موقع"),
    ("status", "تحديث حالة معدة"),
    ("addrig", "إضافة موقع أو بريمة"),
    ("link", "ربط الحساب بكود الربط"),
]

MAIN_KB = {
    "keyboard": [
        [{"text": "🔧 تقرير صيانة"}, {"text": "📍 أين المعدة؟"}],
        [{"text": "➕ إضافة معدة جديدة"}, {"text": "🧾 تقاريري الأخيرة"}],
        [{"text": "🏗️ المواقع والبريمات"}, {"text": "❓ المساعدة"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

# Same golden-angle hue as the web UI's loc_hue filter, bucketed into 8 colors
SITE_EMOJI = ["🔴", "🟠", "🟡", "🟢", "🔵", "🟣", "🟤", "⚪"]
_DIGITS_MAP = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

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
    try:
        return resp.json()
    except ValueError:
        return {"ok": False, "description": f"HTTP {resp.status_code}"}


def _post_message(token, payload):
    """POST sendMessage. Returns (ok, description)."""
    url = API_URL.format(token=token, method="sendMessage")
    try:
        resp = requests.post(url, json=payload, timeout=10)
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if data.get("ok"):
            return True, ""
        desc = str(data.get("description") or f"HTTP {resp.status_code}")
        if resp.status_code == 429:
            retry = (data.get("parameters") or {}).get("retry_after") or 1
            try:
                time.sleep(min(float(retry), 3))
            except (TypeError, ValueError):
                time.sleep(1)
            resp = requests.post(url, json=payload, timeout=10)
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if data.get("ok"):
                return True, ""
            desc = str(data.get("description") or f"HTTP {resp.status_code}")
        return False, desc
    except Exception as exc:
        return False, str(exc).replace(token, "***")


def send_message(token, chat_id, text, reply_markup=None):
    """Send HTML text (tag-safe chunking, one 429 retry, plain-text fallback on HTML errors)."""
    for i, chunk in enumerate(_chunks(text, 3900)):
        payload = {
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup and i == 0:
            payload["reply_markup"] = reply_markup
        ok, desc = _post_message(token, payload)
        if ok:
            continue
        low = desc.lower()
        if "parse" in low or "entit" in low:
            plain = dict(payload)
            plain.pop("parse_mode", None)
            plain["text"] = re.sub(r"<[^>]+>", "", chunk)
            ok, desc = _post_message(token, plain)
            if ok:
                continue
        _LOG.warning("Telegram sendMessage failed (chat=%s): %s", chat_id, desc)


def _chunks(text, size):
    """Split long messages at line/space boundaries so HTML tags stay intact."""
    text = str(text or "")
    out = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size + 1)
        if cut < size // 2:
            cut = text.rfind(" ", 0, size + 1)
        if cut < size // 2:
            cut = size
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    out.append(text)
    return out or [""]


def sync_commands(token):
    """Publish the Arabic command menu shown in Telegram's / list."""
    commands = [{"command": c, "description": d} for c, d in BOT_COMMANDS]
    try:
        res = tg_call(token, "setMyCommands", timeout=15, commands=commands)
        if not res.get("ok"):
            _LOG.warning("setMyCommands failed: %s", res.get("description"))
            return False
        return True
    except Exception as exc:
        _LOG.warning("setMyCommands error: %s", str(exc).replace(token, "***"))
        return False


# ----------------------------------------------------------------------------
# delivery mode: long polling (local / always-on server) or webhook (hosted)
# ----------------------------------------------------------------------------
def bot_mode():
    """'poll' (default: requires an always-on process) or 'webhook' (TRS_BOT_MODE=webhook)."""
    return ((os.environ.get("TRS_BOT_MODE") or "poll").strip().lower())


def public_base_url(request_base=""):
    """Public HTTPS base URL of the site (TRS_PUBLIC_URL env > stored setting > given base)."""
    url = (os.environ.get("TRS_PUBLIC_URL") or "").strip()
    if not url:
        try:
            conn = D.get_db()
            try:
                url = (D.get_setting(conn, "telegram_public_url", "") or "").strip()
            finally:
                conn.close()
        except Exception:
            url = ""
    if not url:
        url = (request_base or "").strip()
    url = url.rstrip("/")
    low = url.lower()
    # Telegram only accepts HTTPS webhooks; upgrade non-local http links automatically
    if low.startswith("http://") and not any(h in low for h in ("localhost", "127.0.0.1")):
        url = "https://" + url[len("http://"):]
    return url


def ensure_webhook_secret(conn, rotate=False):
    """Return the webhook path/header secret, creating (or rotating) it when needed."""
    sec = "" if rotate else (D.get_setting(conn, "telegram_webhook_secret", "") or "")
    if not sec:
        sec = secrets.token_urlsafe(32)  # fits Telegram's allowed A-Za-z0-9_- charset
        D.set_setting(conn, "telegram_webhook_secret", sec)
    return sec


def sync_webhook(request_base="", rotate_secret=False):
    """Register (or remove) the Telegram webhook from current DB settings.

    Used when TRS_BOT_MODE=webhook: Telegram pushes each update to
    <public_url>/telegram/webhook/<secret> so no always-on polling process is needed.
    Returns (ok: bool, message: str).
    """
    conn = D.get_db()
    try:
        token = (D.get_setting(conn, "telegram_bot_token", "") or "").strip()
        enabled = D.get_setting(conn, "telegram_enabled", "0") == "1"
        base = public_base_url(request_base)
        if base:
            D.set_setting(conn, "telegram_public_url", base)
        if not token or not enabled:
            if token and D.get_setting(conn, "telegram_webhook_ok", "0") == "1":
                try:
                    tg_call(token, "deleteWebhook", timeout=15)
                except Exception:
                    pass
            D.set_setting(conn, "telegram_webhook_ok", "0")
            D.set_setting(conn, "telegram_webhook_url", "")
            conn.commit()
            return (False, "البوت غير مفعّل أو التوكن فارغ.")
        if not base.lower().startswith("https://"):
            D.set_setting(conn, "telegram_webhook_ok", "0")
            D.set_setting(conn, "telegram_webhook_url", "")
            conn.commit()
            return (False, "وضع Webhook يحتاج رابط موقع عام https:// — افتح الموقع من رابطه العام ثم أعد الحفظ، أو اضبط TRS_PUBLIC_URL.")
        if rotate_secret:
            try:
                tg_call(token, "deleteWebhook", timeout=15)
            except Exception:
                pass
        secret = ensure_webhook_secret(conn, rotate=rotate_secret)
        url = f"{base}/telegram/webhook/{secret}"
        try:
            me = tg_call(token, "getMe", timeout=15)
            res = tg_call(
                token, "setWebhook", timeout=25, url=url, secret_token=secret,
                allowed_updates=["message"], drop_pending_updates=True,
            )
        except Exception as exc:
            D.set_setting(conn, "telegram_webhook_ok", "0")
            D.set_setting(conn, "telegram_webhook_url", "")
            conn.commit()
            return (False, f"تعذر الاتصال بتليجرام: {str(exc).replace(token, '***')}")
        if me.get("ok"):
            D.set_setting(conn, "bot_username", me["result"].get("username", ""))
        if res.get("ok"):
            D.set_setting(conn, "telegram_webhook_ok", "1")
            D.set_setting(conn, "telegram_webhook_url", url)
            D.set_setting(conn, "telegram_webhook_set_at", D.now_str())
            D.set_setting(conn, "bot_heartbeat", D.now_str())
            D.set_setting(conn, "telegram_update_offset", "")
            conn.commit()
            sync_commands(token)
            return (True, "تم حفظ الإعدادات وربط البوت بالموقع عبر Webhook — أرسل رسالة للبوت للتجربة.")
        D.set_setting(conn, "telegram_webhook_ok", "0")
        D.set_setting(conn, "telegram_webhook_url", "")
        conn.commit()
        return (False, "تليجرام رفض تسجيل الـ Webhook: " + str(res.get("description") or res))
    finally:
        conn.close()


def process_webhook_update(update):
    """Handle one Telegram update delivered by webhook.

    The update_id is claimed atomically *before* processing so concurrent or
    retried deliveries can never execute the same update twice.
    """
    if not isinstance(update, dict):
        return True
    raw_uid = update.get("update_id")
    if isinstance(raw_uid, bool):
        return True
    try:
        uid = int(raw_uid)
    except (TypeError, ValueError):
        return True
    token = ""
    conn = D.get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        token = (D.get_setting(conn, "telegram_bot_token", "") or "").strip()
        enabled = D.get_setting(conn, "telegram_enabled", "0") == "1"
        if not token or not enabled:
            conn.rollback()
            return True
        last = (D.get_setting(conn, "telegram_last_update_id", "") or "").strip()
        try:
            last_i = int(last) if last else 0
        except ValueError:
            last_i = 0
        if last_i and uid <= last_i:
            conn.rollback()
            return True  # duplicate delivery (Telegram retry) — already handled
        D.set_setting(conn, "telegram_last_update_id", str(uid))
        D.set_setting(conn, "bot_heartbeat", D.now_str())
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()
    try:
        handle_update(token, update)
    except Exception:
        traceback.print_exc()
    return True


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


def _norm_digits(text):
    return str(text or "").translate(_DIGITS_MAP)


def _site_emoji(site_id):
    if not site_id:
        return "⚪"
    try:
        hue = int(round((int(site_id) * 137.508) % 360))
    except (TypeError, ValueError):
        return "⚪"
    return SITE_EMOJI[(hue % 360) // 45]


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
        return f"{_site_emoji(e['current_site_id'])} {e['yard_name']} / {e['site_code']}"
    return "⚪ غير مسكّن"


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


# ----------------------------------------------------------------------------
# free-text maintenance reports (Arabic natural language)
# ----------------------------------------------------------------------------
_DIACRITICS_RE = re.compile(r"[\u064B-\u0652\u0640\u0670]")
_AR_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي"})
_AR_FLEX = {
    "ا": "[اأإآٱ]", "أ": "[اأإآٱ]", "إ": "[اأإآٱ]", "آ": "[اأإآٱ]",
    "ة": "[ةه]", "ه": "[ةه]", "ى": "[ىي]", "ي": "[ىي]",
}
_REPORT_FILLER_RE = re.compile(
    r"^\s*(?:و\s*)?(?:تم\s+عمل\s+صيان[ةه](?:\s+(?:ليها|لها|للمعدة|عليها|لـ?ها))?"
    r"|تم\s+عمل\s+(?:لها|ليها)\s+صيان[ةه]|تم\s+صيان[ةه](?:\s+(?:ليها|لها))?"
    r"|عمل\s+صيان[ةه](?:\s+(?:ليها|لها))?|صيان[ةه]\s+(?:لها|ليها))\s*[:\-،,]?\s*"
)
_PENDING_WORDS = (
    "محتاج", "محتاجه", "عايز", "عاوز", "مطلوب", "لازم", "سيتم", "هيعمل", "هيتعمل",
    "لسه", "لم يتم", "هيتم", "يحتاج", "بانتظار", "مستني", "ناقص",
)
_PREVENTIVE_WORDS = ("فلتر", "فلاتر", "زيت", "زيوت", "شحم", "تشحيم", "تبديل", "تغيير", "تغير", "دوريه", "خدمه")


def _ar_fold(text):
    t = _DIACRITICS_RE.sub("", _norm_digits(text))
    t = t.translate(_AR_FOLD)
    return re.sub(r"\s+", " ", t).strip().lower()


def _flex_pattern(text):
    """Regex for Arabic text tolerant to hamza/ta-marbuta/ya variants and extra spaces."""
    words = str(text or "").split()
    pats = []
    for w in words:
        pats.append("".join(_AR_FLEX.get(ch, re.escape(ch)) for ch in w))
    return r"\s+".join(pats)


def _serial_pattern(serial_no):
    words = str(serial_no or "").split()
    return r"(?<![A-Za-z0-9])" + r"\s*".join(re.escape(w) for w in words) + r"(?![A-Za-z0-9])"


def _find_equipment_in_text(conn, user, text):
    """Return equipment rows whose serial number appears in the free text (best match first)."""
    scope_sql, scope_params = _scope(user, "s")
    rows = conn.execute(_eq_select() + " WHERE e.active = 1" + scope_sql, scope_params).fetchall()
    text = _norm_digits(text)
    found = []
    for r in rows:
        if not r["serial_no"]:
            continue
        m = re.search(_serial_pattern(r["serial_no"]), text, re.IGNORECASE)
        if m:
            found.append((len(m.group(0)), r))
    found.sort(key=lambda x: -x[0])
    return [r for _, r in found]


def _find_site_in_text(conn, user, text):
    """Return the site whose name/code is mentioned in the free text (longest match), or None."""
    scope_sql, scope_params = _scope(user, "s")
    rows = conn.execute(
        "SELECT s.*, y.name AS yard_name FROM sites s JOIN yards y ON y.id = s.yard_id WHERE s.active = 1" + scope_sql,
        scope_params,
    ).fetchall()
    norm_text = _ar_fold(_norm_digits(text))
    compact_text = norm_text.replace(" ", "")
    best = None
    best_len = 0
    for s in rows:
        for cand in (s["name"], s["code"]):
            if not cand:
                continue
            cand_s = str(cand).strip()
            if len(cand_s) < 2:
                continue
            if cand_s.isascii():
                pat = r"(?<![a-z0-9])" + re.escape(cand_s.lower()) + r"(?![a-z0-9])"
                matched = bool(re.search(pat, norm_text, re.IGNORECASE))
                clen = len(cand_s)
            else:
                cfold = _ar_fold(cand_s)
                ccompact = cfold.replace(" ", "")
                matched = cfold in norm_text or (len(ccompact) >= 4 and ccompact in compact_text)
                clen = len(ccompact)
            if matched and clen > best_len:
                best = s
                best_len = clen
    return best


def _site_display(site):
    txt = f"{_site_emoji(site['id'])} {site['yard_name']} / {site['code']}"
    if site["name"] and site["name"] != site["code"]:
        txt += f" — {site['name']}"
    return txt


# ----------------------------------------------------------------------------
# "send any equipment" handling: assign to site / show current location / add new
# ----------------------------------------------------------------------------
_SERIAL_CAND_RE = re.compile(
    r"(?<![A-Za-z0-9#/-])([A-Za-z]{2,}[A-Za-z0-9#-]{0,14}"
    r"(?:\s+[0-9][A-Za-z0-9#-]{0,7})?"
    r"(?:\s*/\s*[A-Za-z0-9#-]{1,8})?)(?![A-Za-z0-9#/-])"
)
_MAINT_WORDS = (
    "صيان", "تغيير", "تغير", "تبديل", "تبدل", "اصلاح", "عطل", "اعطال",
    "فلتر", "فلاتر", "زيت", "زيوت", "شحم", "تشحيم", "هيدروليك",
    "خرطوم", "خراطيم", "مواسير", "ماتور", "موتور", "محرك", "ميكانيك",
    "كهرب", "لحام", "خراط", "فريز", "مرش", "طرمب", "طلمب", "سليندر",
    "اسطوان", "تسريب", "تهريب", "مكسور", "عمره", "فحص", "اختبار",
    "مارش", "دينامو", "بطار", "ردياتير", "رادياتير", "كلتش", "فتيس",
    "فرامل", "كاوتش", "اطار", "بلف", "بنوز", "بوجيه", "مولد", "كمبروسر",
    "بايظ", "خربان", "عطلان", "مش شغال",
)
_ADD_WORDS = ("اضف", "اضافه", "اضاف", "جديد", "جديده", "سجل", "تسجيل", "add", "new")
_SITE_ADD_WORDS = ("بريمه", "بريمات", "موقع", "مواقع", "rig", "site")


def _has_maintenance_intent(text):
    t = _ar_fold(text)
    return any(w in t for w in _MAINT_WORDS)


def _has_add_intent(text):
    t = _ar_fold(text)
    return any(w in t for w in _ADD_WORDS)


def _is_site_add_phrase(text):
    """Phrases like 'أضف بريمة MDC-12' are about adding a site/rig, not equipment."""
    t = _ar_fold(text)
    if "معد" in t or "equipment" in t:
        return False
    return _has_add_intent(text) and any(w in t for w in _SITE_ADD_WORDS)


def _looks_like_question(text):
    if "?" in text or "؟" in text:
        return True
    t = _ar_fold(text)
    return bool(re.search(r"(?:^|\s)(?:فين|وين|اين|هل|مكانها|مكانه)(?:\s|$)", t))


def _has_move_phrase(text):
    """True when text explicitly mentions a destination (في/إلى/على/نقل...)."""
    t = _ar_fold(text)
    return bool(re.search(r"(?:^|\s)(?:في|فى|الي|علي|نقل|انقل|سكن|تسكين)(?:\s|$)", t))


def _extract_new_serials(conn, text):
    """Latin+digit equipment-like codes in the text that are not site/yard codes."""
    text = _norm_digits(text)
    skip = set()
    for r in conn.execute("SELECT code FROM sites UNION SELECT code FROM yards"):
        if r[0]:
            skip.add(D.normalize_serial(r[0]))
    out, seen = [], set()
    for m in _SERIAL_CAND_RE.finditer(text):
        raw = re.sub(r"\s+", " ", m.group(1)).strip().upper()
        key = D.normalize_serial(raw)
        if len(key) < 3 or len(key) > 28 or key in skip or key in seen:
            continue
        if not any(ch.isdigit() for ch in key) or not any(ch.isalpha() for ch in key):
            continue
        seen.add(key)
        out.append(raw)
    return out


def _sync_equipment_status(conn, eq_id):
    """Keep equipment status in sync with open maintenance records (same rule as web app)."""
    cur_eq = conn.execute("SELECT status, current_site_id FROM equipment WHERE id = ?", (eq_id,)).fetchone()
    if not cur_eq:
        return
    open_count = conn.execute(
        "SELECT COUNT(*) AS c FROM maintenance WHERE equipment_id = ? AND status IN ('open', 'in_progress')",
        (eq_id,),
    ).fetchone()["c"]
    new_status = cur_eq["status"]
    if open_count > 0 and cur_eq["current_site_id"]:
        new_status = "under_maintenance"
    elif cur_eq["status"] == "under_maintenance" and open_count == 0:
        new_status = "located" if cur_eq["current_site_id"] else "unassigned"
    if new_status != cur_eq["status"]:
        conn.execute("UPDATE equipment SET status = ?, updated_at = ? WHERE id = ?", (new_status, D.now_str(), eq_id))


def _assign_equipment(conn, user, eq, site, reason):
    """Place/move equipment on a site and log the movement. Returns (changed, from_text)."""
    old_site_id = eq["current_site_id"]
    if old_site_id == site["id"]:
        return False, None
    now = D.now_str()
    from_text = D.site_label(conn, old_site_id) if old_site_id else None
    to_text = f"{site['yard_name']} / {site['code']}"
    new_status = "needs_inspection" if eq["status"] == "needs_inspection" else "located"
    conn.execute(
        "UPDATE equipment SET current_site_id = ?, status = ?, needs_review = 0, review_note = NULL, updated_at = ? WHERE id = ?",
        (site["id"], new_status, now, eq["id"]),
    )
    conn.execute(
        "INSERT INTO movements(equipment_id, from_site_id, to_site_id, from_text, to_text, moved_at, reason, source, created_by) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (eq["id"], old_site_id, site["id"], from_text, to_text, now, reason, "bot", user["id"]),
    )
    _sync_equipment_status(conn, eq["id"])
    D.log_audit(
        conn, user, "move", "equipment", eq["id"],
        f"{eq['serial_no']}: {from_text or 'غير مسكّن'} → {to_text}",
        {"source": "bot", "reason": reason, "to_site_id": site["id"]},
    )
    return True, from_text


def _handle_new_equipment(conn, token, chat_id, user, text, serials, site):
    now = D.now_str()
    notes = f"أضيفت عبر تليجرام بواسطة {user['full_name']}: {text}"[:500]
    created, skipped = [], []
    for serial in serials[:5]:
        key = D.normalize_serial(serial)
        ex = conn.execute("SELECT id, active, serial_no FROM equipment WHERE serial_key = ?", (key,)).fetchone()
        if ex:
            if not ex["active"]:
                skipped.append(f"<code>{esc(ex['serial_no'])}</code> موجودة لكنها معطّلة (غير مفعّلة)")
            continue
        status = "located" if site else "unassigned"
        cur = conn.execute(
            "INSERT INTO equipment(serial_no, serial_key, category_id, status, current_site_id, needs_review, notes, active, created_at, updated_at) "
            "VALUES(?,?,NULL,?,?,0,?,1,?,?)",
            (serial, key, status, site["id"] if site else None, notes, now, now),
        )
        eid = cur.lastrowid
        if site:
            to_text = f"{site['yard_name']} / {site['code']}"
            conn.execute(
                "INSERT INTO movements(equipment_id, from_site_id, to_site_id, from_text, to_text, moved_at, reason, source, created_by) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (eid, None, site["id"], None, to_text, now, "إضافة معدة جديدة عبر تليجرام", "bot", user["id"]),
            )
        created.append((eid, serial))
    conn.commit()
    for eid, serial in created:
        D.log_audit(
            conn, user, "create", "equipment", eid,
            f"{serial} — إضافة معدة جديدة عبر تليجرام"
            + (f" في {site['yard_name']} / {site['code']}" if site else " (غير مسكّنة)"),
            {"source": "bot", "site_id": site["id"] if site else None},
        )
    lines = []
    if len(created) == 1:
        eid, serial = created[0]
        lines.append(f"✅ <b>تمت إضافة معدة جديدة #{eid}</b>")
        lines.append(f"<b>المعدة:</b> <code>{esc(serial)}</code>")
        if site:
            lines.append(f"<b>الموقع الحالي:</b> {esc(_site_display(site))}")
            lines.append("<b>الحالة:</b> 🟢 مسكّنة (located)")
            lines.append("التصنيف: غير مصنف — يمكن تعيينه من الموقع.")
        else:
            lines.append("<b>الموقع الحالي:</b> غير مسكّن")
            lines.append("<b>الحالة:</b> ⚪ غير مسكّنة (unassigned)")
            lines.append(f"لتسكينها أرسل: <code>{esc(serial)} في [اسم الموقع]</code>")
    elif created:
        lines.append(f"✅ <b>تمت إضافة {len(created)} معدات جديدة:</b>")
        for eid, serial in created:
            lines.append(f"• <code>{esc(serial)}</code> (#{eid}) — " + (esc(_site_display(site)) if site else "غير مسكّنة"))
        if not site:
            lines.append("لتسكينها أرسل أرقام المعدات مع اسم الموقع.")
    for s in skipped[:5]:
        lines.append("⚠️ " + s)
    if not lines:
        lines.append("لم تتم إضافة أي معدة (موجودة بالفعل أو غير صالحة).")
    send_message(token, chat_id, "\n".join(lines))


def _handle_free_text(conn, token, chat_id, user, raw_text):
    """Any plain message: maintenance report, site assignment, location lookup, or new equipment."""
    text = _norm_digits(re.sub(r"\s+", " ", str(raw_text or "")).strip())
    if not text:
        return
    eqs = _find_equipment_in_text(conn, user, text)
    site = _find_site_in_text(conn, user, text)

    if eqs:
        if _has_maintenance_intent(text):
            _handle_report(conn, token, chat_id, user, text)
            return

        if site and not _looks_like_question(text):
            lines, any_moved = [], False
            for eq in eqs[:20]:
                changed, _ = _assign_equipment(conn, user, eq, site, "تسكين/نقل عبر تليجرام")
                if changed:
                    any_moved = True
                    lines.append(f"✅ تم تسكين <code>{esc(eq['serial_no'])}</code> في <b>{esc(_site_display(site))}</b>")
                else:
                    lines.append(f"📍 <code>{esc(eq['serial_no'])}</code> مسكّنة بالفعل في <b>{esc(_site_display(site))}</b>")
            conn.commit()
            if len(eqs) == 1:
                fresh = conn.execute(_eq_select() + " WHERE e.id = ?", (eqs[0]["id"],)).fetchone()
                head = lines[0]
                body = [
                    f"<b>المعدة:</b> <code>{esc(fresh['serial_no'])}</code>",
                    f"<b>الموقع الحالي:</b> {esc(_where_clause(fresh))}"
                    + (f" — {esc(fresh['site_name'])}" if fresh["site_name"] and fresh["site_name"] != fresh["site_code"] else ""),
                    f"<b>الحالة:</b> {STATUS_EMOJI.get(fresh['status'], '')} {esc(D.STATUS_LABELS.get(fresh['status'], fresh['status']))}",
                ]
                send_message(token, chat_id, head + "\n" + "\n".join(body))
            else:
                header = f"<b>تم تحديث مواقع {len(eqs)} معدة:</b>" if any_moved else "<b>المعدات مسكّنة بالفعل:</b>"
                send_message(token, chat_id, header + "\n" + "\n".join(lines))
            return

        # Explicit destination (في/إلى/نقل...) but the site name is unknown
        if (
            not _looks_like_question(text)
            and not _has_maintenance_intent(text)
            and _has_move_phrase(text)
        ):
            send_message(
                token, chat_id,
                f"⚠️ وجدت المعدة <code>{esc(eqs[0]['serial_no'])}</code> لكن لم أجد موقعاً بهذا الاسم ضمن صلاحيتك، فلم أغيّر موقعها.\n"
                f"<b>الموقع الحالي:</b> {esc(_where_clause(eqs[0]))}\n"
                "تحقق من اسم الموقع أو اعرض المواقع: /rigs\n"
                "مثال: <code>SKPU 40 في أبو سنان</code>",
            )
            return

        # no (assignable) site: reply with current location / details
        if len(eqs) == 1:
            send_message(token, chat_id, _fmt_eq_details(conn, eqs[0]))
        else:
            lines = [f"<b>المعدات المذكورة ({len(eqs)}):</b>"] + [_fmt_eq_short(e) for e in eqs[:15]]
            send_message(token, chat_id, "\n".join(lines))
        return

    serials = _extract_new_serials(conn, text)
    if serials and not _looks_like_question(text) and not _has_maintenance_intent(text):
        if _is_site_add_phrase(text):
            if user["role"] == "admin":
                send_message(
                    token, chat_id,
                    "لإضافة بريمة/موقع جديد استخدم:\n<code>/addrig اليارد الكود الاسم</code>\n"
                    "مثال: <code>/addrig Ghareb MDC-12 بريمة MDC-12</code>\n"
                    "ولإضافة معدة جديدة: <code>أضف معدة SKPU 99 في أبو سنان</code>",
                )
            else:
                send_message(
                    token, chat_id,
                    "لإضافة بريمة/موقع في ياردك استخدم:\n<code>/addrig الكود الاسم</code>\n"
                    "مثال: <code>/addrig MDC-12 بريمة MDC-12</code>",
                )
            return
        if site or _has_add_intent(text):
            if user["role"] != "admin" and not site:
                site_hint = conn.execute(
                    "SELECT code FROM sites WHERE yard_id = ? AND active = 1 ORDER BY id LIMIT 1",
                    (user["yard_id"] or -1,),
                ).fetchone()
                ex_site = site_hint["code"] if site_hint else "[كود الموقع]"
                send_message(
                    token, chat_id,
                    f"لتسجيل معدة جديدة حدد موقعاً من ياردك، مثال:\n<code>أضف معدة {esc(serials[0])} في {esc(ex_site)}</code>",
                )
                return
            _handle_new_equipment(conn, token, chat_id, user, text, serials, site)
            return

    if serials:
        send_message(
            token, chat_id,
            f"لم أجد المعدة <code>{esc(serials[0])}</code> في النظام.\n"
            f"لو هي معدة جديدة أرسل: <code>أضف معدة {esc(serials[0])} في [اسم الموقع]</code>\n"
            "أو استخدم <code>/eq رقم المعدة</code> للبحث.",
        )
        return
    send_message(
        token, chat_id,
        "⚠️ لم أجد رقم معدة معروفاً في رسالتك. اكتب الرقم كما هو مكتوب على المعدة، مثال:\n"
        "<code>SKPU 40 تم تغيير فلتر الزيت</code>\n"
        "• للتسكين/النقل: <code>SKPU 40 في أبو سنان</code>\n"
        "• لإضافة معدة جديدة: <code>أضف معدة SKPU 99 في أبو سنان</code>\n"
        "• لقائمة المواقع: /rigs — للمساعدة: /help",
    )


def _extract_parts(text):
    items = []

    def add(item):
        item = re.sub(r"\s+", " ", item).strip(" .،,-+")
        if item and item not in items and not any(item in x for x in items):
            items.append(item)

    for m in re.finditer(
        r"(\d+(?:[.,]\d+)?)\s*(لتر|لترا|ليتر|liter|litre|كيلو|كجم|كيلوجرام|متر)\s*"
        r"((?:[^\W\d_]+(?:\s+(?![وف][^\W\d_]+\b)[^\W\d_]+){0,2})?)",
        text,
        re.IGNORECASE,
    ):
        qty, unit, item = m.group(1), m.group(2), (m.group(3) or "").strip()
        add(f"{qty} {unit} {item}".strip())
    for m in re.finditer(r"فلتر(?:\s+(?![وف][^\W\d_]+\b)[^\W\d_]+)?", text):
        add(m.group(0))
    for m in re.finditer(
        r"زيت\s+(?:الماتور|ماتور|الهيدروليك|هيدروليك|المحرك|محرك|الفتيس|فتيس|الجاز|جاز|الديزل|ديزل|الفرامل|فرامل|الباور|باور)",
        text,
    ):
        add(m.group(0))
    for m in re.finditer(r"شحم|تشحيم", text):
        add(m.group(0))
    return " + ".join(items)


def _detect_mtype(text):
    t = _ar_fold(text)
    if any(k in t for k in ("كبري", "عمره", "overhaul")):
        return "major"
    if any(k in t for k in ("فحص", "اختبار", "inspection")):
        return "inspection"
    if any(k in t for k in ("وقايه", "preventive")):
        return "preventive"
    if any(k in t for k in ("طاريه", "علاجيه", "corrective")):
        return "corrective"
    if any(k in t for k in _PREVENTIVE_WORDS):
        return "preventive"
    return "corrective"


def _handle_report(conn, token, chat_id, user, raw_text):
    """Parse a free-text maintenance report and save it to the website DB."""
    text = _norm_digits(re.sub(r"\s+", " ", str(raw_text or "")).strip())
    hint = (
        "اكتب رقم المعدة مع وصف العمل، مثال:\n"
        "<code>SKPU 40 متواجدة بأبو سنان وتم تغيير فلتر الزيت وإضافة 18 لتر زيت هيدروليك</code>"
    )
    if not text:
        send_message(token, chat_id, hint)
        return True
    eqs = _find_equipment_in_text(conn, user, text)
    if not eqs:
        send_message(token, chat_id, "لم أجد رقم معدة معروفاً في رسالتك.\n" + hint)
        return True
    if len(eqs) > 1:
        names = "، ".join(f"<code>{esc(e['serial_no'])}</code>" for e in eqs[:5])
        send_message(token, chat_id, f"الرسالة تحتوي أكثر من معدة: {names}\nاكتب تقريراً لمعدة واحدة في كل رسالة.")
        return True
    eq = eqs[0]
    site = _find_site_in_text(conn, user, text)

    work = re.sub(_serial_pattern(eq["serial_no"]), " ", text, flags=re.IGNORECASE)
    if site:
        alts = [p for p in (
            _flex_pattern(site["name"]) if site["name"] else "",
            _flex_pattern(site["code"]) if site["code"] else "",
        ) if p]
        if alts:
            work = re.sub(
                r"(?:(?:متواجد[ةه]?|موجود[ةه]?)\s*)?(?:في\s+|ب)?\s*(?:" + "|".join(alts) + ")",
                " ", work, flags=re.IGNORECASE,
            )
    work = re.sub(r"\s+", " ", work).strip()
    prev = None
    while prev != work:
        prev = work
        work = _REPORT_FILLER_RE.sub("", work).strip()
    work = re.sub(r"^[و،,.\-:]+\s*", "", work).strip(" .،,-:")
    if len(work) < 2:
        send_message(token, chat_id, f"وجدت المعدة <code>{esc(eq['serial_no'])}</code> لكن لم أجد وصف العمل.\n" + hint)
        return True

    title = work if len(work) <= 200 else work[:197] + "…"
    folded = _ar_fold(work)
    pending = any(w in folded for w in _PENDING_WORDS)
    mtype = _detect_mtype(work)
    parts = _extract_parts(work)
    status = "open" if pending else "done"
    today = date.today().isoformat()
    dup = conn.execute(
        "SELECT id FROM maintenance WHERE equipment_id = ? AND reported_at = ? AND title = ? AND created_by = ? ORDER BY id DESC LIMIT 1",
        (eq["id"], today, title, user["id"]),
    ).fetchone()
    if dup:
        send_message(
            token, chat_id,
            f"⚠️ يبدو أن هذا التقرير مسجّل مسبقاً برقم #{dup['id']} لنفس المعدة والعمل اليوم، فلم أضفه مرة أخرى.\n"
            f"للتأكد من المعدة أرسل: <code>/eq {esc(eq['serial_no'])}</code>",
        )
        return True
    now = D.now_str()
    new_site_id = site["id"] if site else eq["current_site_id"]
    cur = conn.execute(
        "INSERT INTO maintenance(equipment_id, site_id, mtype, title, description, status, priority, "
        "reported_at, started_at, completed_at, cost, parts, vendor, notes, created_by, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (eq["id"], new_site_id, mtype, title, text, status, "normal", today, today,
         None if pending else today, 0, parts, "", "", user["id"], now, now),
    )
    mid = cur.lastrowid

    moved = False
    to_text = None
    if site and eq["current_site_id"] != site["id"]:
        from_id = eq["current_site_id"]
        from_text = D.site_label(conn, from_id)
        to_text = f"{site['yard_name']} / {site['code']}"
        conn.execute(
            "INSERT INTO movements(equipment_id, from_site_id, to_site_id, from_text, to_text, moved_at, reason, source, created_by) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (eq["id"], from_id, site["id"], from_text, to_text, now,
             "تحديث موقع من تقرير صيانة عبر تليجرام", "bot", user["id"]),
        )
        conn.execute(
            "UPDATE equipment SET current_site_id = ?, status = ?, needs_review = 0, review_note = NULL, updated_at = ? WHERE id = ?",
            (site["id"], "needs_inspection" if eq["status"] == "needs_inspection" else "located", now, eq["id"]),
        )
        moved = True

    # keep equipment status in sync with open maintenance records (same rule as the web app)
    _sync_equipment_status(conn, eq["id"])
    conn.commit()
    D.log_audit(conn, user, "create", "maintenance", mid, f"{eq['serial_no']} — {title}",
                {"source": "bot", "mtype": mtype, "status": status})
    if moved:
        D.log_audit(conn, user, "move", "equipment", eq["id"],
                    f"{eq['serial_no']}: {from_text or 'غير مسكّن'} → {to_text}",
                    {"source": "bot", "reason": "تحديث موقع من تقرير صيانة عبر تليجرام"})

    where = _site_display(site) if site else _where_clause(eq)
    lines = [
        f"✅ <b>تم تسجيل تقرير الصيانة #{mid}</b>",
        f"🔧 <b>المعدة:</b> <code>{esc(eq['serial_no'])}</code>"
        + (f" — {esc(eq['category_name'])}" if eq["category_name"] else ""),
        f"🏗️ <b>الموقع:</b> {esc(where)}",
        f"🛠️ <b>النوع:</b> {esc(D.MTYPE_LABELS.get(mtype, mtype))}",
        f"📝 <b>الأعمال:</b> {esc(title)}",
    ]
    if parts:
        lines.append(f"🧩 <b>القطع:</b> {esc(parts)}")
    if pending:
        lines.append("🔴 <b>الحالة:</b> مفتوحة (تحت الصيانة — لم تُنتهَ بعد)")
    else:
        lines.append(f"🟢 <b>الحالة:</b> منتهية — {today}")
    if moved:
        lines.append(f"🚚 <b>تم تحديث موقع المعدة</b> إلى: {esc(where)}")
    lines.append(f"لعرض التفاصيل: /eq {esc(eq['serial_no'])}")
    send_message(token, chat_id, "\n".join(lines))
    return True


def _start_text(user):
    if not user:
        return _help_text(False)
    return (
        f"👋 مرحباً <b>{esc(user['full_name'])}</b> — حسابك مرتبط بنجاح ✅\n"
        "أسرع طريقة: أرسل رسالة واحدة بنص حر:\n"
        "• صيانة: <code>SKPU 40 تم تغيير فلتر الزيت في أبو سنان</code>\n"
        "• موقع معدة: <code>SKPU 40</code>\n"
        "• معدة جديدة: <code>أضف معدة SKPU 99 في أبو سنان</code>\n"
        "استخدم أزرار الأسفل للمهام السريعة، أو /help لكل الأوامر."
    )


def _help_text(linked=True):
    base = (
        "<b>المهام الأساسية — أرسلها كنص حر بدون أوامر:</b>\n"
        "• <code>SKPU 40</code> ← موقع المعدة الحالي وبياناتها\n"
        "• <code>SKPU 40 في أبو سنان</code> ← تسكين/نقل المعدة للموقع\n"
        "• <code>SKPU 40 تم تغيير فلتر الزيت</code> ← تقرير صيانة تلقائي\n"
        "• <code>أضف معدة SKPU 99 في أبو سنان</code> ← إضافة معدة جديدة\n"
        "\n<b>الأوامر:</b>\n"
        "/eq الرقم — استعلام عن معدة (مثال: <code>/eq SKPU 01</code>)\n"
        "/site الكود — حصر معدات موقع/بريمة (مثال: <code>/site MDC-9</code>)\n"
        "/rigs — قائمة المواقع/البريمات وأعداد المعدات\n"
        "/maint — الصيانات المفتوحة\n"
        "/my — آخر تقاريري\n"
        "/due — المعدات المستحقة للفحص خلال 30 يوم\n"
        "/move الرقم كود_الموقع — نقل معدة (مثال: <code>/move SKPU 01 PN#4</code>)\n"
        "/status الرقم الحالة — تحديث حالة\n"
        "  الحالات: located / under_maintenance / idle / in_transit / out_of_service / needs_inspection\n"
        "/mt الرقم | النوع | الوصف — تسجيل صيانة (corrective / preventive / major / inspection)\n"
        "/report — تسجيل صيانة بنص حر\n"
        "/addrig [اليارد] الكود [الاسم] — إضافة بريمة/موقع (للأدمن: اكتب اليارد أولاً)\n"
        "/link كود — ربط الحساب\n"
        "/help — هذه القائمة"
    )
    if linked:
        return base
    return (
        "👋 <b>مرحباً بك في بوت إدارة المعدات والصيانة.</b>\n"
        "لربط حسابك: افتح الموقع ← الملف الشخصي ← انسخ كود الربط، ثم أرسل:\n"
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
    text = (msg.get("text") or msg.get("caption") or "").strip()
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
        # Deep link: t.me/<bot>?start=<link_code> links the account automatically
        if cmd == "/start" and args and not user:
            cmd = "/link"

        if cmd == "/start":
            if user:
                send_message(token, chat_id, _start_text(user), reply_markup=MAIN_KB)
            else:
                send_message(token, chat_id, _help_text(False))
            return

        if cmd == "/help":
            send_message(
                token, chat_id, _help_text(linked=bool(user)),
                reply_markup=MAIN_KB if user else None,
            )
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
            if user and target["id"] != user["id"]:
                send_message(token, chat_id, "❌ هذا التليجرام مرتبط بالفعل بحساب آخر. ألغِ الربط من الموقع أولاً.")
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
            D.log_audit(conn, target, "link", "user", target["id"],
                        f"ربط حساب {target['full_name']} بتليجرام", {"source": "bot"})
            send_message(
                token, chat_id,
                f"✅ تم ربط الحساب: <b>{esc(target['full_name'])}</b> ({esc(D.ROLE_LABELS.get(target['role'], target['role']))}).\n\n"
                + _start_text(target),
                reply_markup=MAIN_KB,
            )
            return

        if not user:
            send_message(
                token, chat_id,
                "🔒 هذا الحساب غير مرتبط بعد. افتح الموقع ← الملف الشخصي ← انسخ كود الربط، ثم أرسل:\n"
                "<code>/link 123456</code>",
            )
            return

        # ---- reply-keyboard shortcuts (arrive as plain text) ----
        if not cmd:
            kb_text = text.strip()
            if kb_text == "🔧 تقرير صيانة":
                send_message(
                    token, chat_id,
                    "✍️ اكتب رقم المعدة ووصف العمل في رسالة واحدة، مثال:\n"
                    "<code>SKPU 40 تم تغيير فلتر الزيت في أبو سنان</code>",
                    reply_markup=MAIN_KB,
                )
                return
            if kb_text == "📍 أين المعدة؟":
                send_message(
                    token, chat_id, "اكتب رقم المعدة فقط، مثال: <code>SKPU 40</code>",
                    reply_markup=MAIN_KB,
                )
                return
            if kb_text == "➕ إضافة معدة جديدة":
                send_message(
                    token, chat_id,
                    "اكتب: <code>أضف معدة SKPU 99 في أبو سنان</code>",
                    reply_markup=MAIN_KB,
                )
                return
            if kb_text == "🧾 تقاريري الأخيرة":
                cmd, args = "/my", ""
            elif kb_text == "🏗️ المواقع والبريمات":
                cmd, args = "/rigs", ""
            elif kb_text == "❓ المساعدة":
                send_message(token, chat_id, _help_text(True), reply_markup=MAIN_KB)
                return

        # ---- linked commands ----
        if cmd in ("/eq", "/equipment", "/معدة", "/where", "/اين"):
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
                    lines.append(f"• {_site_emoji(r['id'])} <code>{esc(r['code'])}</code>{kind} — {r['eq_count']} معدة")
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
                    f"<b>الموقع:</b> {esc(_site_display(site))}",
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

        elif cmd in ("/my", "/تقاريري"):
            rows = conn.execute(
                """SELECT m.id, m.title, m.mtype, m.status, m.reported_at, e.serial_no
                   FROM maintenance m JOIN equipment e ON e.id = m.equipment_id
                   WHERE m.created_by = ? ORDER BY m.id DESC LIMIT 5""",
                (user["id"],),
            ).fetchall()
            if not rows:
                send_message(
                    token, chat_id,
                    "📭 لم تسجّل أي تقرير صيانة بعد.\nجرّب: <code>SKPU 40 تم تغيير فلتر الزيت</code>",
                )
                return
            lines = ["🧾 <b>آخر تقاريري:</b>"]
            for m in rows:
                lines.append(
                    f"#{m['id']} {MSTATUS_EMOJI.get(m['status'], '')} <code>{esc(m['serial_no'])}</code> — "
                    f"{esc(D.MTYPE_LABELS.get(m['mtype'], m['mtype']))}: {esc(m['title'])}"
                    + (f" — {esc(m['reported_at'])}" if m["reported_at"] else "")
                )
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
            cur = conn.execute(
                "INSERT INTO sites(code, name, yard_id, owner_id, site_type, active, notes, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (code, name, yard["id"], None, "rig", 1,
                 f"أُضيف عبر تليجرام بواسطة {user['full_name']}", now, now),
            )
            conn.commit()
            D.log_audit(conn, user, "create", "site", cur.lastrowid,
                        f"{code} — {name} ({yard['name']})", {"source": "bot"})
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

        elif cmd in ("/report", "/تقرير"):
            _handle_report(conn, token, chat_id, user, args)

        elif cmd in ("/maint", "/maintenance", "/صيانة"):
            if args:
                _handle_report(conn, token, chat_id, user, args)
                return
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
            D.log_audit(conn, user, "status", "equipment", eq["id"],
                        f"{eq['serial_no']}: {old_label} → {D.STATUS_LABELS.get(new_status, new_status)}",
                        {"source": "bot", "from": eq["status"], "to": new_status})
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
            D.log_audit(conn, user, "move", "equipment", eq["id"],
                        f"{eq['serial_no']}: {from_text or 'غير مسكّن'} → {to_text}",
                        {"source": "bot", "reason": "نقل عبر تليجرام", "to_site_id": site["id"]})
            send_message(token, chat_id, f"✅ تم نقل <code>{esc(eq['serial_no'])}</code> من {esc(from_text or 'غير مسكّن')} إلى <b>{esc(to_text)}</b>")

        elif cmd in ("/mt", "/maintenance_new", "/صيانة_جديدة"):
            if args and "|" not in args:
                _handle_report(conn, token, chat_id, user, args)
                return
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
            D.log_audit(conn, user, "create", "maintenance", cur.lastrowid, f"{eq['serial_no']} — {title}",
                        {"source": "bot", "mtype": mtype, "status": "open"})
            send_message(
                token, chat_id,
                f"✅ تم تسجيل صيانة #{cur.lastrowid} للمعدة <code>{esc(eq['serial_no'])}</code>: "
                f"{esc(D.MTYPE_LABELS.get(mtype, mtype))} — {esc(title)} (مفتوحة)",
            )

        else:
            if not cmd:
                _handle_free_text(conn, token, chat_id, user, text)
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
    conn = D.get_db()
    try:
        saved = (D.get_setting(conn, "telegram_update_offset", "") or "").strip()
    finally:
        conn.close()
    try:
        offset = int(saved) if saved else None
    except ValueError:
        offset = None
    last_cmd_token = None
    while not (stop_event and stop_event.is_set()):
        token = ""
        enabled = "0"
        try:
            conn = D.get_db()
            try:
                token = (D.get_setting(conn, "telegram_bot_token", "") or "").strip()
                enabled = D.get_setting(conn, "telegram_enabled", "0") or "0"
            finally:
                conn.close()
            if not token or enabled != "1":
                last_cmd_token = None
                time.sleep(3)
                continue

            if token != last_cmd_token and sync_commands(token):
                last_cmd_token = token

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
            try:
                resp = requests.get(url, params=params, timeout=35)
                data = resp.json()
            except (requests.RequestException, ValueError):
                time.sleep(3)
                continue
            if not data.get("ok"):
                _LOG.warning("getUpdates failed: %s", str(data.get("description") or "")[:200])
                time.sleep(3)
                continue
            updates = data.get("result") or []

            conn = D.get_db()
            try:
                D.set_setting(conn, "bot_heartbeat", D.now_str())
                conn.commit()
            finally:
                conn.close()

            for u in updates:
                try:
                    uid = int(u.get("update_id"))
                except (TypeError, ValueError):
                    continue
                if offset is not None and uid < offset:
                    continue
                offset = uid + 1
                try:
                    handle_update(token, u)
                except Exception:
                    traceback.print_exc()
            if updates and offset is not None:
                try:
                    conn = D.get_db()
                    try:
                        D.set_setting(conn, "telegram_update_offset", str(offset))
                        conn.commit()
                    finally:
                        conn.close()
                except Exception:
                    traceback.print_exc()
        except Exception:
            traceback.print_exc()
            time.sleep(3)


def run_bot_forever():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    poll_loop()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    D.init_db()
    print("Telegram bot polling started...")
    poll_loop()
