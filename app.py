# -*- coding: utf-8 -*-
"""TRS Workflow – Flask web application (equipment, sites/rigs, maintenance, import, reports)."""
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import traceback
import uuid
from datetime import date, datetime, timedelta
from functools import wraps
from io import BytesIO
from urllib.parse import urlencode

import requests
from flask import (
    Flask, Response, abort, flash, g, redirect, render_template, request, send_file,
    session, url_for,
)
from markupsafe import Markup, escape
from werkzeug.security import check_password_hash, generate_password_hash

import db as D
import importer as IMP
import reports as R
import bot as BOT
from bot import notify_async

PER_PAGE = 25

BASE_FROM = """
FROM equipment e
LEFT JOIN categories c ON c.id = e.category_id
LEFT JOIN sites s ON s.id = e.current_site_id
LEFT JOIN yards y ON y.id = s.yard_id
LEFT JOIN owners o ON o.id = y.owner_id
LEFT JOIN owners so ON so.id = s.owner_id
"""

EQ_SELECT = """
SELECT e.*, c.name AS category_name, c.name_ar AS category_ar,
       s.code AS site_code, s.name AS site_name, s.site_type, s.yard_id AS yard_id,
       y.name AS yard_name, y.code AS yard_code, COALESCE(so.name, o.name) AS owner_name
""" + BASE_FROM

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")

# Fallback audit mapping for POST endpoints: endpoint -> (action, entity).
# A route may override/enrich this via g.audit (see audit_note()).
AUDIT_ENDPOINTS = {
    "equipment_location": ("move", "equipment"),
    "equipment_edit": ("update", "equipment"),
    "equipment_review": ("update", "equipment"),
    "equipment_toggle": ("status", "equipment"),
    "maintenance_new": ("create", "maintenance"),
    "maintenance_edit": ("update", "maintenance"),
    "maintenance_status": ("status", "maintenance"),
    "site_new": ("create", "site"),
    "site_edit": ("update", "site"),
    "site_delete": ("delete", "site"),
    "bulk_new": ("create", "bulk_item"),
    "bulk_edit": ("update", "bulk_item"),
    "bulk_delete": ("delete", "bulk_item"),
    "import_page": ("import", "import"),
    "user_new": ("create", "user"),
    "user_edit": ("update", "user"),
    "settings_telegram": ("settings", "settings"),
    "settings_google": ("settings", "settings"),
    "owner_save": (None, "owner"),
    "owner_delete": ("delete", "owner"),
    "yard_save": (None, "yard"),
    "yard_delete": ("delete", "yard"),
    "category_save": (None, "category"),
    "category_delete": ("delete", "category"),
    "profile_password": ("update", "user"),
    "profile_refresh_code": ("update", "user"),
    "profile_unlink": ("update", "user"),
}
# Form keys whose values are never stored in the audit log.
SENSITIVE_FORM_BITS = ("password", "csrf", "token", "secret")


# ============================================================================
# helpers
# ============================================================================
def esc(v):
    return str(escape("" if v is None else v))


def to_int(value, default=None):
    try:
        if value is None or str(value).strip() == "":
            return default
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def to_float(value, default=0.0):
    try:
        s = str(value).replace(",", "").strip()
        return float(s) if s else default
    except (TypeError, ValueError):
        return default


def clean_text(value):
    if value is None:
        return None
    s = " ".join(str(value).split()).strip()
    return s or None


def clean_multiline(value):
    if value is None:
        return None
    s = str(value).replace("\r\n", "\n").strip()
    return s or None


def valid_date(value):
    s = (value or "").strip()
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None


def is_ajax():
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def effective_yard(user):
    if user["role"] == "admin":
        return None
    return user["yard_id"] if user["yard_id"] is not None else -1


def can_access_equipment(user, eq):
    if user["role"] == "admin":
        return True
    return eq["yard_id"] is not None and eq["yard_id"] == user["yard_id"]


def paginate(total, page, per_page=PER_PAGE):
    pages = max(1, math.ceil(total / per_page)) if total else 1
    page = min(max(1, page or 1), pages)
    base = {k: v for k, v in request.args.items() if k != "page" and v not in ("", None)}

    def page_url(p):
        args = dict(base)
        args["page"] = p
        return url_for(request.endpoint, **request.view_args, **args)

    lo = max(1, page - 2)
    hi = min(pages, page + 2)
    return {
        "page": page, "pages": pages, "total": total, "per_page": per_page,
        "offset": (page - 1) * per_page, "has_prev": page > 1, "has_next": page < pages,
        "page_url": page_url, "page_numbers": list(range(lo, hi + 1)),
    }


def notify_text(text, yard_id=None, admin_only=False):
    notify_async(text, yard_id=yard_id, admin_only=admin_only)


# ============================================================================
# app factory
# ============================================================================
def create_app():
    app = Flask(__name__)
    app.secret_key = D.load_secret()
    app.config.update(
        MAX_CONTENT_LENGTH=25 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("TRS_COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes"),
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    )
    if os.environ.get("TRS_BEHIND_PROXY", "").strip().lower() in ("1", "true", "yes"):
        # Trust X-Forwarded-* headers from the hosting reverse proxy (Render & similar)
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)

    D.init_db()
    try:
        IMP.ensure_initial_import()
    except Exception:
        traceback.print_exc()

    # in-memory login throttling (single-process hosts: PythonAnywhere, Render, local)
    login_fails = {}
    login_lock = threading.Lock()
    LOGIN_MAX_FAILS = 5
    LOGIN_WINDOW = 600

    # ---------------- db ----------------
    def db():
        if "db" not in g:
            g.db = D.get_db()
        return g.db

    @app.teardown_appcontext
    def close_db(exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    # ---------------- auth/csrf hooks ----------------
    @app.before_request
    def before_request():
        g.user = None
        uid = session.get("user_id")
        if uid:
            u = db().execute(
                "SELECT u.*, y.name AS yard_name FROM users u LEFT JOIN yards y ON y.id = u.yard_id WHERE u.id = ?",
                (uid,),
            ).fetchone()
            if u and u["active"]:
                g.user = u
            else:
                session.pop("user_id", None)
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        # Telegram webhook posts are authenticated by their own secret (path + header), not by a browser session
        if request.method == "POST" and request.endpoint != "telegram_webhook":
            sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
            if not hmac.compare_digest(str(sent), str(session.get("csrf_token", ""))):
                abort(400, description="انتهت صلاحية الجلسة أو الطلب غير صالح. أعد تحميل الصفحة وحاول مرة أخرى.")

    def login_required(f):
        @wraps(f)
        def wrapper(*a, **kw):
            if not g.user:
                return redirect(url_for("login", next=request.full_path if request.method == "GET" else None))
            return f(*a, **kw)
        return wrapper

    def admin_required(f):
        @wraps(f)
        def wrapper(*a, **kw):
            if not g.user:
                return redirect(url_for("login"))
            if g.user["role"] != "admin":
                abort(403)
            return f(*a, **kw)
        return wrapper

    # ---------------- audit trail ----------------
    def audit_note(**kw):
        """Enrich the audit row written by audit_after() for the current request."""
        cur = g.get("audit") or {}
        cur.update({k: v for k, v in kw.items() if v is not None})
        g.audit = cur

    AUDIT_SUMMARY_KEYS = (
        "title", "full_name", "name", "code", "description", "category",
        "username", "serial_no", "org_name", "reason",
    )

    def _audit_summary(form):
        for key in AUDIT_SUMMARY_KEYS:
            v = clean_text(form.get(key))
            if v:
                return v[:160]
        return ""

    def _audit_details(form):
        out = {}
        for k, v in form.items():
            if len(out) >= 40:
                break
            kl = k.lower()
            if any(bit in kl for bit in SENSITIVE_FORM_BITS):
                continue
            if v in ("", None):
                continue
            out[k] = v[:300]
        return out

    def _audit_entity_id():
        va = request.view_args or {}
        for key in ("eq_id", "mid", "site_id", "item_id", "user_id", "oid", "yid", "cid"):
            if key in va:
                return va[key]
        return None

    @app.after_request
    def audit_after(response):
        try:
            if request.method != "POST" or not request.endpoint:
                return response
            if response.status_code >= 400:
                return response
            ep = request.endpoint
            if ep in ("login", "logout", "telegram_webhook"):
                return response
            info = g.get("audit") or {}
            # Only log real changes: routes call audit_note() right after a successful commit.
            # Failed/invalid submissions (which may re-render or redirect with an error) are never logged.
            if not info:
                return response
            meta = AUDIT_ENDPOINTS.get(ep)
            form = request.form
            action = info.get("action") or (meta[0] if meta and meta[0] else None)
            if action is None:
                action = "update" if (form.get("id") or "").strip() else "create"
            entity = info.get("entity") or (meta[1] if meta else None)
            entity_id = info.get("entity_id")
            if entity_id is None:
                entity_id = _audit_entity_id()
            if entity_id is None and entity == "user" and g.get("user"):
                entity_id = g.user["id"]
            summary = info.get("summary") if info.get("summary") is not None else _audit_summary(form)
            details = info.get("details") if info.get("details") is not None else _audit_details(form)
            D.log_audit(
                db(), g.get("user"), action, entity, entity_id, summary, details,
                (request.remote_addr or "").strip() or None,
            )
        except Exception:
            traceback.print_exc()
        return response

    # ---------------- Google sign-in config ----------------
    def google_config(conn):
        """Returns (enabled, client_id, client_secret) from settings."""
        cid = (D.get_setting(conn, "google_client_id", "") or "").strip()
        csec = (D.get_setting(conn, "google_client_secret", "") or "").strip()
        enabled = D.get_setting(conn, "google_enabled", "0") == "1"
        return enabled, cid, csec

    def google_ready(conn):
        enabled, cid, csec = google_config(conn)
        return bool(enabled and cid and csec)

    # ---------------- template helpers ----------------
    def badge_html(label, cls):
        return Markup(f'<span class="badge badge-{cls}">{escape(label)}</span>')

    @app.template_filter("status_badge")
    def f_status_badge(code):
        return badge_html(D.STATUS_LABELS.get(code, code), D.STATUS_CLASSES.get(code, "muted"))

    @app.template_filter("mstatus_badge")
    def f_mstatus_badge(code):
        return badge_html(D.MSTATUS_LABELS.get(code, code), D.MSTATUS_CLASSES.get(code, "muted"))

    @app.template_filter("mtype_badge")
    def f_mtype_badge(code):
        return badge_html(D.MTYPE_LABELS.get(code, code), "info")

    @app.template_filter("priority_badge")
    def f_priority_badge(code):
        return badge_html(D.PRIORITY_LABELS.get(code, code), D.PRIORITY_CLASSES.get(code, "muted"))

    @app.template_filter("money")
    def f_money(v):
        try:
            return f"{float(v or 0):,.2f}"
        except (TypeError, ValueError):
            return v

    @app.template_filter("num")
    def f_num(v):
        try:
            f = float(v or 0)
            return str(int(f)) if f.is_integer() else f"{f:,.2f}"
        except (TypeError, ValueError):
            return v

    @app.template_filter("dt")
    def f_dt(v):
        if not v:
            return "—"
        return str(v).replace("T", " ")[:16]

    @app.template_filter("loc_hue")
    def f_loc_hue(site_id):
        """Distinct, stable hue per site (golden-angle spread) for location color badges."""
        try:
            return int(round((int(site_id) * 137.508) % 360))
        except (TypeError, ValueError):
            return 205

    @app.context_processor
    def inject_globals():
        conn = db()
        org_name = D.get_setting(conn, "org_name", "TRS – إدارة المعدات والصيانات")
        gs = {
            r["key"]: r["value"]
            for r in conn.execute(
                "SELECT key, value FROM settings WHERE key IN ('google_enabled', 'google_client_id', 'google_client_secret')"
            )
        }
        google_login_enabled = bool(
            gs.get("google_enabled") == "1"
            and (gs.get("google_client_id") or "").strip()
            and (gs.get("google_client_secret") or "").strip()
        )
        cu = g.get("user")
        return dict(
            current_user=cu,
            csrf_token=session.get("csrf_token", ""),
            org_name=org_name,
            google_login_enabled=google_login_enabled,
            pending_yard=bool(cu and cu["role"] != "admin" and cu["yard_id"] is None),
            L=dict(
                status=D.STATUS_LABELS, mtype=D.MTYPE_LABELS, mstatus=D.MSTATUS_LABELS,
                priority=D.PRIORITY_LABELS, role=D.ROLE_LABELS, site_type=D.SITE_TYPE_LABELS,
                source=D.SOURCE_LABELS, audit_action=D.AUDIT_ACTION_LABELS,
                audit_entity=D.AUDIT_ENTITY_LABELS,
            ),
            today=D.today_str(),
            year=datetime.now().year,
        )

    # ========================================================================
    # AUTH
    # ========================================================================
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for("dashboard"))
        if request.method == "POST":
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            client_ip = (request.remote_addr or "").strip()
            rl_key = f"{client_ip}|{username.lower()}"
            now_ts = time.time()
            with login_lock:
                recent = [t for t in login_fails.get(rl_key, []) if now_ts - t < LOGIN_WINDOW]
                locked = len(recent) >= LOGIN_MAX_FAILS
                if locked:
                    login_fails[rl_key] = recent
                else:
                    if len(login_fails) > 5000:
                        login_fails.clear()
                    if recent:
                        login_fails[rl_key] = recent
                    else:
                        login_fails.pop(rl_key, None)
            if locked:
                flash("محاولات دخول كثيرة غير صحيحة. حاول مرة أخرى بعد بضع دقائق.", "error")
                return render_template("login.html"), 429
            row = db().execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
            if row and row["active"] and check_password_hash(row["password_hash"], password):
                with login_lock:
                    login_fails.pop(rl_key, None)
                session.clear()
                session["user_id"] = row["id"]
                session["csrf_token"] = secrets.token_urlsafe(32)
                session.permanent = True
                conn = db()
                conn.execute("UPDATE users SET last_login = ? WHERE id = ?", (D.now_str(), row["id"]))
                conn.commit()
                D.log_audit(conn, row, "login", "auth", row["id"], "دخول باسم مستخدم وكلمة مرور",
                            None, client_ip or None)
                flash(f"مرحباً {row['full_name']}", "success")
                nxt = request.args.get("next") or ""
                if nxt.startswith("/") and not nxt.startswith("//"):
                    return redirect(nxt)
                return redirect(url_for("dashboard"))
            with login_lock:
                recent = [t for t in login_fails.get(rl_key, []) if now_ts - t < LOGIN_WINDOW]
                recent.append(now_ts)
                login_fails[rl_key] = recent[-LOGIN_MAX_FAILS * 2:]
            # Never store the attempted username in the audit trail (usernames are hidden).
            D.log_audit(db(), None, "login_failed", "auth", None,
                        "محاولة دخول فاشلة باسم مستخدم وكلمة مرور", None, client_ip or None)
            flash("اسم المستخدم أو كلمة المرور غير صحيحة.", "error")
        return render_template("login.html")

    @app.route("/logout")
    def logout():
        if g.user:
            D.log_audit(db(), g.user, "logout", "auth", g.user["id"], "تسجيل خروج",
                        None, (request.remote_addr or "").strip() or None)
        session.clear()
        flash("تم تسجيل الخروج.", "info")
        return redirect(url_for("login"))

    # ========================================================================
    # GOOGLE SIGN-IN / SIGN-UP (OAuth 2.0 Authorization Code flow)
    # ========================================================================
    @app.route("/auth/google")
    def google_login():
        if g.user:
            return redirect(url_for("dashboard"))
        conn = db()
        enabled, cid, csec = google_config(conn)
        if not (enabled and cid and csec):
            flash("الدخول بحساب جوجل غير مفعّل حالياً. استخدم اسم المستخدم وكلمة المرور.", "error")
            return redirect(url_for("login"))
        state = secrets.token_urlsafe(24)
        session["google_state"] = state
        nxt = request.args.get("next") or ""
        session["google_next"] = nxt if (nxt.startswith("/") and not nxt.startswith("//")) else ""
        params = {
            "client_id": cid,
            "redirect_uri": url_for("google_callback", _external=True),
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "access_type": "online",
            "prompt": "select_account",
        }
        return redirect(GOOGLE_AUTH_URL + "?" + urlencode(params))

    def _google_unique_username(conn, email):
        base = re.sub(r"[^a-z0-9._-]+", "", email.split("@", 1)[0].lower()) or "user"
        cand = base[:24]
        i = 1
        while conn.execute("SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (cand,)).fetchone():
            i += 1
            cand = f"{base[:24]}{i}"
        return cand

    @app.route("/auth/google/callback")
    def google_callback():
        conn = db()
        client_ip = (request.remote_addr or "").strip() or None
        enabled, cid, csec = google_config(conn)
        saved_state = session.pop("google_state", "") or ""
        nxt = session.pop("google_next", "") or ""
        state = request.args.get("state") or ""
        if not (enabled and cid and csec):
            flash("الدخول بحساب جوجل غير مفعّل حالياً.", "error")
            return redirect(url_for("login"))
        if (not saved_state or not state or not state.isascii()
                or not hmac.compare_digest(str(state), str(saved_state))):
            flash("انتهت صلاحية محاولة الدخول بجوجل. أعد المحاولة من صفحة الدخول.", "error")
            return redirect(url_for("login"))
        if request.args.get("error"):
            flash("تم إلغاء الدخول بحساب جوجل.", "info")
            return redirect(url_for("login"))
        code = request.args.get("code") or ""
        if not code:
            flash("لم يصل رمز التحقق من جوجل. أعد المحاولة.", "error")
            return redirect(url_for("login"))
        try:
            token_resp = requests.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": cid,
                    "client_secret": csec,
                    "redirect_uri": url_for("google_callback", _external=True),
                    "grant_type": "authorization_code",
                },
                timeout=20,
            )
            token_data = token_resp.json() if token_resp.content else {}
            id_token = token_data.get("id_token") or ""
            if token_resp.status_code != 200 or not id_token:
                raise ValueError(f"token exchange failed: {token_resp.status_code}")
            info_resp = requests.get(GOOGLE_TOKENINFO_URL, params={"id_token": id_token}, timeout=20)
            info = info_resp.json() if info_resp.content else {}
            if info_resp.status_code != 200:
                raise ValueError(f"tokeninfo failed: {info_resp.status_code}")
        except (requests.RequestException, ValueError) as exc:
            print("[TRS] Google sign-in error:", exc, flush=True)
            flash("تعذر التحقق من حساب جوجل حالياً. حاول مرة أخرى بعد قليل.", "error")
            return redirect(url_for("login"))
        if info.get("aud") != cid or info.get("iss") not in GOOGLE_ISSUERS:
            flash("رد غير صالح من جوجل. أعد المحاولة.", "error")
            return redirect(url_for("login"))
        if str(info.get("email_verified", "")).lower() not in ("true", "1"):
            flash("بريد حساب جوجل غير موثّق، لذلك لا يمكن استخدامه للدخول.", "error")
            return redirect(url_for("login"))
        email = D.normalize_email(info.get("email"))
        sub = (info.get("sub") or "").strip()
        if not email or not sub:
            flash("لم نتمكن من قراءة البريد الإلكتروني من حساب جوجل.", "error")
            return redirect(url_for("login"))
        domains = [
            d.strip().lower().lstrip("@")
            for d in (D.get_setting(conn, "google_allowed_domains", "") or "").split(",")
            if d.strip()
        ]
        if not domains:
            domains = ["gmail.com"]
        if "*" not in domains and email.rsplit("@", 1)[-1] not in domains:
            flash("هذا البريد الإلكتروني غير مسموح له بالتسجيل في الموقع. تواصل مع مدير النظام.", "error")
            return redirect(url_for("login"))
        user = D.get_user_by_google_sub(conn, sub)
        created = False
        if user is None:
            by_email = D.get_user_by_email(conn, email)
            if by_email is not None:
                if by_email["google_sub"] and by_email["google_sub"] != sub:
                    flash("هذا البريد مرتبط بحساب جوجل آخر. تواصل مع مدير النظام.", "error")
                    return redirect(url_for("login"))
                conn.execute(
                    "UPDATE users SET google_sub = ?, email = ? WHERE id = ?",
                    (sub, email, by_email["id"]),
                )
                conn.commit()
                user = D.get_user_by_id(conn, by_email["id"])
                D.log_audit(
                    conn, user, "link", "user", user["id"],
                    f"ربط حساب {email} بحساب Google",
                    {"provider": "google", "email": email}, client_ip,
                )
            else:
                full_name = clean_text(info.get("name")) or clean_text(info.get("given_name")) or email.split("@", 1)[0]
                username = _google_unique_username(conn, email)
                try:
                    cur = conn.execute(
                        "INSERT INTO users(username, password_hash, full_name, role, yard_id, email, google_sub, "
                        "link_code, active, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (
                            username, generate_password_hash(secrets.token_urlsafe(32)), full_name,
                            "yard_manager", None, email, sub, D.new_link_code(), 1, D.now_str(),
                        ),
                    )
                    conn.commit()
                except sqlite3.IntegrityError:
                    conn.rollback()
                    user = D.get_user_by_google_sub(conn, sub) or D.get_user_by_email(conn, email)
                    if user is None:
                        flash("تعذر إنشاء الحساب حالياً. حاول مرة أخرى.", "error")
                        return redirect(url_for("login"))
                else:
                    user = D.get_user_by_id(conn, cur.lastrowid)
                    created = True
        if not user["active"]:
            flash("حسابك موقوف حالياً. تواصل مع مدير النظام.", "error")
            return redirect(url_for("login"))
        session.clear()
        session["user_id"] = user["id"]
        session["csrf_token"] = secrets.token_urlsafe(32)
        session.permanent = True
        conn.execute("UPDATE users SET last_login = ? WHERE id = ?", (D.now_str(), user["id"]))
        conn.commit()
        if created:
            D.log_audit(
                conn, user, "create", "user", user["id"],
                f"تسجيل حساب جديد بحساب جوجل: {email}",
                {"provider": "google", "email": email, "role": user["role"]}, client_ip,
            )
        D.log_audit(
            conn, user, "login", "auth", user["id"],
            "تسجيل حساب جديد بحساب جوجل" if created else "دخول بحساب جوجل",
            {"provider": "google", "email": email, "new_user": created}, client_ip,
        )
        flash(f"مرحباً {user['full_name']}", "success")
        if created:
            flash(
                "تم إنشاء حسابك تلقائياً. سجّل الدخول الآن، وسيقوم مدير النظام بتعيين اليارد الخاص بك لعرض وتعديل البيانات.",
                "info",
            )
        if nxt.startswith("/") and not nxt.startswith("//"):
            return redirect(nxt)
        return redirect(url_for("dashboard"))

    # ========================================================================
    # DASHBOARD
    # ========================================================================
    @app.route("/")
    @login_required
    def dashboard():
        conn = db()
        user = g.user
        yscope = effective_yard(user)
        scope_sql = " AND s.yard_id = ?" if yscope is not None else ""
        scope_params = [yscope] if yscope is not None else []
        eqs = conn.execute(
            EQ_SELECT + " WHERE e.active = 1" + scope_sql + " ORDER BY e.serial_no",
            scope_params,
        ).fetchall()

        total = len(eqs)
        located = sum(1 for e in eqs if e["current_site_id"])
        unassigned = total - located
        status_counts = {}
        for e in eqs:
            status_counts[e["status"]] = status_counts.get(e["status"], 0) + 1
        review_count = sum(1 for e in eqs if e["needs_review"])
        limit_due = (date.today() + timedelta(days=30)).isoformat()
        due_count = sum(1 for e in eqs if e["due_date"] and e["due_date"] <= limit_due)
        cat_counts = {}
        for e in eqs:
            k = e["category_ar"] or e["category_name"] or "غير مصنف"
            cat_counts[k] = cat_counts.get(k, 0) + 1
        top_cats = sorted(cat_counts.items(), key=lambda x: -x[1])

        yard_scope_sql = " WHERE y.id = ?" if yscope is not None else ""
        yards = conn.execute(
            "SELECT y.*, o.name AS owner_name FROM yards y LEFT JOIN owners o ON o.id = y.owner_id"
            + yard_scope_sql + " ORDER BY y.id",
            ([yscope] if yscope is not None else []),
        ).fetchall()
        yard_cards = []
        for y in yards:
            yeqs = [e for e in eqs if e["yard_id"] == y["id"]]
            sites_count = conn.execute("SELECT COUNT(*) AS c FROM sites WHERE yard_id = ?", (y["id"],)).fetchone()["c"]
            yard_cards.append({
                "yard": y, "sites": sites_count, "count": len(yeqs),
                "review": sum(1 for e in yeqs if e["needs_review"]),
                "maint": sum(1 for e in yeqs if e["status"] == "under_maintenance"),
            })

        sites = conn.execute(
            f"""SELECT s.id, s.code, s.name, s.site_type, s.active, y.name AS yard_name, y.id AS yard_id,
                       COALESCE(so.name, o.name) AS owner_name,
                       (SELECT COUNT(*) FROM equipment e WHERE e.current_site_id = s.id AND e.active = 1) AS eq_count,
                       (SELECT COUNT(*) FROM equipment e WHERE e.current_site_id = s.id AND e.active = 1 AND e.needs_review = 1) AS review_count
                FROM sites s JOIN yards y ON y.id = s.yard_id
                LEFT JOIN owners o ON o.id = y.owner_id
                LEFT JOIN owners so ON so.id = s.owner_id
                {"WHERE y.id = ?" if yscope is not None else ""}
                ORDER BY eq_count DESC, y.id, s.code LIMIT 12""",
            ([yscope] if yscope is not None else []),
        ).fetchall()

        maint_scope = " AND cur.yard_id = ?" if yscope is not None else ""
        maint_params = [yscope] if yscope is not None else []
        open_maint = conn.execute(
            f"""SELECT m.*, e.serial_no, c.name AS category_name, y.name AS yard_name, s.code AS site_code
                FROM maintenance m JOIN equipment e ON e.id = m.equipment_id
                LEFT JOIN categories c ON c.id = e.category_id
                LEFT JOIN sites cur ON cur.id = e.current_site_id
                LEFT JOIN yards y ON y.id = cur.yard_id
                LEFT JOIN sites s ON s.id = m.site_id
                WHERE m.status IN ('open', 'in_progress') {maint_scope}
                ORDER BY CASE m.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END, m.id DESC
                LIMIT 8""",
            maint_params,
        ).fetchall()
        open_maint_count = conn.execute(
            f"""SELECT COUNT(*) AS c FROM maintenance m JOIN equipment e ON e.id = m.equipment_id
                LEFT JOIN sites cur ON cur.id = e.current_site_id
                WHERE m.status IN ('open', 'in_progress') {maint_scope}""",
            maint_params,
        ).fetchone()["c"]

        recent_moves = conn.execute(
            f"""SELECT mv.*, e.serial_no, u.full_name AS user_name,
                       fs.code AS from_code, fy.name AS from_yard, ts.code AS to_code, ty.name AS to_yard
                FROM movements mv JOIN equipment e ON e.id = mv.equipment_id
                LEFT JOIN users u ON u.id = mv.created_by
                LEFT JOIN sites fs ON fs.id = mv.from_site_id LEFT JOIN yards fy ON fy.id = fs.yard_id
                LEFT JOIN sites ts ON ts.id = mv.to_site_id LEFT JOIN yards ty ON ty.id = ts.yard_id
                {"WHERE fy.id = ? OR ty.id = ?" if yscope is not None else ""}
                ORDER BY mv.id DESC LIMIT 6""",
            ([yscope, yscope] if yscope is not None else []),
        ).fetchall()

        last_batch = conn.execute("SELECT * FROM import_batches ORDER BY id DESC LIMIT 1").fetchone()
        return render_template(
            "dashboard.html",
            total=total, located=located, unassigned=unassigned, status_counts=status_counts,
            review_count=review_count, due_count=due_count, open_maint_count=open_maint_count,
            top_cats=top_cats, yard_cards=yard_cards, sites=sites, open_maint=open_maint,
            recent_moves=recent_moves, last_batch=last_batch, yscope=yscope,
        )

    # ========================================================================
    # EQUIPMENT
    # ========================================================================
    def equipment_where(user, args):
        where = ["e.active = 1"]
        params = []
        if user["role"] != "admin":
            where.append("s.yard_id = ?")
            params.append(user["yard_id"] if user["yard_id"] is not None else -1)
            if args.get("unassigned") == "1":
                where.append("1 = 0")
        else:
            yid = to_int(args.get("yard_id"))
            if yid:
                where.append("s.yard_id = ?")
                params.append(yid)
        site_filter = args.get("site_id")
        if args.get("unassigned") == "1" or site_filter == "none":
            where.append("e.current_site_id IS NULL")
        elif to_int(site_filter):
            where.append("e.current_site_id = ?")
            params.append(to_int(site_filter))
        cid = to_int(args.get("category_id"))
        if cid:
            where.append("e.category_id = ?")
            params.append(cid)
        st = args.get("status")
        if st in D.STATUS_LABELS:
            where.append("e.status = ?")
            params.append(st)
        if args.get("review") == "1":
            where.append("e.needs_review = 1")
        q = (args.get("q") or "").strip()
        if q:
            norm = D.normalize_serial(q)
            where.append(
                "(e.serial_key LIKE ? OR e.serial_no LIKE ? COLLATE NOCASE OR e.description LIKE ? COLLATE NOCASE "
                "OR e.remarks LIKE ? COLLATE NOCASE OR e.brand LIKE ? COLLATE NOCASE)"
            )
            params += [f"%{norm}%", f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%"]
        return " AND ".join(where), params

    @app.route("/equipment")
    @login_required
    def equipment_list():
        conn = db()
        user = g.user
        where, params = equipment_where(user, request.args)
        total = conn.execute(f"SELECT COUNT(*) AS c {BASE_FROM} WHERE {where}", params).fetchone()["c"]
        pg = paginate(total, to_int(request.args.get("page"), 1), PER_PAGE)
        rows = conn.execute(
            EQ_SELECT + f" WHERE {where} ORDER BY COALESCE(c.sort_order, 999), c.name, y.name, s.code, e.serial_no LIMIT ? OFFSET ?",
            params + [PER_PAGE, pg["offset"]],
        ).fetchall()
        yscope = effective_yard(user)
        yards = conn.execute(
            "SELECT * FROM yards" + (" WHERE id = ?" if yscope is not None else "") + " ORDER BY id",
            ([yscope] if yscope is not None else []),
        ).fetchall()
        sites = conn.execute(
            f"""SELECT s.id, s.code, s.name, s.site_type, y.name AS yard_name, y.id AS yard_id
                FROM sites s JOIN yards y ON y.id = s.yard_id
                {"WHERE y.id = ?" if yscope is not None else ""} ORDER BY y.id, s.site_type, s.code""",
            ([yscope] if yscope is not None else []),
        ).fetchall()
        cats = conn.execute("SELECT * FROM categories ORDER BY sort_order, name").fetchall()
        return render_template(
            "equipment_list.html", rows=rows, pg=pg, yards=yards, sites=sites, cats=cats,
            filters=request.args, total=total,
        )

    def get_equipment(eq_id):
        return db().execute(EQ_SELECT + " WHERE e.id = ?", (eq_id,)).fetchone()

    @app.route("/equipment/<int:eq_id>")
    @login_required
    def equipment_detail(eq_id):
        conn = db()
        eq = get_equipment(eq_id)
        if not eq:
            abort(404)
        if not can_access_equipment(g.user, eq):
            abort(403)
        maints = conn.execute(
            """SELECT m.*, u.full_name AS created_by_name, s.code AS site_code, y.name AS yard_name
               FROM maintenance m LEFT JOIN users u ON u.id = m.created_by
               LEFT JOIN sites s ON s.id = m.site_id LEFT JOIN yards y ON y.id = s.yard_id
               WHERE m.equipment_id = ? ORDER BY m.id DESC""",
            (eq_id,),
        ).fetchall()
        moves = conn.execute(
            """SELECT mv.*, u.full_name AS user_name, fs.code AS from_code, fy.name AS from_yard,
                      ts.code AS to_code, ty.name AS to_yard
               FROM movements mv LEFT JOIN users u ON u.id = mv.created_by
               LEFT JOIN sites fs ON fs.id = mv.from_site_id LEFT JOIN yards fy ON fy.id = fs.yard_id
               LEFT JOIN sites ts ON ts.id = mv.to_site_id LEFT JOIN yards ty ON ty.id = ts.yard_id
               WHERE mv.equipment_id = ? ORDER BY mv.id DESC""",
            (eq_id,),
        ).fetchall()
        yscope = effective_yard(g.user)
        sites = conn.execute(
            f"""SELECT s.id, s.code, s.name, s.site_type, s.active, y.name AS yard_name, y.id AS yard_id
                FROM sites s JOIN yards y ON y.id = s.yard_id
                WHERE s.active = 1 {"AND y.id = ?" if yscope is not None else ""}
                ORDER BY y.id, s.site_type, s.code""",
            ([yscope] if yscope is not None else []),
        ).fetchall()
        extra = {}
        if eq["extra_json"]:
            try:
                extra = json.loads(eq["extra_json"])
            except Exception:
                extra = {}
        cats = conn.execute("SELECT * FROM categories ORDER BY sort_order, name").fetchall()
        return render_template(
            "equipment_detail.html", eq=eq, maints=maints, moves=moves, sites=sites,
            extra=extra, is_admin=(g.user["role"] == "admin"), cats=cats,
            last_change=D.last_audit(conn, "equipment", eq_id),
        )

    @app.route("/equipment/<int:eq_id>/location", methods=["POST"])
    @login_required
    def equipment_location(eq_id):
        conn = db()
        user = g.user
        eq = get_equipment(eq_id)
        if not eq:
            abort(404)
        if not can_access_equipment(user, eq):
            abort(403)
        site_raw = request.form.get("site_id") or ""
        new_site = None
        if site_raw and site_raw != "0":
            new_site = conn.execute(
                "SELECT s.*, y.name AS yard_name FROM sites s JOIN yards y ON y.id = s.yard_id WHERE s.id = ?",
                (to_int(site_raw),),
            ).fetchone()
            if not new_site:
                flash("الموقع المختار غير موجود.", "error")
                return redirect(url_for("equipment_detail", eq_id=eq_id))
            if user["role"] != "admin" and new_site["yard_id"] != user["yard_id"]:
                abort(403)
        else:
            if user["role"] != "admin":
                flash("إلغاء التسكين متاح لمدير العمليات والصيانة فقط.", "error")
                return redirect(url_for("equipment_detail", eq_id=eq_id))

        status = request.form.get("status") or ""
        if status not in D.STATUS_LABELS:
            status = eq["status"]
        if new_site is None:
            status = "unassigned"
        elif status == "unassigned":
            status = "located"
        if status == "needs_inspection" and eq["status"] != "needs_inspection" and request.form.get("status") != "needs_inspection":
            status = "located" if new_site else "unassigned"

        old_site_id = eq["current_site_id"]
        new_site_id = new_site["id"] if new_site else None
        now = D.now_str()
        moved = old_site_id != new_site_id
        if moved:
            from_text = D.site_label(conn, old_site_id)
            to_text = f"{new_site['yard_name']} / {new_site['code']}" if new_site else None
            reason = clean_text(request.form.get("reason")) or "تحديث من الموقع"
            conn.execute(
                "INSERT INTO movements(equipment_id, from_site_id, to_site_id, from_text, to_text, moved_at, reason, source, created_by) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (eq_id, old_site_id, new_site_id, from_text, to_text, now, reason, "manual", user["id"]),
            )
        conn.execute(
            "UPDATE equipment SET current_site_id = ?, status = ?, needs_review = 0, review_note = NULL, updated_at = ? WHERE id = ?",
            (new_site_id, status, now, eq_id),
        )
        conn.commit()
        from_text = D.site_label(conn, old_site_id) or "غير مسكّن"
        to_text = f"{new_site['yard_name']} / {new_site['code']}" if new_site else "غير مسكّن"
        audit_note(
            action="move" if moved else "status", entity="equipment", entity_id=eq_id,
            summary=(f"{eq['serial_no']}: {from_text} → {to_text}" if moved
                     else f"{eq['serial_no']}: {D.STATUS_LABELS.get(status, status)}"),
        )
        if moved:
            notify_text(
                f"🚚 <b>نقل معدة</b>\n<code>{esc(eq['serial_no'])}</code>\nمن: {esc(from_text)}\nإلى: {esc(to_text)}\nبواسطة: {esc(user['full_name'])}",
                yard_id=(new_site["yard_id"] if new_site else (eq["yard_id"] if eq["yard_id"] else None)),
                admin_only=(new_site is None and not eq["yard_id"]),
            )
            flash("تم تحديث موقع المعدة وتسجيل الحركة.", "success")
        else:
            flash("تم تحديث حالة المعدة.", "success")
        return redirect(url_for("equipment_detail", eq_id=eq_id))

    @app.route("/equipment/<int:eq_id>/edit", methods=["POST"])
    @login_required
    def equipment_edit(eq_id):
        conn = db()
        eq = get_equipment(eq_id)
        if not eq:
            abort(404)
        if not can_access_equipment(g.user, eq):
            abort(403)
        form = request.form
        insp = valid_date(form.get("inspection_date"))
        due = valid_date(form.get("due_date"))
        if form.get("inspection_date") and not insp:
            flash("تاريخ الفحص غير صحيح — تم تجاهله.", "warning")
        if form.get("due_date") and not due:
            flash("تاريخ الاستحقاق غير صحيح — تم تجاهله.", "warning")
        if insp and due and due < insp:
            flash("تنبيه: تاريخ الاستحقاق أقدم من تاريخ الفحص — راجع التاريخين.", "warning")
        category_id = to_int(form.get("category_id")) or eq["category_id"]
        if category_id and not conn.execute("SELECT 1 FROM categories WHERE id = ?", (category_id,)).fetchone():
            category_id = eq["category_id"]
        conn.execute(
            """UPDATE equipment SET category_id = ?, description = ?, size = ?, model_type = ?, capacity = ?, brand = ?,
                   dimensions = ?, engine_type = ?, starter_type = ?, safety_door = ?, remarks = ?,
                   inspection_date = ?, due_date = ?, inspection_category = ?, notes = ?, updated_at = ?
               WHERE id = ?""",
            (
                category_id,
                clean_text(form.get("description")), clean_text(form.get("size")), clean_text(form.get("model_type")),
                clean_text(form.get("capacity")), clean_text(form.get("brand")), clean_text(form.get("dimensions")),
                clean_text(form.get("engine_type")), clean_text(form.get("starter_type")),
                clean_text(form.get("safety_door")), clean_text(form.get("remarks")),
                insp, due, clean_text(form.get("inspection_category")), clean_multiline(form.get("notes")),
                D.now_str(), eq_id,
            ),
        )
        conn.commit()
        audit_note(action="update", entity="equipment", entity_id=eq_id,
                   summary=f"{eq['serial_no']} — تعديل بيانات المعدة")
        flash("تم حفظ تعديلات المعدة.", "success")
        return redirect(url_for("equipment_detail", eq_id=eq_id))

    @app.route("/equipment/<int:eq_id>/review", methods=["POST"])
    @login_required
    def equipment_review(eq_id):
        conn = db()
        eq = get_equipment(eq_id)
        if not eq:
            abort(404)
        if not can_access_equipment(g.user, eq):
            abort(403)
        conn.execute("UPDATE equipment SET needs_review = 0, review_note = NULL, updated_at = ? WHERE id = ?", (D.now_str(), eq_id))
        conn.commit()
        audit_note(action="update", entity="equipment", entity_id=eq_id,
                   summary=f"{eq['serial_no']} — تعليم المعدة كمراجَعة")
        flash("تم تعليم المعدة كمراجَعة.", "success")
        return redirect(url_for("equipment_detail", eq_id=eq_id))

    @app.route("/equipment/<int:eq_id>/toggle", methods=["POST"])
    @admin_required
    def equipment_toggle(eq_id):
        conn = db()
        eq = get_equipment(eq_id)
        if not eq:
            abort(404)
        new_active = 0 if eq["active"] else 1
        conn.execute("UPDATE equipment SET active = ?, updated_at = ? WHERE id = ?", (new_active, D.now_str(), eq_id))
        conn.commit()
        audit_note(action="status", entity="equipment", entity_id=eq_id,
                   summary=f"{eq['serial_no']} — {'تفعيل' if new_active else 'تعطيل'} المعدة")
        flash("تم تفعيل المعدة." if new_active else "تم تعطيل المعدة.", "success")
        return redirect(url_for("equipment_detail", eq_id=eq_id))

    # ========================================================================
    # MAINTENANCE
    # ========================================================================
    def sync_equipment_status(conn, eq_id):
        eq = conn.execute("SELECT id, status, current_site_id FROM equipment WHERE id = ?", (eq_id,)).fetchone()
        if not eq:
            return
        open_count = conn.execute(
            "SELECT COUNT(*) AS c FROM maintenance WHERE equipment_id = ? AND status IN ('open', 'in_progress')", (eq_id,)
        ).fetchone()["c"]
        new_status = eq["status"]
        if open_count > 0 and eq["current_site_id"]:
            new_status = "under_maintenance"
        elif eq["status"] == "under_maintenance" and open_count == 0:
            new_status = "located" if eq["current_site_id"] else "unassigned"
        if new_status != eq["status"]:
            conn.execute("UPDATE equipment SET status = ?, updated_at = ? WHERE id = ?", (new_status, D.now_str(), eq_id))

    @app.route("/maintenance")
    @login_required
    def maintenance_list():
        conn = db()
        user = g.user
        yscope = effective_yard(user)
        where = ["1 = 1"]
        params = []
        if yscope is not None:
            where.append("cur.yard_id = ?")
            params.append(yscope)
        st = request.args.get("status")
        if st in D.MSTATUS_LABELS:
            where.append("m.status = ?")
            params.append(st)
        mt = request.args.get("mtype")
        if mt in D.MTYPE_LABELS:
            where.append("m.mtype = ?")
            params.append(mt)
        q = (request.args.get("q") or "").strip()
        if q:
            norm = D.normalize_serial(q)
            where.append("(e.serial_key LIKE ? OR m.title LIKE ? COLLATE NOCASE OR m.description LIKE ? COLLATE NOCASE)")
            params += [f"%{norm}%", f"%{q}%", f"%{q}%"]
        wsql = " AND ".join(where)
        base = """
            FROM maintenance m JOIN equipment e ON e.id = m.equipment_id
            LEFT JOIN categories c ON c.id = e.category_id
            LEFT JOIN sites cur ON cur.id = e.current_site_id
            LEFT JOIN yards y ON y.id = cur.yard_id
            LEFT JOIN sites s ON s.id = m.site_id
            LEFT JOIN users u ON u.id = m.created_by
        """
        total = conn.execute(f"SELECT COUNT(*) AS c {base} WHERE {wsql}", params).fetchone()["c"]
        pg = paginate(total, to_int(request.args.get("page"), 1), PER_PAGE)
        rows = conn.execute(
            f"""SELECT m.*, e.serial_no, c.name AS category_name, y.name AS yard_name, s.code AS site_code,
                       cur.yard_id AS yard_id, u.full_name AS created_by_name, u.telegram_chat_id AS dummy
                {base} WHERE {wsql} ORDER BY m.id DESC LIMIT ? OFFSET ?""",
            params + [PER_PAGE, pg["offset"]],
        ).fetchall()
        scope_sql = " AND cur.yard_id = ?" if yscope is not None else ""
        scope_params = [yscope] if yscope is not None else []
        summary = {}
        for r in conn.execute(
            f"SELECT m.status, COUNT(*) AS c FROM maintenance m JOIN equipment e ON e.id = m.equipment_id LEFT JOIN sites cur ON cur.id = e.current_site_id WHERE 1=1 {scope_sql} GROUP BY m.status",
            scope_params,
        ).fetchall():
            summary[r["status"]] = r["c"]
        return render_template("maintenance_list.html", rows=rows, pg=pg, filters=request.args, summary=summary, total=total)

    def scoped_equipment_options(conn, user):
        yscope = effective_yard(user)
        sql = """
            SELECT e.id, e.serial_no, c.name AS category_name, e.status,
                   s.code AS site_code, y.name AS yard_name
            FROM equipment e LEFT JOIN categories c ON c.id = e.category_id
            LEFT JOIN sites s ON s.id = e.current_site_id LEFT JOIN yards y ON y.id = s.yard_id
            WHERE e.active = 1
        """
        params = []
        if yscope is not None:
            sql += " AND s.yard_id = ?"
            params.append(yscope)
        sql += " ORDER BY COALESCE(c.sort_order, 999), e.serial_no"
        return conn.execute(sql, params).fetchall()

    # Fields of the QHSEF 074 Maintenance Request / Report form (plus the
    # internal tracking fields that existed before it).
    MAINT_FORM_FIELDS = (
        "mtype", "title", "description", "status", "priority", "reported_at", "started_at", "completed_at",
        "cost", "parts", "vendor", "notes",
        "charge_to", "unit_name", "unit_no", "hours_km", "location_text", "ordered_by", "approved_by",
        "inspection_result", "work_done", "material_req", "work_completed_by", "acceptance", "ncr_no",
        "checked_by", "check_date",
    )
    SHEET_KEYS = (
        "charge_to", "date", "unit_name", "unit_no", "hours_km", "locations", "mtype", "defect",
        "ordered_by", "approved_by", "inspection_result", "work_done", "parts", "material_req",
        "work_completed_by", "work_completed_date", "acceptance", "comments", "ncr_no",
        "checked_by", "check_date",
    )
    MAINT_SELECT = """
        SELECT m.*, e.serial_no, e.description AS eq_description, e.size AS eq_size,
               c.name AS category_name, cs.code AS cur_site_code, cs.name AS cur_site_name,
               cy.id AS cur_yard_id, cy.name AS cur_yard_name,
               s.code AS site_code, s.name AS site_name, y.name AS yard_name,
               u.full_name AS created_by_name
        FROM maintenance m JOIN equipment e ON e.id = m.equipment_id
        LEFT JOIN categories c ON c.id = e.category_id
        LEFT JOIN sites cs ON cs.id = e.current_site_id
        LEFT JOIN yards cy ON cy.id = cs.yard_id
        LEFT JOIN sites s ON s.id = m.site_id
        LEFT JOIN yards y ON y.id = s.yard_id
        LEFT JOIN users u ON u.id = m.created_by
    """

    def maintenance_form_data(form):
        description = clean_multiline(form.get("description"))
        title = clean_text(form.get("title"))
        if not title:
            # Internal short title is optional now: derive it from the defect description.
            first = next((ln.strip() for ln in (description or "").splitlines() if ln.strip()), "")
            title = first[:120] if first else "صيانة"
        acceptance = form.get("acceptance") if form.get("acceptance") in D.ACCEPTANCE_LABELS else None
        # The official sheet only has Preventive / Corrective. Legacy types
        # (major / inspection, e.g. created by the Telegram bot) are kept unless
        # the user explicitly picks one of the two form options.
        posted_mtype = form.get("mtype")
        legacy_mtype = form.get("mtype_legacy")
        if posted_mtype in ("preventive", "corrective"):
            mtype = posted_mtype
        elif legacy_mtype in D.MTYPE_LABELS and legacy_mtype not in ("preventive", "corrective"):
            mtype = legacy_mtype
        else:
            mtype = "corrective"
        return {
            "mtype": mtype,
            "title": title,
            "description": description,
            "status": form.get("status") if form.get("status") in D.MSTATUS_LABELS else "open",
            "priority": form.get("priority") if form.get("priority") in D.PRIORITY_LABELS else "normal",
            "reported_at": valid_date(form.get("reported_at")) or date.today().isoformat(),
            "started_at": valid_date(form.get("started_at")),
            "completed_at": valid_date(form.get("completed_at")),
            "cost": to_float(form.get("cost"), 0.0),
            "parts": clean_multiline(form.get("parts")),
            "vendor": clean_text(form.get("vendor")),
            "notes": clean_multiline(form.get("notes")),
            "charge_to": clean_text(form.get("charge_to")),
            "unit_name": clean_text(form.get("unit_name")),
            "unit_no": clean_text(form.get("unit_no")),
            "hours_km": clean_text(form.get("hours_km")),
            "location_text": clean_text(form.get("location_text")),
            "ordered_by": clean_text(form.get("ordered_by")),
            "approved_by": clean_text(form.get("approved_by")),
            "inspection_result": clean_multiline(form.get("inspection_result")),
            "work_done": clean_multiline(form.get("work_done")),
            "material_req": clean_text(form.get("material_req")),
            "work_completed_by": clean_text(form.get("work_completed_by")),
            "acceptance": acceptance,
            "ncr_no": clean_text(form.get("ncr_no")),
            "checked_by": clean_text(form.get("checked_by")),
            "check_date": valid_date(form.get("check_date")),
        }

    def maintenance_sheet(m):
        """Normalised values of one record for the QHSEF 074 sheet (old records get sensible fallbacks)."""
        empty = {k: "" for k in SHEET_KEYS}
        empty.update({"id": "", "title": "", "description": "", "accepted": False, "not_accepted": False,
                      "preventive": False, "corrective": True, "form_preventive": False,
                      "form_corrective": True, "mtype_legacy": "", "mtype": "corrective"})
        if m is None:
            return empty

        def g(k):
            try:
                v = m[k]
            except (KeyError, IndexError, TypeError):
                v = None
            return "" if v is None else str(v)

        loc = g("location_text")
        if not loc:
            site = g("site_code") or g("cur_site_code")
            yard = g("yard_name") or g("cur_yard_name")
            loc = " / ".join(x for x in (yard, site) if x)
        title = g("title")
        defect = g("description") or ("" if title in ("", "صيانة") else title)
        mtype = g("mtype") or "corrective"
        acceptance = g("acceptance")
        sheet = {
            "id": g("id"),
            "title": title,
            "description": g("description"),
            "charge_to": g("charge_to"),
            "date": g("reported_at"),
            "unit_name": g("unit_name") or g("category_name"),
            "unit_no": g("unit_no") or g("serial_no"),
            "hours_km": g("hours_km"),
            "locations": loc,
            "mtype": mtype,
            # Printed ticks: map legacy types onto the two official options
            # (major → corrective, inspection → preventive).
            "preventive": mtype in ("preventive", "inspection"),
            "corrective": mtype in ("corrective", "major"),
            # Entry form radios only tick exact values so legacy types are not converted silently.
            "form_preventive": mtype == "preventive",
            "form_corrective": mtype == "corrective",
            "mtype_legacy": mtype if mtype not in ("preventive", "corrective") else "",
            "defect": defect,
            "ordered_by": g("ordered_by"),
            "approved_by": g("approved_by"),
            "inspection_result": g("inspection_result"),
            "work_done": g("work_done"),
            "parts": g("parts"),
            "material_req": g("material_req"),
            "work_completed_by": g("work_completed_by"),
            "work_completed_date": g("completed_at"),
            "acceptance": acceptance,
            "accepted": acceptance == "accepted",
            "not_accepted": acceptance == "not_accepted",
            "comments": g("notes"),
            "ncr_no": g("ncr_no"),
            "checked_by": g("checked_by"),
            "check_date": g("check_date"),
        }
        return sheet

    def blank_form_values(eq):
        """QHSEF 074 values for a new record, prefilled from the selected equipment."""
        sheet = maintenance_sheet(None)
        sheet["date"] = date.today().isoformat()
        if eq is not None:
            try:
                keys = eq.keys()
            except AttributeError:
                keys = ()

            def g(k):
                return (eq[k] if k in keys and eq[k] else "")

            sheet["unit_name"] = g("category_name")
            sheet["unit_no"] = g("serial_no")
            sheet["locations"] = " / ".join(x for x in (g("yard_name"), g("site_code")) if x) or g("site_name")
        return sheet

    @app.route("/maintenance/new", methods=["GET", "POST"])
    @login_required
    def maintenance_new():
        conn = db()
        user = g.user
        if request.method == "POST":
            eq_id = to_int(request.form.get("equipment_id"))
            eq = get_equipment(eq_id) if eq_id else None
            if not eq:
                flash("اختر معدة صحيحة.", "error")
                return redirect(url_for("maintenance_new"))
            if not can_access_equipment(user, eq):
                abort(403)
            data = maintenance_form_data(request.form)
            if data["status"] == "done" and not data["completed_at"]:
                data["completed_at"] = date.today().isoformat()
            now = D.now_str()
            cols = ["equipment_id", "site_id", "created_by", "created_at", "updated_at"] + list(MAINT_FORM_FIELDS)
            vals = [eq_id, eq["current_site_id"], user["id"], now, now] + [data[k] for k in MAINT_FORM_FIELDS]
            cur = conn.execute(
                f"INSERT INTO maintenance({', '.join(cols)}) VALUES({', '.join('?' for _ in cols)})",
                vals,
            )
            new_id = cur.lastrowid
            sync_equipment_status(conn, eq_id)
            conn.commit()
            audit_note(action="create", entity="maintenance", entity_id=new_id,
                       summary=f"{eq['serial_no']} — {data['title']}")
            notify_text(
                f"🛠️ <b>صيانة جديدة #{new_id}</b>\n<code>{esc(eq['serial_no'])}</code> — {esc(eq['category_name'] or '')}\n"
                f"{esc(D.MTYPE_LABELS.get(data['mtype'], data['mtype']))} — {esc(data['title'])}\nبواسطة: {esc(user['full_name'])}",
                yard_id=eq["yard_id"],
            )
            flash("تم تسجيل أمر الصيانة.", "success")
            if request.form.get("after_save") == "print":
                return redirect(url_for("maintenance_print", mid=new_id, auto=1))
            return redirect(url_for("equipment_detail", eq_id=eq_id))
        eq_options = scoped_equipment_options(conn, user)
        preset = None
        preset_id = to_int(request.args.get("equipment_id"))
        if preset_id:
            cand = get_equipment(preset_id)
            if cand and can_access_equipment(user, cand):
                preset = cand
        return render_template(
            "maintenance_form.html", mode="new", eq_options=eq_options, preset=preset, record=None,
            eq=preset, sheet=blank_form_values(preset),
        )

    @app.route("/maintenance/<int:mid>/edit", methods=["GET", "POST"])
    @login_required
    def maintenance_edit(mid):
        conn = db()
        user = g.user
        m = conn.execute(MAINT_SELECT + " WHERE m.id = ?", (mid,)).fetchone()
        if not m:
            abort(404)
        if user["role"] != "admin" and (m["cur_yard_id"] != user["yard_id"]):
            abort(403)
        if request.method == "POST":
            data = maintenance_form_data(request.form)
            if data["status"] == "done" and not data["completed_at"]:
                data["completed_at"] = date.today().isoformat()
            old_status = m["status"]
            sets = ", ".join(f"{k} = ?" for k in MAINT_FORM_FIELDS)
            conn.execute(
                f"UPDATE maintenance SET {sets}, updated_at = ? WHERE id = ?",
                [data[k] for k in MAINT_FORM_FIELDS] + [D.now_str(), mid],
            )
            sync_equipment_status(conn, m["equipment_id"])
            conn.commit()
            audit_note(action="update", entity="maintenance", entity_id=mid,
                       summary=f"{m['serial_no']} — {data['title']}")
            if old_status != data["status"]:
                notify_text(
                    f"🔄 <b>تحديث صيانة #{mid}</b>\n<code>{esc(m['serial_no'])}</code>: "
                    f"{esc(D.MSTATUS_LABELS.get(old_status, old_status))} → {esc(D.MSTATUS_LABELS.get(data['status'], data['status']))}\n"
                    f"{esc(data['title'])}\nبواسطة: {esc(user['full_name'])}",
                    yard_id=m["cur_yard_id"],
                )
            flash("تم تحديث أمر الصيانة.", "success")
            if request.form.get("after_save") == "print":
                return redirect(url_for("maintenance_print", mid=mid, auto=1))
            return redirect(url_for("equipment_detail", eq_id=m["equipment_id"]))
        eq = get_equipment(m["equipment_id"])
        sheet = maintenance_sheet(m)
        # Older records have no form fields stored yet: show the equipment defaults so they can be completed.
        base = blank_form_values(eq)
        for k in ("unit_name", "unit_no", "locations"):
            if not sheet.get(k):
                sheet[k] = base[k]
        return render_template(
            "maintenance_form.html", mode="edit", record=m, eq=eq, eq_options=None, preset=None,
            sheet=sheet, last_change=D.last_audit(conn, "maintenance", mid),
        )

    @app.route("/maintenance/print-blank")
    @login_required
    def maintenance_print_blank():
        return render_template(
            "maintenance_print.html", record=None, sheet=maintenance_sheet(None), auto_print=False,
        )

    @app.route("/maintenance/<int:mid>/print")
    @login_required
    def maintenance_print(mid):
        conn = db()
        m = conn.execute(MAINT_SELECT + " WHERE m.id = ?", (mid,)).fetchone()
        if not m:
            abort(404)
        if g.user["role"] != "admin" and m["cur_yard_id"] != g.user["yard_id"]:
            abort(403)
        return render_template(
            "maintenance_print.html", record=m, sheet=maintenance_sheet(m),
            auto_print=request.args.get("auto") == "1",
        )

    @app.route("/maintenance/<int:mid>/status", methods=["POST"])
    @login_required
    def maintenance_status(mid):
        conn = db()
        user = g.user
        m = conn.execute(
            """SELECT m.*, e.serial_no, s.yard_id AS yard_id FROM maintenance m
               JOIN equipment e ON e.id = m.equipment_id
               LEFT JOIN sites s ON s.id = e.current_site_id WHERE m.id = ?""",
            (mid,),
        ).fetchone()
        if not m:
            abort(404)
        if user["role"] != "admin" and m["yard_id"] != user["yard_id"]:
            abort(403)
        new_status = request.form.get("status")
        if new_status not in D.MSTATUS_LABELS:
            flash("حالة غير صحيحة.", "error")
            return redirect(request.referrer or url_for("maintenance_list"))
        completed = m["completed_at"]
        if new_status == "done" and not completed:
            completed = date.today().isoformat()
        conn.execute(
            "UPDATE maintenance SET status = ?, completed_at = ?, updated_at = ? WHERE id = ?",
            (new_status, completed, D.now_str(), mid),
        )
        sync_equipment_status(conn, m["equipment_id"])
        conn.commit()
        audit_note(action="status", entity="maintenance", entity_id=mid,
                   summary=f"{m['serial_no']} — {D.MSTATUS_LABELS.get(m['status'], m['status'])} → {D.MSTATUS_LABELS.get(new_status, new_status)}")
        notify_text(
            f"🔄 <b>تحديث صيانة #{mid}</b>\n<code>{esc(m['serial_no'])}</code>: "
            f"{esc(D.MSTATUS_LABELS.get(m['status'], m['status']))} → {esc(D.MSTATUS_LABELS.get(new_status, new_status))}\n"
            f"{esc(m['title'])} — بواسطة {esc(user['full_name'])}",
            yard_id=m["yard_id"],
        )
        flash("تم تحديث حالة الصيانة.", "success")
        return redirect(request.referrer or url_for("maintenance_list"))

    # ========================================================================
    # MOVEMENTS
    # ========================================================================
    @app.route("/movements")
    @login_required
    def movements_list():
        conn = db()
        user = g.user
        yscope = effective_yard(user)
        where = ["1 = 1"]
        params = []
        if yscope is not None:
            where.append("(fy.id = ? OR ty.id = ? OR cur.yard_id = ?)")
            params += [yscope, yscope, yscope]
        src = request.args.get("source")
        if src in D.SOURCE_LABELS:
            where.append("mv.source = ?")
            params.append(src)
        q = (request.args.get("q") or "").strip()
        if q:
            norm = D.normalize_serial(q)
            where.append("(e.serial_key LIKE ? OR mv.reason LIKE ? COLLATE NOCASE)")
            params += [f"%{norm}%", f"%{q}%"]
        wsql = " AND ".join(where)
        base = """
            FROM movements mv JOIN equipment e ON e.id = mv.equipment_id
            LEFT JOIN users u ON u.id = mv.created_by
            LEFT JOIN sites fs ON fs.id = mv.from_site_id LEFT JOIN yards fy ON fy.id = fs.yard_id
            LEFT JOIN sites ts ON ts.id = mv.to_site_id LEFT JOIN yards ty ON ty.id = ts.yard_id
            LEFT JOIN sites cur ON cur.id = e.current_site_id
        """
        total = conn.execute(f"SELECT COUNT(*) AS c {base} WHERE {wsql}", params).fetchone()["c"]
        pg = paginate(total, to_int(request.args.get("page"), 1), 30)
        rows = conn.execute(
            f"""SELECT mv.*, e.serial_no, u.full_name AS user_name,
                       fs.code AS from_code, fy.name AS from_yard, ts.code AS to_code, ty.name AS to_yard
                {base} WHERE {wsql} ORDER BY mv.id DESC LIMIT 30 OFFSET ?""",
            params + [pg["offset"]],
        ).fetchall()
        return render_template("movements.html", rows=rows, pg=pg, filters=request.args, total=total)

    # ========================================================================
    # SITES & RIGS
    # ========================================================================
    @app.route("/sites")
    @login_required
    def sites_list():
        conn = db()
        yscope = effective_yard(g.user)
        yards = conn.execute(
            "SELECT y.*, o.name AS owner_name FROM yards y LEFT JOIN owners o ON o.id = y.owner_id"
            + (" WHERE y.id = ?" if yscope is not None else "") + " ORDER BY y.id",
            ([yscope] if yscope is not None else []),
        ).fetchall()
        sites = conn.execute(
            f"""SELECT s.*, y.name AS yard_name, y.code AS yard_code,
                       COALESCE(so.name, o.name) AS owner_name, so.id AS own_owner_id,
                       (SELECT COUNT(*) FROM equipment e WHERE e.current_site_id = s.id AND e.active = 1) AS eq_count,
                       (SELECT COUNT(*) FROM equipment e WHERE e.current_site_id = s.id AND e.active = 1 AND e.needs_review = 1) AS review_count,
                       (SELECT COUNT(*) FROM equipment e WHERE e.current_site_id = s.id AND e.active = 1 AND e.status = 'under_maintenance') AS maint_count,
                       (SELECT COALESCE(SUM(b.quantity), 0) FROM bulk_items b WHERE b.site_id = s.id) AS bulk_qty
                FROM sites s JOIN yards y ON y.id = s.yard_id
                LEFT JOIN owners o ON o.id = y.owner_id
                LEFT JOIN owners so ON so.id = s.owner_id
                {"WHERE y.id = ?" if yscope is not None else ""}
                ORDER BY y.id, CASE s.site_type WHEN 'rig' THEN 0 WHEN 'yard' THEN 1 ELSE 2 END, s.code""",
            ([yscope] if yscope is not None else []),
        ).fetchall()
        by_yard = {}
        for s in sites:
            by_yard.setdefault(s["yard_id"], []).append(s)
        return render_template("sites.html", yards=yards, by_yard=by_yard, is_admin=(g.user["role"] == "admin"))

    @app.route("/sites/new", methods=["GET", "POST"])
    @login_required
    def site_new():
        conn = db()
        user = g.user
        yscope = effective_yard(user)
        yards = conn.execute(
            "SELECT * FROM yards" + (" WHERE id = ?" if yscope is not None else "") + " ORDER BY id",
            ([yscope] if yscope is not None else []),
        ).fetchall()
        owners = conn.execute("SELECT * FROM owners ORDER BY id").fetchall()
        if request.method == "POST":
            yard_id = to_int(request.form.get("yard_id"))
            if yscope is not None:
                yard_id = user["yard_id"]
            yard = conn.execute("SELECT * FROM yards WHERE id = ?", (yard_id,)).fetchone() if yard_id else None
            if not yard:
                flash("اختر اليارد.", "error")
                return render_template("site_form.html", mode="new", site=None, yards=yards, owners=owners)
            code = clean_text(request.form.get("code"))
            if not code:
                flash("كود الموقع/البريمة مطلوب.", "error")
                return render_template("site_form.html", mode="new", site=None, yards=yards, owners=owners)
            name = clean_text(request.form.get("name")) or code
            owner_id = to_int(request.form.get("owner_id")) or None
            stype = request.form.get("site_type") if request.form.get("site_type") in D.SITE_TYPE_LABELS else "rig"
            active = 1 if request.form.get("active") else 0
            notes = clean_multiline(request.form.get("notes"))
            try:
                cur = conn.execute(
                    "INSERT INTO sites(code, name, yard_id, owner_id, site_type, active, notes, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (code, name, yard["id"], owner_id, stype, active, notes, D.now_str(), D.now_str()),
                )
                conn.commit()
                audit_note(action="create", entity="site", entity_id=cur.lastrowid,
                           summary=f"{code} — {name} ({yard['name']})")
                flash(f"تمت إضافة الموقع/البريمة: {code}", "success")
                return redirect(url_for("sites_list"))
            except sqlite3.IntegrityError:
                flash("هذا الكود موجود بالفعل داخل نفس اليارد.", "error")
        return render_template("site_form.html", mode="new", site=None, yards=yards, owners=owners)

    @app.route("/sites/<int:site_id>/edit", methods=["GET", "POST"])
    @login_required
    def site_edit(site_id):
        conn = db()
        user = g.user
        site = conn.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
        if not site:
            abort(404)
        if user["role"] != "admin" and site["yard_id"] != user["yard_id"]:
            abort(403)
        yscope = effective_yard(user)
        yards = conn.execute(
            "SELECT * FROM yards" + (" WHERE id = ?" if yscope is not None else "") + " ORDER BY id",
            ([yscope] if yscope is not None else []),
        ).fetchall()
        owners = conn.execute("SELECT * FROM owners ORDER BY id").fetchall()
        if request.method == "POST":
            code = clean_text(request.form.get("code"))
            if not code:
                flash("كود الموقع/البريمة مطلوب.", "error")
                return render_template("site_form.html", mode="edit", site=site, yards=yards, owners=owners)
            yard_id = site["yard_id"]
            if user["role"] == "admin":
                yard_id = to_int(request.form.get("yard_id")) or site["yard_id"]
                if not conn.execute("SELECT 1 FROM yards WHERE id = ?", (yard_id,)).fetchone():
                    yard_id = site["yard_id"]
            name = clean_text(request.form.get("name")) or code
            owner_id = to_int(request.form.get("owner_id")) or None
            stype = request.form.get("site_type") if request.form.get("site_type") in D.SITE_TYPE_LABELS else site["site_type"]
            active = 1 if request.form.get("active") else 0
            notes = clean_multiline(request.form.get("notes"))
            try:
                conn.execute(
                    "UPDATE sites SET code = ?, name = ?, yard_id = ?, owner_id = ?, site_type = ?, active = ?, notes = ?, updated_at = ? WHERE id = ?",
                    (code, name, yard_id, owner_id, stype, active, notes, D.now_str(), site_id),
                )
                conn.commit()
                audit_note(action="update", entity="site", entity_id=site_id, summary=f"{code} — {name}")
                flash("تم حفظ الموقع/البريمة.", "success")
                return redirect(url_for("sites_list"))
            except sqlite3.IntegrityError:
                flash("هذا الكود موجود بالفعل داخل نفس اليارد.", "error")
        return render_template("site_form.html", mode="edit", site=site, yards=yards, owners=owners)

    @app.route("/sites/<int:site_id>/delete", methods=["POST"])
    @login_required
    def site_delete(site_id):
        conn = db()
        user = g.user
        site = conn.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
        if not site:
            abort(404)
        if user["role"] != "admin" and site["yard_id"] != user["yard_id"]:
            abort(403)
        eq_count = conn.execute("SELECT COUNT(*) AS c FROM equipment WHERE current_site_id = ?", (site_id,)).fetchone()["c"]
        bulk_count = conn.execute("SELECT COUNT(*) AS c FROM bulk_items WHERE site_id = ?", (site_id,)).fetchone()["c"]
        if eq_count or bulk_count:
            flash("لا يمكن حذف الموقع لوجود معدات أو كميات مسجلة فيه. يمكنك تعطيله بدلاً من الحذف.", "error")
        else:
            conn.execute("DELETE FROM sites WHERE id = ?", (site_id,))
            conn.commit()
            audit_note(action="delete", entity="site", entity_id=site_id,
                       summary=f"{site['code']} — {site['name']}")
            flash("تم حذف الموقع.", "success")
        return redirect(url_for("sites_list"))

    # ========================================================================
    # BULK ITEMS ( количественные позиции )
    # ========================================================================
    def bulk_scope_sql(user):
        yscope = effective_yard(user)
        if yscope is None:
            return "", []
        return " AND COALESCE(s.yard_id, b.yard_id) = ?", [yscope]

    @app.route("/bulk")
    @login_required
    def bulk_list():
        conn = db()
        scope_sql, params = bulk_scope_sql(g.user)
        rows = conn.execute(
            f"""SELECT b.*, s.code AS site_code, y.name AS yard_name
                FROM bulk_items b LEFT JOIN sites s ON s.id = b.site_id
                LEFT JOIN yards y ON y.id = COALESCE(s.yard_id, b.yard_id)
                WHERE 1 = 1 {scope_sql} ORDER BY b.category, b.id""",
            params,
        ).fetchall()
        totals = {}
        for r in rows:
            totals[r["category"]] = totals.get(r["category"], 0) + (r["quantity"] or 0)
        return render_template("bulk.html", rows=rows, totals=totals)

    def bulk_form_context(conn, user):
        yscope = effective_yard(user)
        sites = conn.execute(
            f"""SELECT s.id, s.code, s.name, y.name AS yard_name, s.yard_id FROM sites s JOIN yards y ON y.id = s.yard_id
                {"WHERE y.id = ?" if yscope is not None else ""} ORDER BY y.id, s.site_type, s.code""",
            ([yscope] if yscope is not None else []),
        ).fetchall()
        yards = conn.execute(
            "SELECT * FROM yards" + (" WHERE id = ?" if yscope is not None else "") + " ORDER BY id",
            ([yscope] if yscope is not None else []),
        ).fetchall()
        cats = [r["category"] for r in conn.execute("SELECT DISTINCT category FROM bulk_items ORDER BY category")]
        return sites, yards, cats

    def can_access_bulk(conn, user, item):
        if user["role"] == "admin":
            return True
        yard_id = item["yard_id"]
        if item["site_id"]:
            s = conn.execute("SELECT yard_id FROM sites WHERE id = ?", (item["site_id"],)).fetchone()
            if s:
                yard_id = s["yard_id"]
        return yard_id == user["yard_id"]

    @app.route("/bulk/new", methods=["GET", "POST"])
    @login_required
    def bulk_new():
        conn = db()
        user = g.user
        sites, yards, cats = bulk_form_context(conn, user)
        item = None
        if request.method == "POST":
            category = clean_text(request.form.get("category"))
            if not category:
                flash("التصنيف مطلوب.", "error")
            else:
                site_id = to_int(request.form.get("site_id")) or None
                yard_id = to_int(request.form.get("yard_id")) or None
                if site_id:
                    s = conn.execute("SELECT yard_id FROM sites WHERE id = ?", (site_id,)).fetchone()
                    if not s:
                        site_id = None
                    else:
                        yard_id = s["yard_id"]
                elif user["role"] != "admin":
                    yard_id = user["yard_id"]
                cur = conn.execute(
                    "INSERT INTO bulk_items(category, description, size, quantity, site_id, yard_id, notes, source, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        category, clean_text(request.form.get("description")), clean_text(request.form.get("size")),
                        to_float(request.form.get("quantity"), 0.0), site_id, yard_id,
                        clean_multiline(request.form.get("notes")), "manual", D.now_str(),
                    ),
                )
                conn.commit()
                audit_note(action="create", entity="bulk_item", entity_id=cur.lastrowid,
                           summary=f"{category} — {clean_text(request.form.get('description'))}")
                flash("تمت إضافة الصنف.", "success")
                return redirect(url_for("bulk_list"))
        return render_template("bulk_form.html", mode="new", item=item, sites=sites, yards=yards, cats=cats)

    @app.route("/bulk/<int:item_id>/edit", methods=["GET", "POST"])
    @login_required
    def bulk_edit(item_id):
        conn = db()
        user = g.user
        item = conn.execute("SELECT * FROM bulk_items WHERE id = ?", (item_id,)).fetchone()
        if not item:
            abort(404)
        if not can_access_bulk(conn, user, item):
            abort(403)
        sites, yards, cats = bulk_form_context(conn, user)
        if request.method == "POST":
            category = clean_text(request.form.get("category"))
            if not category:
                flash("التصنيف مطلوب.", "error")
            else:
                site_id = to_int(request.form.get("site_id")) or None
                yard_id = to_int(request.form.get("yard_id")) or None
                if site_id:
                    s = conn.execute("SELECT yard_id FROM sites WHERE id = ?", (site_id,)).fetchone()
                    if not s:
                        site_id = None
                    else:
                        yard_id = s["yard_id"]
                elif user["role"] != "admin":
                    yard_id = user["yard_id"]
                conn.execute(
                    "UPDATE bulk_items SET category = ?, description = ?, size = ?, quantity = ?, site_id = ?, yard_id = ?, notes = ?, updated_at = ? WHERE id = ?",
                    (
                        category, clean_text(request.form.get("description")), clean_text(request.form.get("size")),
                        to_float(request.form.get("quantity"), 0.0), site_id, yard_id,
                        clean_multiline(request.form.get("notes")), D.now_str(), item_id,
                    ),
                )
                conn.commit()
                audit_note(action="update", entity="bulk_item", entity_id=item_id,
                           summary=f"{category} — {clean_text(request.form.get('description'))}")
                flash("تم حفظ الصنف.", "success")
                return redirect(url_for("bulk_list"))
        return render_template("bulk_form.html", mode="edit", item=item, sites=sites, yards=yards, cats=cats)

    @app.route("/bulk/<int:item_id>/delete", methods=["POST"])
    @login_required
    def bulk_delete(item_id):
        conn = db()
        item = conn.execute("SELECT * FROM bulk_items WHERE id = ?", (item_id,)).fetchone()
        if not item:
            abort(404)
        if not can_access_bulk(conn, g.user, item):
            abort(403)
        conn.execute("DELETE FROM bulk_items WHERE id = ?", (item_id,))
        conn.commit()
        audit_note(action="delete", entity="bulk_item", entity_id=item_id,
                   summary=f"{item['category']} — {item['description'] or ''}")
        flash("تم حذف الصنف.", "success")
        return redirect(url_for("bulk_list"))

    # ========================================================================
    # IMPORT
    # ========================================================================
    @app.route("/import", methods=["GET", "POST"])
    @admin_required
    def import_page():
        conn = db()
        if request.method == "POST":
            f = request.files.get("file")
            if not f or not f.filename:
                flash("اختر ملف Excel (.xlsx).", "error")
                return redirect(url_for("import_page"))
            orig_name = f.filename
            if not orig_name.lower().endswith(".xlsx"):
                flash("الملف يجب أن يكون بصيغة .xlsx (نفس قالب الملف الحالي).", "error")
                return redirect(url_for("import_page"))
            saved = D.IMPORT_DIR / f"{uuid.uuid4().hex}.xlsx"
            f.save(str(saved))
            try:
                report = IMP.import_workbook(str(saved), orig_name, g.user["id"])
            except Exception as exc:
                traceback.print_exc()
                flash(f"تعذر استيراد الملف: {exc}", "error")
                return redirect(url_for("import_page"))
            tot = report["totals"]
            notify_text(
                f"📥 <b>تم استيراد ملف Excel</b>\nالملف: {esc(orig_name)}\n"
                f"جديد: {tot['new']} — محدّث: {tot['updated']} — منقول: {tot['moved']} — "
                f"مواقع جديدة: {tot['new_sites']} — تعارضات: {tot['conflicts']}\nبواسطة: {esc(g.user['full_name'])}",
                admin_only=True,
            )
            audit_note(action="import", entity="import", entity_id=report["batch_id"],
                       summary=f"استيراد ملف: {orig_name}",
                       details={"file": orig_name, "new": tot["new"], "updated": tot["updated"],
                                "moved": tot["moved"], "new_sites": tot["new_sites"],
                                "conflicts": tot["conflicts"]})
            flash(
                f"تم الاستيراد بنجاح: {tot['new']} معدة جديدة، {tot['updated']} محدّثة، {tot['moved']} منقولة، "
                f"{tot['new_sites']} موقع جديد.",
                "success",
            )
            return redirect(url_for("import_page", batch=report["batch_id"]))

        batches = conn.execute(
            "SELECT b.*, u.full_name AS user_name FROM import_batches b LEFT JOIN users u ON u.id = b.user_id ORDER BY b.id DESC LIMIT 15"
        ).fetchall()
        batch_id = to_int(request.args.get("batch"))
        batch = None
        report = None
        if batch_id:
            batch = conn.execute(
                "SELECT b.*, u.full_name AS user_name FROM import_batches b LEFT JOIN users u ON u.id = b.user_id WHERE b.id = ?",
                (batch_id,),
            ).fetchone()
        elif batches:
            batch = batches[0]
        if batch:
            try:
                report = json.loads(batch["report_json"] or "{}")
            except Exception:
                report = None
        return render_template("import.html", batches=batches, batch=batch, report=report)

    # ========================================================================
    # REPORTS
    # ========================================================================
    def build_reports_data(user):
        conn = db()
        yscope = effective_yard(user)
        p = [yscope] if yscope is not None else []
        ysql = " AND s.yard_id = ?" if yscope is not None else ""
        by_yard = conn.execute(
            f"""SELECT y.id, y.name, o.name AS owner_name,
                       (SELECT COUNT(*) FROM sites s WHERE s.yard_id = y.id) AS sites_count,
                       (SELECT COUNT(*) FROM equipment e JOIN sites s ON s.id = e.current_site_id WHERE s.yard_id = y.id AND e.active = 1) AS eq_count,
                       (SELECT COUNT(*) FROM equipment e JOIN sites s ON s.id = e.current_site_id WHERE s.yard_id = y.id AND e.active = 1 AND e.needs_review = 1) AS review_count,
                       (SELECT COUNT(*) FROM equipment e JOIN sites s ON s.id = e.current_site_id WHERE s.yard_id = y.id AND e.active = 1 AND e.status = 'under_maintenance') AS maint_count
                FROM yards y LEFT JOIN owners o ON o.id = y.owner_id
                {"WHERE y.id = ?" if yscope is not None else ""} ORDER BY y.id""",
            p,
        ).fetchall()
        by_site = conn.execute(
            f"""SELECT s.id, y.name AS yard_name, s.code, s.name, s.site_type, s.active,
                       COALESCE(so.name, o.name) AS owner_name,
                       (SELECT COUNT(*) FROM equipment e WHERE e.current_site_id = s.id AND e.active = 1) AS eq_count,
                       (SELECT COUNT(*) FROM equipment e WHERE e.current_site_id = s.id AND e.active = 1 AND e.needs_review = 1) AS review_count,
                       (SELECT COUNT(*) FROM equipment e WHERE e.current_site_id = s.id AND e.active = 1 AND e.status = 'under_maintenance') AS maint_count
                FROM sites s JOIN yards y ON y.id = s.yard_id
                LEFT JOIN owners o ON o.id = y.owner_id LEFT JOIN owners so ON so.id = s.owner_id
                WHERE 1 = 1 {ysql} ORDER BY y.id, s.site_type, s.code""",
            p,
        ).fetchall()
        by_owner = conn.execute(
            f"""SELECT o.name,
                       (SELECT COUNT(*) FROM sites s WHERE COALESCE(s.owner_id, (SELECT owner_id FROM yards y WHERE y.id = s.yard_id)) = o.id) AS sites_count,
                       (SELECT COUNT(*) FROM equipment e JOIN sites s ON s.id = e.current_site_id
                         WHERE COALESCE(s.owner_id, (SELECT owner_id FROM yards y WHERE y.id = s.yard_id)) = o.id AND e.active = 1
                         {"AND s.yard_id = ?" if yscope is not None else ""}) AS eq_count
                FROM owners o ORDER BY o.id""",
            p,
        ).fetchall()
        by_category = conn.execute(
            f"""SELECT COALESCE(c.name, 'غير مصنف') AS name, COALESCE(c.name_ar, c.name, 'غير مصنف') AS name_ar,
                       COUNT(*) AS total,
                       SUM(CASE WHEN e.current_site_id IS NOT NULL THEN 1 ELSE 0 END) AS located,
                       SUM(CASE WHEN e.current_site_id IS NULL THEN 1 ELSE 0 END) AS unassigned,
                       SUM(CASE WHEN e.status = 'under_maintenance' THEN 1 ELSE 0 END) AS maint,
                       SUM(CASE WHEN e.status = 'needs_inspection' THEN 1 ELSE 0 END) AS insp,
                       SUM(CASE WHEN e.needs_review = 1 THEN 1 ELSE 0 END) AS review
                FROM equipment e LEFT JOIN categories c ON c.id = e.category_id
                LEFT JOIN sites s ON s.id = e.current_site_id
                WHERE e.active = 1 {ysql} GROUP BY COALESCE(c.name, 'غير مصنف') ORDER BY total DESC""",
            p,
        ).fetchall()
        by_status = conn.execute(
            f"""SELECT e.status, COUNT(*) AS c FROM equipment e LEFT JOIN sites s ON s.id = e.current_site_id
                WHERE e.active = 1 {ysql} GROUP BY e.status""",
            p,
        ).fetchall()
        limit_due = (date.today() + timedelta(days=30)).isoformat()
        due_list = conn.execute(
            EQ_SELECT + " WHERE e.active = 1" + ysql + " AND e.due_date IS NOT NULL AND e.due_date != '' AND e.due_date <= ? ORDER BY e.due_date",
            p + [limit_due],
        ).fetchall()
        unassigned_list = []
        if yscope is None:
            unassigned_list = conn.execute(
                EQ_SELECT + " WHERE e.active = 1 AND e.current_site_id IS NULL ORDER BY COALESCE(c.sort_order, 999), e.serial_no LIMIT 100"
            ).fetchall()
            unassigned_count = conn.execute("SELECT COUNT(*) AS c FROM equipment WHERE active = 1 AND current_site_id IS NULL").fetchone()["c"]
        else:
            unassigned_count = 0
        bulk_rows = conn.execute(
            f"""SELECT b.category, COUNT(*) AS rows_count, COALESCE(SUM(b.quantity), 0) AS total_qty,
                       y.name AS yard_name
                FROM bulk_items b LEFT JOIN sites s ON s.id = b.site_id LEFT JOIN yards y ON y.id = COALESCE(s.yard_id, b.yard_id)
                WHERE 1 = 1 {"AND COALESCE(s.yard_id, b.yard_id) = ?" if yscope is not None else ""}
                GROUP BY b.category, y.id ORDER BY b.category""",
            p,
        ).fetchall()
        maint_summary = {}
        for r in conn.execute(
            f"""SELECT m.status, COUNT(*) AS c FROM maintenance m JOIN equipment e ON e.id = m.equipment_id
                LEFT JOIN sites s ON s.id = e.current_site_id WHERE 1=1 {ysql} GROUP BY m.status""",
            p,
        ).fetchall():
            maint_summary[r["status"]] = r["c"]
        return dict(
            by_yard=by_yard, by_site=by_site, by_owner=by_owner, by_category=by_category,
            by_status={r["status"]: r["c"] for r in by_status}, due_list=due_list,
            unassigned_list=unassigned_list, unassigned_count=unassigned_count,
            bulk_rows=bulk_rows, maint_summary=maint_summary, limit_due=limit_due,
        )

    @app.route("/reports")
    @login_required
    def reports_page():
        data = build_reports_data(g.user)
        return render_template("reports.html", **data)

    @app.route("/reports/export/full.xlsx")
    @login_required
    def export_full():
        yscope = effective_yard(g.user)
        bio = R.export_full(yard_id=yscope)
        name = f"TRS_Report_{date.today().isoformat()}.xlsx"
        return send_file(bio, as_attachment=True, download_name=name,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @app.route("/reports/export/equipment.xlsx")
    @login_required
    def export_equipment():
        conn = db()
        where, params = equipment_where(g.user, request.args)
        rows = conn.execute(
            EQ_SELECT + f" WHERE {where} ORDER BY COALESCE(c.sort_order, 999), c.name, y.name, s.code, e.serial_no",
            params,
        ).fetchall()
        headers = [
            "#", "رقم المعدة (Serial)", "التصنيف (Category)", "الوصف", "المقاس (Size)", "النوع/الموديل",
            "السعة (Capacity)", "الماركة (Brand)", "اليارد (Yard)", "الموقع/البريمة (Site)", "الأونر (Owner)",
            "الحالة (Status)", "تاريخ الفحص (Inspection)", "تاريخ الاستحقاق (Due)", "فئة الفحص",
            "يحتاج مراجعة", "ملاحظة المراجعة", "ملاحظات", "Remarks", "المصدر",
        ]
        out_rows = []
        for i, r in enumerate(rows, start=1):
            out_rows.append([
                i, r["serial_no"], r["category_name"] or "", r["description"] or "", r["size"] or "",
                r["model_type"] or "", r["capacity"] or "", r["brand"] or "", r["yard_name"] or "",
                r["site_code"] or "", r["owner_name"] or "", D.STATUS_LABELS.get(r["status"], r["status"]),
                r["inspection_date"] or "", r["due_date"] or "", r["inspection_category"] or "",
                "نعم" if r["needs_review"] else "", r["review_note"] or "", r["notes"] or "",
                r["remarks"] or "", f"{r['source_sheet'] or ''}#{r['source_row'] or ''}",
            ])
        bio = R.export_table("المعدات", headers, out_rows)
        return send_file(bio, as_attachment=True, download_name=f"TRS_Equipment_{date.today().isoformat()}.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @app.route("/reports/export/maintenance.xlsx")
    @login_required
    def export_maintenance():
        conn = db()
        yscope = effective_yard(g.user)
        rows = conn.execute(
            f"""SELECT m.*, e.serial_no, c.name AS category_name, y.name AS yard_name, s.code AS site_code, u.full_name AS created_by_name
                FROM maintenance m JOIN equipment e ON e.id = m.equipment_id
                LEFT JOIN categories c ON c.id = e.category_id
                LEFT JOIN sites cur ON cur.id = e.current_site_id LEFT JOIN yards y ON y.id = cur.yard_id
                LEFT JOIN sites s ON s.id = m.site_id LEFT JOIN users u ON u.id = m.created_by
                {"WHERE cur.yard_id = ?" if yscope is not None else ""} ORDER BY m.id DESC""",
            ([yscope] if yscope is not None else []),
        ).fetchall()
        headers = ["#", "رقم المعدة", "التصنيف", "اليارد", "الموقع", "النوع", "العنوان", "الحالة", "الأولوية",
                   "تاريخ البلاغ", "البدء", "الانتهاء", "التكلفة", "قطع الغيار", "الورشة/المقاول", "ملاحظات", "أنشأها", "تاريخ الإنشاء",
                   "Charge To", "Unit Name", "Unit No.", "Hours / Km", "Locations", "Ordered By", "Approved By",
                   "Inspection Result", "Description of Work Completed", "Material Requisition No & date",
                   "Work Completed By", "Repair Acceptance", "NCR No.", "Work Checked By", "Check Date"]
        out_rows = [
            [m["id"], m["serial_no"], m["category_name"] or "", m["yard_name"] or "", m["site_code"] or "",
             D.MTYPE_LABELS.get(m["mtype"], m["mtype"]), m["title"], D.MSTATUS_LABELS.get(m["status"], m["status"]),
             D.PRIORITY_LABELS.get(m["priority"], m["priority"]), m["reported_at"] or "", m["started_at"] or "",
             m["completed_at"] or "", m["cost"] or 0, m["parts"] or "", m["vendor"] or "", m["notes"] or "",
             m["created_by_name"] or "", m["created_at"] or "",
             m["charge_to"] or "", m["unit_name"] or "", m["unit_no"] or "", m["hours_km"] or "",
             m["location_text"] or "", m["ordered_by"] or "", m["approved_by"] or "",
             m["inspection_result"] or "", m["work_done"] or "", m["material_req"] or "",
             m["work_completed_by"] or "", D.ACCEPTANCE_LABELS.get(m["acceptance"], m["acceptance"] or ""),
             m["ncr_no"] or "", m["checked_by"] or "", m["check_date"] or ""]
            for m in rows
        ]
        bio = R.export_table("الصيانات", headers, out_rows)
        return send_file(bio, as_attachment=True, download_name=f"TRS_Maintenance_{date.today().isoformat()}.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    # ========================================================================
    # USERS (admin)
    # ========================================================================
    @app.route("/users")
    @admin_required
    def users_list():
        conn = db()
        users = conn.execute(
            "SELECT u.*, y.name AS yard_name FROM users u LEFT JOIN yards y ON y.id = u.yard_id ORDER BY u.id"
        ).fetchall()
        return render_template("users.html", users=users)

    def _valid_email(value):
        v = D.normalize_email(value)
        return v if re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", v) else ""

    @app.route("/users/new", methods=["GET", "POST"])
    @admin_required
    def user_new():
        conn = db()
        yards = conn.execute("SELECT * FROM yards ORDER BY id").fetchall()
        if request.method == "POST":
            full_name = clean_text(request.form.get("full_name"))
            email = _valid_email(request.form.get("email"))
            role = request.form.get("role") if request.form.get("role") in D.ROLE_LABELS else "yard_manager"
            yard_id = to_int(request.form.get("yard_id")) or None
            chat_id = clean_text(request.form.get("telegram_chat_id"))
            active = 1 if request.form.get("active") else 0
            err = None
            if not full_name or not email:
                err = "الاسم الكامل وبريد جوجل (Gmail) مطلوبان."
            elif D.get_user_by_email(conn, email):
                err = "هذا البريد الإلكتروني مسجّل بالفعل."
            if err:
                flash(err, "error")
            else:
                try:
                    # Username and password are internal only (never shown); the user signs in with Google.
                    username = _google_unique_username(conn, email)
                    cur = conn.execute(
                        "INSERT INTO users(username, password_hash, full_name, role, yard_id, email, telegram_chat_id, link_code, active, created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (username, generate_password_hash(secrets.token_urlsafe(32)), full_name, role,
                         yard_id if role == "yard_manager" else None, email, chat_id, D.new_link_code(), active, D.now_str()),
                    )
                    conn.commit()
                    audit_note(action="create", entity="user", entity_id=cur.lastrowid,
                               summary=full_name, details={"email": email, "role": role,
                                                           "yard_id": yard_id if role == "yard_manager" else None,
                                                           "active": bool(active)})
                    flash("تم إنشاء المستخدم. سيدخل بحساب جوجل باستخدام نفس البريد الإلكتروني.", "success")
                    return redirect(url_for("users_list"))
                except sqlite3.IntegrityError:
                    flash("هذا البريد الإلكتروني مسجّل بالفعل.", "error")
        return render_template("user_form.html", mode="new", user=None, yards=yards)

    @app.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
    @admin_required
    def user_edit(user_id):
        conn = db()
        u = D.get_user_by_id(conn, user_id)
        if not u:
            abort(404)
        yards = conn.execute("SELECT * FROM yards ORDER BY id").fetchall()
        if request.method == "POST":
            full_name = clean_text(request.form.get("full_name"))
            role = request.form.get("role") if request.form.get("role") in D.ROLE_LABELS else u["role"]
            yard_id = to_int(request.form.get("yard_id")) or None
            chat_id = clean_text(request.form.get("telegram_chat_id"))
            active = 1 if request.form.get("active") else 0
            if user_id == g.user["id"]:
                role = "admin"
                active = 1
            # Email can be set/changed only while no Google account is linked yet.
            if u["google_sub"]:
                email = u["email"] or ""
            elif "email" not in request.form:
                email = u["email"] or ""  # field not submitted: keep the saved email
            else:
                email_in = (request.form.get("email") or "").strip()
                if email_in:
                    email = _valid_email(email_in)
                    if not email:
                        flash("صيغة البريد الإلكتروني غير صحيحة.", "error")
                        return render_template("user_form.html", mode="edit", user=u, yards=yards)
                else:
                    email = ""
            if not full_name:
                flash("الاسم الكامل مطلوب.", "error")
            else:
                dup = D.get_user_by_email(conn, email) if email else None
                if dup is not None and dup["id"] != user_id:
                    flash("هذا البريد الإلكتروني مسجّل لمستخدم آخر.", "error")
                else:
                    try:
                        conn.execute(
                            "UPDATE users SET full_name = ?, role = ?, yard_id = ?, email = ?, telegram_chat_id = ?, active = ? WHERE id = ?",
                            (full_name, role, yard_id if role == "yard_manager" else None,
                             email or None, chat_id, active, user_id),
                        )
                        if not u["link_code"]:
                            conn.execute("UPDATE users SET link_code = ? WHERE id = ?", (D.new_link_code(), user_id))
                        conn.commit()
                        audit_note(action="update", entity="user", entity_id=user_id, summary=full_name,
                                   details={"role": role, "yard_id": yard_id if role == "yard_manager" else None,
                                            "email": email or None, "active": bool(active)})
                        flash("تم حفظ المستخدم.", "success")
                        return redirect(url_for("users_list"))
                    except sqlite3.IntegrityError:
                        flash("هذا البريد الإلكتروني مسجّل بالفعل.", "error")
        return render_template("user_form.html", mode="edit", user=u, yards=yards)

    # ========================================================================
    # SETTINGS (admin)
    # ========================================================================
    @app.route("/settings")
    @admin_required
    def settings_page():
        conn = db()
        owners = conn.execute(
            "SELECT o.*, (SELECT COUNT(*) FROM sites s WHERE s.owner_id = o.id) AS sites_count FROM owners o ORDER BY o.id"
        ).fetchall()
        yards = conn.execute(
            "SELECT y.*, o.name AS owner_name, (SELECT COUNT(*) FROM sites s WHERE s.yard_id = y.id) AS sites_count, (SELECT COUNT(*) FROM equipment e JOIN sites s ON s.id = e.current_site_id WHERE s.yard_id = y.id AND e.active = 1) AS eq_count FROM yards y LEFT JOIN owners o ON o.id = y.owner_id ORDER BY y.id"
        ).fetchall()
        categories = conn.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM equipment e WHERE e.category_id = c.id) AS eq_count FROM categories c ORDER BY c.sort_order, c.name"
        ).fetchall()
        token = D.get_setting(conn, "telegram_bot_token", "")
        enabled = D.get_setting(conn, "telegram_enabled", "0") == "1"
        heartbeat = D.get_setting(conn, "bot_heartbeat", "")
        bot_mode = BOT.bot_mode()
        webhook_ok = D.get_setting(conn, "telegram_webhook_ok", "0") == "1"
        webhook_url = D.get_setting(conn, "telegram_webhook_url", "")
        public_url = BOT.public_base_url(request.url_root)
        bot_online = False
        if bot_mode == "webhook":
            bot_online = bool(enabled and token and webhook_ok)
        elif heartbeat:
            try:
                hb = datetime.strptime(heartbeat, "%Y-%m-%d %H:%M:%S")
                bot_online = (datetime.now() - hb).total_seconds() < 97
            except ValueError:
                bot_online = False
        g_enabled, g_cid, g_csec = google_config(conn)
        return render_template(
            "settings.html", owners=owners, yards=yards, categories=categories, token=bool(token),
            token_tail=token[-4:] if len(token) >= 12 else "",
            enabled=enabled, heartbeat=heartbeat, bot_online=bot_online,
            bot_username=D.get_setting(conn, "bot_username", ""),
            bot_mode=bot_mode, webhook_ok=webhook_ok, webhook_url=webhook_url,
            public_url=public_url,
            google_enabled=g_enabled, google_ready=bool(g_enabled and g_cid and g_csec),
            google_client_id=g_cid, google_secret_set=bool(g_csec),
            google_secret_tail=g_csec[-4:] if len(g_csec) >= 12 else "",
            google_allowed_domains=D.get_setting(conn, "google_allowed_domains", "gmail.com"),
            google_redirect_uri=url_for("google_callback", _external=True),
        )

    @app.route("/settings/google", methods=["POST"])
    @admin_required
    def settings_google():
        conn = db()
        old_cid = (D.get_setting(conn, "google_client_id", "") or "").strip()
        old_csec = (D.get_setting(conn, "google_client_secret", "") or "").strip()
        cid = (request.form.get("client_id") or "").strip()
        submitted = (request.form.get("client_secret") or "").strip()
        if request.form.get("clear_secret") or request.form.get("clear_google"):
            csec = ""
        elif submitted:
            csec = submitted
        else:
            csec = old_csec  # empty field keeps the saved secret
        want_enabled = bool(request.form.get("enabled")) and not request.form.get("clear_google")
        raw_domains = (request.form.get("allowed_domains") or "").strip()
        parts = [p.strip().lower().lstrip("@") for p in re.split(r"[\s,;]+", raw_domains) if p.strip()]
        if not parts:
            parts = ["gmail.com"]
        if "*" in parts:
            parts = ["*"]
        domains = ", ".join(dict.fromkeys(parts))
        D.set_setting(conn, "google_client_id", cid)
        D.set_setting(conn, "google_client_secret", csec)
        D.set_setting(conn, "google_allowed_domains", domains)
        D.set_setting(conn, "google_enabled", "1" if (want_enabled and cid and csec) else "0")
        conn.commit()
        audit_note(action="settings", entity="settings",
                   details={"google_enabled": bool(want_enabled and cid and csec),
                            "client_id_changed": cid != old_cid, "secret_changed": csec != old_csec,
                            "allowed_domains": domains})
        if want_enabled and not (cid and csec):
            flash("تم الحفظ، لكن الدخول بجوجل لن يعمل حتى تدخل Client ID و Client Secret.", "warning")
        elif want_enabled:
            flash("تم حفظ إعدادات الدخول بحساب جوجل وتفعيلها.", "success")
        else:
            flash("تم حفظ الإعدادات. الدخول بحساب جوجل غير مفعّل حالياً.", "success")
        return redirect(url_for("settings_page") + "#google")

    @app.route("/settings/telegram", methods=["POST"])
    @admin_required
    def settings_telegram():
        conn = db()
        old_token = (D.get_setting(conn, "telegram_bot_token", "") or "").strip()
        submitted = (request.form.get("token") or "").strip()
        clear_token = bool(request.form.get("clear_token"))
        if clear_token:
            token = ""
        elif submitted:
            token = submitted
        else:
            token = old_token  # empty field keeps the saved token
        want_enabled = bool(request.form.get("enabled"))
        D.set_setting(conn, "telegram_bot_token", token)
        D.set_setting(conn, "telegram_enabled", "1" if want_enabled else "0")
        org = clean_text(request.form.get("org_name"))
        if org:
            D.set_setting(conn, "org_name", org)
        token_changed = token != old_token
        if token_changed and old_token and D.get_setting(conn, "telegram_webhook_ok", "0") == "1":
            try:
                BOT.tg_call(old_token, "deleteWebhook", timeout=10)
            except Exception:
                pass
        if token_changed:
            D.set_setting(conn, "bot_heartbeat", "")
            D.set_setting(conn, "bot_username", "")
            D.set_setting(conn, "telegram_update_offset", "")
            D.set_setting(conn, "telegram_last_update_id", "")
        conn.commit()
        audit_note(action="settings", entity="settings",
                   details={"telegram_enabled": bool(want_enabled and token),
                            "token_changed": bool(token_changed), "org_name": org or ""})
        if BOT.bot_mode() == "webhook":
            ok, msg = BOT.sync_webhook(request.url_root, rotate_secret=token_changed)
            if want_enabled and token:
                flash(msg, "success" if ok else "error")
            else:
                flash("تم حفظ الإعدادات. البوت غير مفعّل حالياً.", "success")
            return redirect(url_for("settings_page") + "#telegram")
        if want_enabled and not token:
            flash("تم الحفظ، لكن التوكن فارغ — البوت لن يعمل حتى تضيف توكن من BotFather.", "warning")
        elif want_enabled:
            flash("تم حفظ إعدادات تليجرام. البوت يعمل تلقائياً مع التطبيق خلال ثوانٍ (لو التوكن صحيح ومفعّل).", "success")
        else:
            flash("تم حفظ الإعدادات. البوت غير مفعّل حالياً.", "success")
        return redirect(url_for("settings_page") + "#telegram")

    @app.route("/settings/backup.db")
    @admin_required
    def settings_backup_db():
        """Download a consistent snapshot of the SQLite database (admin only; contains secrets)."""
        import tempfile
        conn = db()
        tmp_dir = D.DATA_DIR / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix="trs-backup-", suffix=".db", dir=str(tmp_dir))
        os.close(fd)
        try:
            dest = sqlite3.connect(tmp_path)
            try:
                conn.backup(dest)
            finally:
                dest.close()
            with open(tmp_path, "rb") as fh:
                payload = fh.read()
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        return Response(
            payload,
            mimetype="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="trs-backup-{stamp}.db"'},
        )

    @app.route("/settings/owners/save", methods=["POST"])
    @admin_required
    def owner_save():
        conn = db()
        oid = to_int(request.form.get("id"))
        name = clean_text(request.form.get("name"))
        name_en = clean_text(request.form.get("name_en"))
        notes = clean_multiline(request.form.get("notes"))
        if not name:
            flash("اسم الأونر مطلوب.", "error")
        else:
            try:
                if oid:
                    conn.execute("UPDATE owners SET name = ?, name_en = ?, notes = ? WHERE id = ?", (name, name_en, notes, oid))
                    audit_note(action="update", entity="owner", entity_id=oid, summary=name)
                else:
                    cur = conn.execute("INSERT INTO owners(name, name_en, notes) VALUES(?,?,?)", (name, name_en, notes))
                    audit_note(action="create", entity="owner", entity_id=cur.lastrowid, summary=name)
                conn.commit()
                flash("تم حفظ الأونر.", "success")
            except sqlite3.IntegrityError:
                flash("اسم الأونر موجود بالفعل.", "error")
        return redirect(url_for("settings_page") + "#owners")

    @app.route("/settings/owners/<int:oid>/delete", methods=["POST"])
    @admin_required
    def owner_delete(oid):
        conn = db()
        old = conn.execute("SELECT name FROM owners WHERE id = ?", (oid,)).fetchone()
        conn.execute("DELETE FROM owners WHERE id = ?", (oid,))
        conn.commit()
        audit_note(action="delete", entity="owner", entity_id=oid, summary=(old["name"] if old else ""))
        flash("تم حذف الأونر (أي مواقع/يارادات مرتبطة أصبحت بدون أونر).", "success")
        return redirect(url_for("settings_page") + "#owners")

    @app.route("/settings/yards/save", methods=["POST"])
    @admin_required
    def yard_save():
        conn = db()
        yid = to_int(request.form.get("id"))
        name = clean_text(request.form.get("name"))
        code = clean_text(request.form.get("code"))
        owner_id = to_int(request.form.get("owner_id")) or None
        notes = clean_multiline(request.form.get("notes"))
        if not name or not code:
            flash("اسم اليارد والكود مطلوبان.", "error")
        else:
            try:
                if yid:
                    conn.execute("UPDATE yards SET name = ?, code = ?, owner_id = ?, notes = ? WHERE id = ?", (name, code, owner_id, notes, yid))
                    audit_note(action="update", entity="yard", entity_id=yid, summary=f"{name} ({code})")
                else:
                    cur = conn.execute("INSERT INTO yards(name, code, owner_id, notes) VALUES(?,?,?,?)", (name, code, owner_id, notes))
                    audit_note(action="create", entity="yard", entity_id=cur.lastrowid, summary=f"{name} ({code})")
                conn.commit()
                flash("تم حفظ اليارد.", "success")
            except sqlite3.IntegrityError:
                flash("اسم اليارد أو الكود مستخدم بالفعل.", "error")
        return redirect(url_for("settings_page") + "#yards")

    @app.route("/settings/yards/<int:yid>/delete", methods=["POST"])
    @admin_required
    def yard_delete(yid):
        conn = db()
        cnt = conn.execute("SELECT COUNT(*) AS c FROM sites WHERE yard_id = ?", (yid,)).fetchone()["c"]
        if cnt:
            flash("لا يمكن حذف اليارد لوجود مواقع/بريمات مسجلة عليه.", "error")
        else:
            old = conn.execute("SELECT name, code FROM yards WHERE id = ?", (yid,)).fetchone()
            conn.execute("DELETE FROM yards WHERE id = ?", (yid,))
            conn.commit()
            audit_note(action="delete", entity="yard", entity_id=yid,
                       summary=(f"{old['name']} ({old['code']})" if old else ""))
            flash("تم حذف اليارد.", "success")
        return redirect(url_for("settings_page") + "#yards")

    @app.route("/settings/categories/save", methods=["POST"])
    @admin_required
    def category_save():
        conn = db()
        cid = to_int(request.form.get("id"))
        name = clean_text(request.form.get("name"))
        name_ar = clean_text(request.form.get("name_ar"))
        sort_order = to_int(request.form.get("sort_order"), 0) or 0
        if not name:
            flash("اسم التصنيف مطلوب.", "error")
        else:
            try:
                if cid:
                    conn.execute("UPDATE categories SET name = ?, name_ar = ?, sort_order = ? WHERE id = ?", (name, name_ar, sort_order, cid))
                    audit_note(action="update", entity="category", entity_id=cid, summary=f"{name} — {name_ar}")
                else:
                    cur = conn.execute("INSERT INTO categories(name, name_ar, sort_order) VALUES(?,?,?)", (name, name_ar, sort_order))
                    audit_note(action="create", entity="category", entity_id=cur.lastrowid, summary=f"{name} — {name_ar}")
                conn.commit()
                flash("تم حفظ التصنيف.", "success")
            except sqlite3.IntegrityError:
                flash("اسم التصنيف موجود بالفعل.", "error")
        return redirect(url_for("settings_page") + "#categories")

    @app.route("/settings/categories/<int:cid>/delete", methods=["POST"])
    @admin_required
    def category_delete(cid):
        conn = db()
        cnt = conn.execute("SELECT COUNT(*) AS c FROM equipment WHERE category_id = ?", (cid,)).fetchone()["c"]
        if cnt:
            flash("لا يمكن حذف التصنيف لوجود معدات مرتبطة به.", "error")
        else:
            old = conn.execute("SELECT name, name_ar FROM categories WHERE id = ?", (cid,)).fetchone()
            conn.execute("DELETE FROM categories WHERE id = ?", (cid,))
            conn.commit()
            audit_note(action="delete", entity="category", entity_id=cid,
                       summary=(f"{old['name']} — {old['name_ar'] or ''}" if old else ""))
            flash("تم حذف التصنيف.", "success")
        return redirect(url_for("settings_page") + "#categories")

    # ========================================================================
    # AUDIT LOG (admin only) — who changed what and when
    # ========================================================================
    @app.route("/audit")
    @admin_required
    def audit_page():
        conn = db()
        where = ["1 = 1"]
        params = []
        q = (request.args.get("q") or "").strip()
        if q:
            like = f"%{q}%"
            where.append(
                "(a.summary LIKE ? OR a.details LIKE ? OR COALESCE(a.full_name, u.full_name, '') LIKE ? "
                "OR CAST(a.entity_id AS TEXT) LIKE ?)"
            )
            params += [like, like, like, like]
        action = (request.args.get("action") or "").strip()
        if action in D.AUDIT_ACTION_LABELS:
            where.append("a.action = ?")
            params.append(action)
        else:
            action = ""
        entity = (request.args.get("entity") or "").strip()
        if entity in D.AUDIT_ENTITY_LABELS:
            where.append("a.entity = ?")
            params.append(entity)
        else:
            entity = ""
        uid_filter = to_int(request.args.get("user_id"))
        if uid_filter:
            where.append("a.user_id = ?")
            params.append(uid_filter)
        date_from = valid_date(request.args.get("date_from"))
        date_to = valid_date(request.args.get("date_to"))
        if date_from:
            where.append("a.created_at >= ?")
            params.append(date_from + " 00:00:00")
        if date_to:
            where.append("a.created_at <= ?")
            params.append(date_to + " 23:59:59")
        wsql = " AND ".join(where)
        base = "FROM audit_log a LEFT JOIN users u ON u.id = a.user_id"
        total = conn.execute(f"SELECT COUNT(*) AS c {base} WHERE {wsql}", params).fetchone()["c"]
        pg = paginate(total, to_int(request.args.get("page"), 1), 50)
        rows = conn.execute(
            f"""SELECT a.id, a.user_id, a.full_name, u.full_name AS current_full_name, a.action, a.entity,
                       a.entity_id, a.summary, a.details, a.ip, a.created_at
                {base} WHERE {wsql} ORDER BY a.id DESC LIMIT 50 OFFSET ?""",
            params + [pg["offset"]],
        ).fetchall()
        users = conn.execute("SELECT id, full_name FROM users ORDER BY full_name COLLATE NOCASE").fetchall()
        return render_template(
            "audit.html", rows=rows, pg=pg, users=users, total=total,
            filters={"q": q, "action": action, "entity": entity, "user_id": uid_filter or "",
                     "date_from": date_from or "", "date_to": date_to or ""},
        )

    # ========================================================================
    # PROFILE
    # ========================================================================
    @app.route("/profile")
    @login_required
    def profile():
        conn = db()
        user = D.get_user_by_id(conn, g.user["id"])
        code = None
        if not user["telegram_chat_id"]:
            code = D.ensure_link_code(conn, user["id"])
            conn.commit()
        return render_template("profile.html", user=user, link_code=code, bot_username=D.get_setting(conn, "bot_username", ""))

    @app.route("/profile/password", methods=["POST"])
    @login_required
    def profile_password():
        conn = db()
        user = D.get_user_by_id(conn, g.user["id"])
        if user["google_sub"]:
            abort(403)
        cur = request.form.get("current_password") or ""
        new = request.form.get("new_password") or ""
        confirm = request.form.get("confirm_password") or ""
        if not check_password_hash(user["password_hash"], cur):
            flash("كلمة المرور الحالية غير صحيحة.", "error")
        elif len(new) < 6:
            flash("كلمة المرور الجديدة يجب أن تكون 6 أحرف على الأقل.", "error")
        elif new != confirm:
            flash("تأكيد كلمة المرور غير مطابق.", "error")
        else:
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (generate_password_hash(new), user["id"]))
            conn.commit()
            audit_note(action="update", entity="user", entity_id=user["id"],
                       summary="تغيير كلمة المرور", details={"field": "password"})
            flash("تم تغيير كلمة المرور.", "success")
        return redirect(url_for("profile"))

    @app.route("/profile/telegram/refresh-code", methods=["POST"])
    @login_required
    def profile_refresh_code():
        conn = db()
        conn.execute("UPDATE users SET link_code = ?, telegram_chat_id = NULL WHERE id = ?", (D.new_link_code(), g.user["id"]))
        conn.commit()
        audit_note(action="update", entity="user", entity_id=g.user["id"],
                   summary="توليد كود ربط تليجرام جديد وإلغاء الربط السابق")
        flash("تم توليد كود ربط جديد وإلغاء الربط السابق.", "success")
        return redirect(url_for("profile"))

    @app.route("/profile/telegram/unlink", methods=["POST"])
    @login_required
    def profile_unlink():
        conn = db()
        conn.execute("UPDATE users SET telegram_chat_id = NULL WHERE id = ?", (g.user["id"],))
        conn.commit()
        audit_note(action="update", entity="user", entity_id=g.user["id"], summary="إلغاء ربط التليجرام")
        flash("تم إلغاء ربط التليجرام.", "info")
        return redirect(url_for("profile"))

    # ========================================================================
    # TELEGRAM WEBHOOK (hosted mode; authenticated by path secret + header)
    # ========================================================================
    @app.route("/telegram/webhook/<secret>", methods=["POST"])
    def telegram_webhook(secret):
        conn = db()
        token = (D.get_setting(conn, "telegram_bot_token", "") or "").strip()
        enabled = D.get_setting(conn, "telegram_enabled", "0") == "1"
        expected = (D.get_setting(conn, "telegram_webhook_secret", "") or "").strip()
        sent = (request.headers.get("X-Telegram-Bot-Api-Secret-Token") or "").strip()
        if (
            not token or not enabled or not expected
            or not hmac.compare_digest(str(secret), expected)
            or not hmac.compare_digest(sent, expected)
        ):
            return Response("forbidden", status=403, mimetype="text/plain")
        update = request.get_json(silent=True)
        if isinstance(update, dict):
            BOT.process_webhook_update(update)
        return Response("ok", mimetype="text/plain")

    # ========================================================================
    # HEALTH + ERRORS
    # ========================================================================
    @app.route("/healthz")
    def healthz():
        return "ok"

    @app.errorhandler(400)
    def err_400(e):
        return render_template("error.html", code=400, message=getattr(e, "description", "طلب غير صالح.")), 400

    @app.errorhandler(403)
    def err_403(e):
        return render_template("error.html", code=403, message="ليس لديك صلاحية للوصول إلى هذه الصفحة أو البيانات."), 403

    @app.errorhandler(404)
    def err_404(e):
        return render_template("error.html", code=404, message="الصفحة أو العنصر المطلوب غير موجود."), 404

    @app.errorhandler(413)
    def err_413(e):
        return render_template("error.html", code=413, message="الملف المرفوع أكبر من الحد المسموح (25 ميجابايت)."), 413

    @app.errorhandler(500)
    def err_500(e):
        return render_template("error.html", code=500, message="حدث خطأ غير متوقع في الخادم."), 500

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000, debug=False)
