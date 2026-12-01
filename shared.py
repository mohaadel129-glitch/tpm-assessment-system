"""وحدة مشتركة: إعدادات البيئة، الاتصال بقاعدة البيانات، تشفير كلمات المرور،
جلسات الدخول الموقّعة، ومخزّن صلاحيات FastAPI المشتركة بين كل وحدات التطبيق."""

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Dict, List, Optional

import psycopg2
from fastapi import Depends, Header, HTTPException

# مفاتيح الصلاحيات المتاحة لحسابات الأدمن الفرعية (المديرين العاديين)
# الأدمن المركزي (admin_settings) يملك كل الصلاحيات دائمًا تلقائيًا
ADMIN_PERMISSION_KEYS = [
    "resets", "gallery", "create", "manage", "users", "teams", "analytics", "skills",
    "suggestions", "appreciation", "backup", "content", "full_access",
]

BASE_DIR = Path(__file__).resolve().parent

# استدعاء المتغيرات البيئية
DATABASE_URL = os.getenv("DATABASE_URL", "")


def get_db():
    if DATABASE_URL:
        db_url = DATABASE_URL
        if "sslmode=" not in db_url:
            db_url += "?sslmode=require" if "?" not in db_url else "&sslmode=require"
        conn = psycopg2.connect(db_url, connect_timeout=10)
        return conn, True
    else:
        import sqlite3

        # وضع التجربة المحلية بدون PostgreSQL: ملف SQLite بجوار المشروع (يعمل على ويندوز ولينكس)
        sqlite_path = os.getenv("SQLITE_PATH") or str(BASE_DIR / "local_dev.db")
        return sqlite3.connect(sqlite_path), False


# ==================== تشفير كلمات المرور (بدون أي مكتبات خارجية) ====================
PBKDF2_ITERATIONS = 260000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ITERATIONS
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """يتحقق من كلمة المرور. يدعم كلمات المرور القديمة المخزّنة كنص صريح توافقًا رجعيًا
    (لضمان استمرار عمل تسجيل الدخول لكل المستخدمين الحاليين دون أي تعطيل)."""
    if not stored or password is None:
        return False
    if stored.startswith("pbkdf2_sha256$"):
        try:
            _, iterations, salt, hash_hex = stored.split("$")
            dk = hashlib.pbkdf2_hmac(
                "sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iterations)
            )
            return hmac.compare_digest(dk.hex(), hash_hex)
        except Exception:
            return False
    # توافق رجعي: كلمة مرور قديمة مخزّنة كنص صريح من قبل هذا التحديث
    return hmac.compare_digest(stored, password)


def is_hashed_password(stored: str) -> bool:
    return bool(stored) and stored.startswith("pbkdf2_sha256$")


# ==================== جلسات الدخول الموقّعة (بدون أي مكتبات خارجية) ====================
# ملحوظة هامة للنشر: الأفضل ضبط متغيّر بيئة SECRET_KEY ثابت وسرّي يدويًا على السيرفر.
# إن لم يكن مضبوطًا، نشتق مفتاحًا احتياطيًا مستقرًا من DATABASE_URL (ثابت بين كل تشغيل)
# بدلاً من توليد مفتاح عشوائي جديد في كل مرة، لتفادي إبطال كل جلسات الدخول عند أي
# إعادة تشغيل للسيرفر (وهو الخطأ الذي كان يظهر كـ "انتهت صلاحية الجلسة أو أنها غير صالحة").
SECRET_KEY = os.getenv("SECRET_KEY") or hashlib.sha256(
    (os.getenv("DATABASE_URL", "") or "tpm-assessment-system-default-seed-CHANGE-ME").encode("utf-8")
).hexdigest()
TOKEN_VALID_HOURS = 12


def create_token(payload: Dict[str, object]) -> str:
    data = dict(payload)
    data["exp"] = time.time() + TOKEN_VALID_HOURS * 3600
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("utf-8")
    sig = hmac.new(SECRET_KEY.encode("utf-8"), b64.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def decode_token(token: str) -> Dict[str, object]:
    try:
        b64, sig = token.split(".")
        expected_sig = hmac.new(
            SECRET_KEY.encode("utf-8"), b64.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            raise ValueError("invalid signature")
        data = json.loads(base64.urlsafe_b64decode(b64.encode("utf-8")))
        if data.get("exp", 0) < time.time():
            raise ValueError("expired")
        return data
    except Exception:
        raise HTTPException(
            status_code=401, detail="انتهت صلاحية الجلسة أو أنها غير صالحة، يرجى تسجيل الدخول مرة أخرى."
        )


async def get_current_user(authorization: Optional[str] = Header(None)) -> Dict[str, object]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="يلزم تسجيل الدخول أولاً.")
    payload = decode_token(authorization.split(" ", 1)[1])
    if payload.get("type") != "user":
        raise HTTPException(status_code=401, detail="جلسة غير صالحة.")
    return payload


async def get_current_admin(authorization: Optional[str] = Header(None)) -> Dict[str, object]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="يلزم تسجيل دخول الإدارة أولاً.")
    payload = decode_token(authorization.split(" ", 1)[1])
    if payload.get("type") not in ("admin", "super_admin"):
        raise HTTPException(status_code=401, detail="جلسة إدارة غير صالحة.")
    return payload


async def get_current_super_admin(
    admin: Dict[str, object] = Depends(get_current_admin)
) -> Dict[str, object]:
    if admin.get("type") == "super_admin":
        return admin
    # صلاحية "كل الصلاحيات" تمنح نفس إمكانيات الأدمن المركزي بالكامل، لو الأدمن المركزي منحها لشخص بعينه
    if "full_access" in (admin.get("permissions") or []):
        return admin
    raise HTTPException(
        status_code=403, detail="هذا الإجراء متاح للأدمن المركزي فقط."
    )


def require_permission(perm_key: str):
    async def _dep(admin: Dict[str, object] = Depends(get_current_admin)):
        if admin.get("type") == "super_admin":
            return admin
        perms = admin.get("permissions") or []
        if "full_access" in perms or perm_key in perms:
            return admin
        raise HTTPException(
            status_code=403, detail="ليس لديك صلاحية الوصول إلى هذا القسم."
        )
    return _dep


# ==================== الإشعارات الداخلية ====================

# خطاف إشعارات Push (يضبطه v5_routes عند الاستيراد) — اختياري ولا يؤثر فشله على الحفظ
PUSH_HOOK = None


def create_notification(c, is_pg: bool, sap_id: str, title: str, body: str = "", link_tab: str = "", event_key: str = ""):
    """يسجّل إشعارًا لمستخدم داخل المنصة. يُستدعى مع كيرسور مفتوح ضمن معاملة قائمة.
    event_key: مفتاح الحدث. لو مرّر، لا يُنشأ (ولا يُرسل Push) إلا مرة واحدة لكل (مستخدم + حدث) مهما تكرر الاستدعاء.
    يرجع True لو أُنشئ إشعار جديد، False لو كان مكررًا."""
    ph = "%s" if is_pg else "?"
    if event_key:
        try:
            c.execute(f"SELECT 1 FROM notifications WHERE sap_id = {ph} AND event_key = {ph}", (sap_id, event_key))
            if c.fetchone():
                return False
        except Exception:
            pass
    if event_key and is_pg:
        try:
            c.execute("SAVEPOINT notif_sp")
        except Exception:
            pass
    try:
        if event_key:
            c.execute(f"INSERT INTO notifications (sap_id, title, body, link_tab, event_key) VALUES ({ph}, {ph}, {ph}, {ph}, {ph})",
                      (sap_id, title, body, link_tab, event_key))
        else:
            c.execute(f"INSERT INTO notifications (sap_id, title, body, link_tab) VALUES ({ph}, {ph}, {ph}, {ph})",
                      (sap_id, title, body, link_tab))
    except Exception:
        if event_key:
            if is_pg:
                try:
                    c.execute("ROLLBACK TO SAVEPOINT notif_sp")
                except Exception:
                    pass
            return False  # سباق: نفس الحدث اتسجل للتو (فهرس فريد)
        raise
    if PUSH_HOOK is not None:
        try:
            if event_key:
                PUSH_HOOK(sap_id, title, body, link_tab, event_key)
            else:
                PUSH_HOOK(sap_id, title, body, link_tab)
        except Exception:
            pass
    return True


def notify_all_users(c, is_pg: bool, title: str, body: str = "", link_tab: str = "", event_key: str = "") -> int:
    """إشعار لكل الأفراد (مرة واحدة لكل فرد لكل event_key)."""
    c.execute("SELECT sap_id FROM users")
    n = 0
    for (sap,) in c.fetchall():
        if create_notification(c, is_pg, str(sap), title, body, link_tab, event_key):
            n += 1
    return n


def notify_all_admins(c, is_pg: bool, title: str, body: str = "", link_tab: str = ""):
    """يوصل إشعارًا لكل حسابات الإدارة (المركزي + المديرين الفرعيين)."""
    saps = []
    try:
        c.execute("SELECT sap_id FROM admin_settings WHERE id = 1")
        row = c.fetchone()
        if row:
            saps.append(row[0])
    except Exception:
        pass
    try:
        c.execute("SELECT sap_id FROM admins")
        saps += [r[0] for r in c.fetchall()]
    except Exception:
        pass
    for sap in set(saps):
        create_notification(c, is_pg, sap, title, body, link_tab)


def ensure_column(c, is_pg: bool, table: str, column: str, ddl_type: str):
    """يضيف عمودًا فقط لو غير موجود، بدون ALTER (وبالتالي بدون قفل حصري) لو العمود موجود فعلًا."""
    if is_pg:
        c.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name = %s AND column_name = %s AND table_schema = current_schema()",
            (table, column),
        )
        if c.fetchone():
            return
        c.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {ddl_type}")
    else:
        c.execute(f"PRAGMA table_info({table})")
        if column not in {r[1] for r in c.fetchall()}:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


# ==================== توقيت القاهرة ====================
from datetime import datetime as _dt, timedelta as _td, timezone as _tz, date as _date

try:
    from zoneinfo import ZoneInfo as _ZI
    _CAIRO = _ZI("Africa/Cairo")
except Exception:  # لو قاعدة المناطق الزمنية غير متاحة: UTC+2
    _CAIRO = _tz(_td(hours=2))


def cairo_now() -> _dt:
    return _dt.now(_CAIRO)


def cairo_today() -> _date:
    return cairo_now().date()
