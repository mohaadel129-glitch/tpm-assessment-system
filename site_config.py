"""إعدادات هوية المنصة (أسماء المنصة والمصنع والشركة) — قابلة للتخصيص لكل نشر.

ترتيب الأولوية لكل قيمة:
1) جدول site_settings في قاعدة البيانات (تكتبه صفحة الإعداد الأول /setup)
2) متغيرات البيئة SITE_* على السيرفر
3) القيم الافتراضية الحالية — بحيث لا يتغيّر أي شيء في النشر القائم ما لم تُضبط قيم جديدة

توقيع المصمم «إعداد وتصميم: م. محمد عادل» ثابت في كل النسخ بقرار من المالك —
غير قابل للتخصيص ولا يمر من هذه الوحدة.
"""

import os
import threading
import time
from typing import Dict

from shared import get_db

DEFAULTS = {
    "platform_name": "إتقان",
    "platform_suffix": "TPM Hub",
    "factory_name": "مصنع فوم بنها",
    "company_name": "شركة العربي المتحدة للاستثمار الصناعي والتجاري",
    "company_short": "شركة العربي المتحدة",
}

ENV_MAP = {
    "platform_name": "SITE_PLATFORM_NAME",
    "platform_suffix": "SITE_PLATFORM_SUFFIX",
    "factory_name": "SITE_FACTORY_NAME",
    "company_name": "SITE_COMPANY_NAME",
    "company_short": "SITE_COMPANY_SHORT",
}

# توقيع المصمم — ثابت بقرار المالك، لا يُقرأ من قاعدة ولا من بيئة
DESIGNER_CREDIT = "إعداد وتصميم: م. محمد عادل"

_CACHE_TTL = 300  # 5 دقائق
_lock = threading.Lock()
_cache_values: Dict[str, str] = {}
_cache_at = 0.0
_pending_cache_at = 0.0
_pending_cache_val = False
_PENDING_TTL = 60


def _ph(is_pg: bool) -> str:
    return "%s" if is_pg else "?"


def wizard_enabled() -> bool:
    """معالج الإعداد الأول مفعّل افتراضيًا؛ SETUP_WIZARD=0 يرجّع سلوك الباسورد المؤقت القديم."""
    return os.getenv("SETUP_WIZARD", "1").strip() != "0"


def ensure_table(c, is_pg: bool) -> None:
    """يُستدعى من init_db_tables فقط — لا يُنادى في مسار الطلبات."""
    c.execute("""CREATE TABLE IF NOT EXISTS site_settings (
        key TEXT PRIMARY KEY, value TEXT DEFAULT ''
    )""")


def _db_values() -> Dict[str, str]:
    try:
        conn, is_pg = get_db()
        try:
            c = conn.cursor()
            c.execute("SELECT key, value FROM site_settings")
            return {k: v for k, v in c.fetchall() if v}
        finally:
            conn.close()
    except Exception:
        return {}


def get_all() -> Dict[str, str]:
    """يرجّع كل قيم الهوية بعد تطبيق ترتيب الأولوية (مع كاش 5 دقائق)."""
    global _cache_values, _cache_at
    now = time.time()
    with _lock:
        if _cache_values and now - _cache_at < _CACHE_TTL:
            return dict(_cache_values)
    values = {}
    db = _db_values()
    for key, default in DEFAULTS.items():
        values[key] = db.get(key) or os.getenv(ENV_MAP[key], "").strip() or default
    with _lock:
        _cache_values = values
        _cache_at = now
    return dict(values)


def get(key: str) -> str:
    return get_all().get(key, DEFAULTS.get(key, ""))


def platform_full(ar_paren: bool = True) -> str:
    """اسم المنصة كاملًا: «إتقان (TPM Hub)» أو «إتقان — TPM Hub»."""
    s = get_all()
    name, suffix = s["platform_name"], s["platform_suffix"]
    if not suffix:
        return name
    return f"{name} ({suffix})" if ar_paren else f"{name} — {suffix}"


def invalidate() -> None:
    global _cache_at, _pending_cache_at
    with _lock:
        _cache_at = 0.0
        _pending_cache_at = 0.0


def save(values: Dict[str, str]) -> None:
    """يحفظ قيمًا في site_settings (تتجاوز متغيرات البيئة والافتراضيات)."""
    clean = {k: (v or "").strip() for k, v in values.items()
             if k in DEFAULTS and (v or "").strip()}
    if not clean:
        return
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        if is_pg:
            for k, v in clean.items():
                c.execute(
                    "INSERT INTO site_settings (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = %s",
                    (k, v, v),
                )
        else:
            for k, v in clean.items():
                c.execute(
                    "INSERT OR REPLACE INTO site_settings (key, value) VALUES (?, ?)",
                    (k, v),
                )
        conn.commit()
    finally:
        conn.close()
    invalidate()


def setup_pending() -> bool:
    """True لو المنصة لم تُعدّ بعد (لا يوجد حساب مدير مركزي) — تظهر صفحة /setup.
    مع كاش دقيقة واحدة حتى لا يضغط على القاعدة مع كل زيارة للصفحة الرئيسية."""
    global _pending_cache_at, _pending_cache_val
    now = time.time()
    with _lock:
        if _pending_cache_at and now - _pending_cache_at < _PENDING_TTL:
            return _pending_cache_val
    pending = False
    try:
        conn, is_pg = get_db()
        try:
            c = conn.cursor()
            c.execute("SELECT COUNT(*) FROM admin_settings WHERE id = 1")
            pending = c.fetchone()[0] == 0
        finally:
            conn.close()
    except Exception:
        pending = False
    with _lock:
        _pending_cache_at = now
        _pending_cache_val = pending
    return pending
