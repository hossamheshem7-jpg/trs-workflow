# -*- coding: utf-8 -*-
"""Database helpers, schema, seed data and shared labels for TRS Workflow."""
import os
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path

from werkzeug.security import generate_password_hash

BASE_DIR = Path(__file__).resolve().parent
_DIGITS_MAP = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
# Data directory can be redirected (e.g. a persistent disk on a hosting platform)
# via the TRS_DATA_DIR environment variable; defaults to ./data next to the code.
_env_data_dir = (os.environ.get("TRS_DATA_DIR") or "").strip()
if _env_data_dir:
    DATA_DIR = Path(_env_data_dir).expanduser()
    if not DATA_DIR.is_absolute():
        DATA_DIR = (BASE_DIR / DATA_DIR).resolve()
else:
    DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "equipment.db"
IMPORT_DIR = DATA_DIR / "imports"
SOURCE_DIR = DATA_DIR / "source"
SOURCE_XLSX = SOURCE_DIR / "TRS - Equipment Asset list - Cleared (1) - Copy.xlsx"
# Bundled copy of the source workbook (tracked in git) used to seed a brand-new
# empty database on a fresh deployment when data/source/*.xlsx is not present.
SEED_XLSX = BASE_DIR / "seed" / "equipment_seed.xlsx"
SECRET_PATH = DATA_DIR / "secret.key"


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str():
    return datetime.now().strftime("%Y-%m-%d")


STATUS_LABELS = {
    "located": "مسكّن",
    "unassigned": "غير مسكّن",
    "under_maintenance": "تحت الصيانة",
    "idle": "متوقف",
    "in_transit": "تحت النقل",
    "out_of_service": "خارج الخدمة",
    "needs_inspection": "يحتاج فحص",
}
STATUS_CLASSES = {
    "located": "ok",
    "unassigned": "muted",
    "under_maintenance": "warn",
    "idle": "neutral",
    "in_transit": "info",
    "out_of_service": "danger",
    "needs_inspection": "orange",
}

MTYPE_LABELS = {
    "preventive": "وقائية",
    "corrective": "طارئة / علاجية",
    "major": "كبرى",
    "inspection": "فحص / اختبار",
}
MSTATUS_LABELS = {
    "open": "مفتوحة",
    "in_progress": "جاري التنفيذ",
    "done": "منتهية",
    "cancelled": "ملغاة",
}
MSTATUS_CLASSES = {
    "open": "danger",
    "in_progress": "warn",
    "done": "ok",
    "cancelled": "muted",
}
PRIORITY_LABELS = {
    "low": "منخفضة",
    "normal": "عادية",
    "high": "عالية",
    "urgent": "عاجلة",
}
PRIORITY_CLASSES = {
    "low": "muted",
    "normal": "info",
    "high": "warn",
    "urgent": "danger",
}
ACCEPTANCE_LABELS = {
    "accepted": "Accepted",
    "not_accepted": "Not Accepted",
}
# QHSEF 074 form fields added after the original schema; init_db() adds any
# missing ones to existing databases with ALTER TABLE.
MAINTENANCE_FORM_COLUMNS = [
    ("charge_to", "TEXT"),
    ("unit_name", "TEXT"),
    ("unit_no", "TEXT"),
    ("hours_km", "TEXT"),
    ("location_text", "TEXT"),
    ("ordered_by", "TEXT"),
    ("approved_by", "TEXT"),
    ("inspection_result", "TEXT"),
    ("work_done", "TEXT"),
    ("material_req", "TEXT"),
    ("work_completed_by", "TEXT"),
    ("acceptance", "TEXT"),
    ("ncr_no", "TEXT"),
    ("checked_by", "TEXT"),
    ("check_date", "TEXT"),
]
ROLE_LABELS = {
    "admin": "مدير العمليات والصيانة",
    "yard_manager": "مدير يارد",
}
# Actions/entities used by the audit log (see log_audit()).
AUDIT_ACTION_LABELS = {
    "login": "تسجيل دخول",
    "login_failed": "محاولة دخول فاشلة",
    "logout": "تسجيل خروج",
    "create": "إضافة",
    "update": "تعديل",
    "delete": "حذف",
    "status": "تغيير حالة",
    "move": "نقل موقع",
    "import": "استيراد",
    "link": "ربط حساب",
    "settings": "تعديل إعدادات",
    "bulk": "تعديل كمية",
}
AUDIT_ENTITY_LABELS = {
    "equipment": "معدة",
    "maintenance": "صيانة",
    "site": "موقع",
    "movement": "حركة",
    "bulk_item": "صنف مجمع",
    "user": "مستخدم",
    "owner": "أونر",
    "yard": "يارد",
    "category": "تصنيف",
    "settings": "إعدادات",
    "auth": "دخول",
    "import": "استيراد",
}
SITE_TYPE_LABELS = {
    "rig": "بريمة (Rig)",
    "yard": "داخل اليارد (Yard)",
    "warehouse": "مخزن / موقع مساعد",
    "other": "موقع آخر",
}
SOURCE_LABELS = {
    "manual": "يدوي",
    "import": "استيراد Excel",
    "bot": "تليجرام",
}


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS owners (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    name_en TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS yards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    code TEXT UNIQUE COLLATE NOCASE,
    owner_id INTEGER REFERENCES owners(id) ON DELETE SET NULL,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS sites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL COLLATE NOCASE,
    name TEXT NOT NULL,
    yard_id INTEGER NOT NULL REFERENCES yards(id) ON DELETE CASCADE,
    owner_id INTEGER REFERENCES owners(id) ON DELETE SET NULL,
    site_type TEXT NOT NULL DEFAULT 'rig',
    active INTEGER NOT NULL DEFAULT 1,
    notes TEXT,
    created_at TEXT,
    updated_at TEXT,
    UNIQUE (yard_id, code)
);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name_ar TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS equipment (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    serial_no TEXT NOT NULL,
    serial_key TEXT NOT NULL UNIQUE,
    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    description TEXT,
    size TEXT,
    model_type TEXT,
    capacity TEXT,
    brand TEXT,
    dimensions TEXT,
    engine_type TEXT,
    starter_type TEXT,
    safety_door TEXT,
    remarks TEXT,
    inspection_date TEXT,
    due_date TEXT,
    inspection_category TEXT,
    status TEXT NOT NULL DEFAULT 'unassigned',
    current_site_id INTEGER REFERENCES sites(id) ON DELETE SET NULL,
    needs_review INTEGER NOT NULL DEFAULT 0,
    review_note TEXT,
    notes TEXT,
    extra_json TEXT,
    source_sheet TEXT,
    source_row INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_equipment_site ON equipment(current_site_id);
CREATE INDEX IF NOT EXISTS idx_equipment_category ON equipment(category_id);
CREATE INDEX IF NOT EXISTS idx_equipment_status ON equipment(status);

CREATE TABLE IF NOT EXISTS maintenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    equipment_id INTEGER NOT NULL REFERENCES equipment(id) ON DELETE CASCADE,
    site_id INTEGER REFERENCES sites(id) ON DELETE SET NULL,
    mtype TEXT NOT NULL DEFAULT 'corrective',
    title TEXT NOT NULL,
    description TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    priority TEXT NOT NULL DEFAULT 'normal',
    reported_at TEXT,
    started_at TEXT,
    completed_at TEXT,
    cost REAL NOT NULL DEFAULT 0,
    parts TEXT,
    vendor TEXT,
    notes TEXT,
    charge_to TEXT,
    unit_name TEXT,
    unit_no TEXT,
    hours_km TEXT,
    location_text TEXT,
    ordered_by TEXT,
    approved_by TEXT,
    inspection_result TEXT,
    work_done TEXT,
    material_req TEXT,
    work_completed_by TEXT,
    acceptance TEXT,
    ncr_no TEXT,
    checked_by TEXT,
    check_date TEXT,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_maintenance_eq ON maintenance(equipment_id);
CREATE INDEX IF NOT EXISTS idx_maintenance_status ON maintenance(status);

CREATE TABLE IF NOT EXISTS movements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    equipment_id INTEGER NOT NULL REFERENCES equipment(id) ON DELETE CASCADE,
    from_site_id INTEGER REFERENCES sites(id) ON DELETE SET NULL,
    to_site_id INTEGER REFERENCES sites(id) ON DELETE SET NULL,
    from_text TEXT,
    to_text TEXT,
    moved_at TEXT,
    reason TEXT,
    source TEXT NOT NULL DEFAULT 'manual',
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_movements_eq ON movements(equipment_id);

CREATE TABLE IF NOT EXISTS bulk_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    description TEXT,
    size TEXT,
    quantity REAL NOT NULL DEFAULT 0,
    site_id INTEGER REFERENCES sites(id) ON DELETE SET NULL,
    yard_id INTEGER REFERENCES yards(id) ON DELETE SET NULL,
    notes TEXT,
    source TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    full_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'yard_manager',
    yard_id INTEGER REFERENCES yards(id) ON DELETE SET NULL,
    telegram_chat_id TEXT,
    link_code TEXT,
    email TEXT,
    google_sub TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT,
    last_login TEXT
);

CREATE TABLE IF NOT EXISTS import_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT,
    imported_at TEXT,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    summary_json TEXT,
    report_json TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    username TEXT,
    full_name TEXT,
    action TEXT NOT NULL,
    entity TEXT,
    entity_id INTEGER,
    summary TEXT,
    details TEXT,
    ip TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at);
CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log(entity, entity_id);
CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(user_id);
"""


def get_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(DATA_DIR, 0o700)
    except OSError:
        pass
    conn = sqlite3.connect(str(DB_PATH), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def load_secret():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if SECRET_PATH.exists():
        key = SECRET_PATH.read_text(encoding="utf-8").strip()
        if key:
            try:
                os.chmod(SECRET_PATH, 0o600)
            except OSError:
                pass
            return key
    key = secrets.token_hex(32)
    SECRET_PATH.write_text(key, encoding="utf-8")
    try:
        os.chmod(SECRET_PATH, 0o600)
    except OSError:
        pass
    return key


def get_setting(conn, key, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None or row["value"] is None:
        return default
    return row["value"]


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def migrate_db(conn):
    """Additive, idempotent migrations for databases created by older versions."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(maintenance)")}
    for name, decl in MAINTENANCE_FORM_COLUMNS:
        if name not in cols:
            conn.execute(f"ALTER TABLE maintenance ADD COLUMN {name} {decl}")
    ucols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
    for name, decl in [("email", "TEXT"), ("google_sub", "TEXT")]:
        if name not in ucols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {name} {decl}")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email COLLATE NOCASE) "
        "WHERE email IS NOT NULL AND email <> ''"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_google_sub ON users(google_sub) "
        "WHERE google_sub IS NOT NULL AND google_sub <> ''"
    )
    conn.commit()


def normalize_email(value):
    return (value or "").strip().lower()


def log_audit(conn, user, action, entity=None, entity_id=None, summary="", details=None, ip=None):
    """Record who did what. `user` is a users row/dict (or None for anonymous)."""
    import json

    uid = uname = fname = None
    if user is not None:
        try:
            uid = user["id"]
        except (KeyError, IndexError, TypeError):
            uid = None
        # Usernames are deliberately never stored in the audit log (credential hiding).
        uname = None
        try:
            fname = user["full_name"]
        except (KeyError, IndexError, TypeError):
            fname = None
    det = None
    if details:
        det = json.dumps(details, ensure_ascii=False, default=str)
    try:
        conn.execute(
            "INSERT INTO audit_log(user_id, username, full_name, action, entity, entity_id, summary, details, ip, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uid, uname, fname, action, entity, entity_id, (summary or "")[:500], det, ip, now_str()),
        )
        conn.commit()
    except sqlite3.Error as exc:  # auditing must never break the main action
        print("[TRS] audit log failed:", exc, flush=True)


def last_audit(conn, entity, entity_id):
    try:
        return conn.execute(
            "SELECT * FROM audit_log WHERE entity = ? AND entity_id = ? ORDER BY id DESC LIMIT 1",
            (entity, entity_id),
        ).fetchone()
    except sqlite3.Error:
        return None


def get_user_by_email(conn, email):
    email = normalize_email(email)
    if not email:
        return None
    return conn.execute(
        "SELECT * FROM users WHERE email IS NOT NULL AND lower(email) = ?", (email,)
    ).fetchone()


def get_user_by_google_sub(conn, sub):
    if not sub:
        return None
    return conn.execute("SELECT * FROM users WHERE google_sub = ?", (sub,)).fetchone()


def new_link_code():
    return f"{secrets.randbelow(1000000):06d}"


def init_db():
    """Create schema/seed data. Safe to call repeatedly."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    SOURCE_DIR.mkdir(parents=True, exist_ok=True)
    conn = get_db()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        migrate_db(conn)

        # settings
        if get_setting(conn, "org_name") is None:
            set_setting(conn, "org_name", "TRS – إدارة المعدات والصيانات")
        if get_setting(conn, "telegram_enabled") is None:
            set_setting(conn, "telegram_enabled", "0")
        if get_setting(conn, "telegram_bot_token") is None:
            set_setting(conn, "telegram_bot_token", "")
        if get_setting(conn, "google_enabled") is None:
            set_setting(conn, "google_enabled", "0")
        if get_setting(conn, "google_client_id") is None:
            set_setting(conn, "google_client_id", "")
        if get_setting(conn, "google_client_secret") is None:
            set_setting(conn, "google_client_secret", "")
        if get_setting(conn, "google_allowed_domains") is None:
            set_setting(conn, "google_allowed_domains", "gmail.com")

        # owners
        if conn.execute("SELECT COUNT(*) AS c FROM owners").fetchone()["c"] == 0:
            conn.executemany(
                "INSERT INTO owners(name, name_en) VALUES(?, ?)",
                [
                    ("نوربيتكو", "Norpetco"),
                    ("أبو سنان", "Abu Sannan"),
                    ("بتروبيل", "Petrobil"),
                    ("الشركة العامة راس غارب", "Ras Gharib General Company"),
                ],
            )

        # yards
        if conn.execute("SELECT COUNT(*) AS c FROM yards").fetchone()["c"] == 0:
            owners = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM owners")}
            conn.executemany(
                "INSERT INTO yards(name, code, owner_id, notes) VALUES(?, ?, ?, ?)",
                [
                    (
                        "يارد القاهرة",
                        "Cairo",
                        None,
                        "يخدم كل مواقع الشركة واليارادات المساعدة + نوربيتكو + أبو سنان، ويتولى الصيانات الكبرى بين المواقع.",
                    ),
                    (
                        "يارد أبورديس",
                        "Abu Rudies",
                        owners.get("بتروبيل"),
                        "يخدم مواقع أونر بتروبيل.",
                    ),
                    (
                        "يارد غارب",
                        "Ghareb",
                        owners.get("الشركة العامة راس غارب"),
                        "يعمل على مواقع الشركة العامة راس غارب.",
                    ),
                ],
            )

        # default admin
        if conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"] == 0:
            pwd = (os.environ.get("TRS_ADMIN_PASSWORD") or "").strip()
            generated = False
            if not pwd:
                if (os.environ.get("TRS_BOT_MODE") or "poll").strip().lower() == "webhook":
                    # Never seed a known default password on a public deployment
                    pwd = secrets.token_urlsafe(12)
                    generated = True
                else:
                    pwd = "admin123"
            conn.execute(
                "INSERT INTO users(username, password_hash, full_name, role, active, link_code, created_at) "
                "VALUES(?, ?, ?, 'admin', 1, ?, ?)",
                ("admin", generate_password_hash(pwd), "مدير العمليات والصيانة", new_link_code(), now_str()),
            )
            if generated:
                print("[TRS] Generated initial admin password (save it now):", pwd, flush=True)
        conn.commit()
    finally:
        conn.close()


def ensure_link_code(conn, user_id):
    row = conn.execute("SELECT link_code FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is not None and (not row["link_code"]):
        code = new_link_code()
        conn.execute("UPDATE users SET link_code = ? WHERE id = ?", (code, user_id))
        conn.commit()
        return code
    return row["link_code"] if row else None


def get_user_by_id(conn, user_id):
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def normalize_serial(value):
    return "".join(str(value).translate(_DIGITS_MAP).split()).upper()


def site_label(conn, site_id):
    if not site_id:
        return None
    row = conn.execute(
        "SELECT s.code, s.name, y.name AS yard_name FROM sites s JOIN yards y ON y.id = s.yard_id WHERE s.id = ?",
        (site_id,),
    ).fetchone()
    if not row:
        return None
    return f"{row['yard_name']} / {row['code']}"


def effective_owner_id(conn, site):
    """Owner of site or fallback to yard owner."""
    if site is None:
        return None
    if site["owner_id"] is not None:
        return site["owner_id"]
    row = conn.execute("SELECT owner_id FROM yards WHERE id = ?", (site["yard_id"],)).fetchone()
    return row["owner_id"] if row else None
