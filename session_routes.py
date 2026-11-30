"""جلسة دخول طويلة الأمد (تذكرني) بكوكي httpOnly.

- الكوكي يحمل رمزًا عشوائيًا مبهمًا فقط (لا يقرؤه JavaScript). في قاعدة البيانات نخزّن بصمته (SHA-256) لا الرمز نفسه.
- كل جلسة مربوطة ببصمة كلمة المرور الحالية للحساب: أي تغيير/استعادة لكلمة المرور يُبطل كل الجلسات تلقائيًا.
- الجلسة تتجدد تلقائيًا (انزلاقية) 60 يومًا من آخر استخدام، والخروج الصريح يلغيها ويمسح الكوكي.
- /api/auth/session يُرجع نفس بيانات الدخول مع توكن وصول جديد (12 ساعة) عند الحاجة.
"""

import hashlib
import json
import secrets
from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException, Request, Response

from shared import create_token, ensure_column, get_db

router = APIRouter()

COOKIE_NAME = "tpm_rt"
SESSION_DAYS = 60
SHORT_HOURS = 12
COOKIE_PATH = "/api/auth"


def _ph(is_pg: bool) -> str:
    return "%s" if is_pg else "?"


def _now() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _fp(password_hash: str) -> str:
    return hashlib.sha256(("tpm-pw:" + (password_hash or "")).encode("utf-8")).hexdigest()[:24]


def init_session_tables(c, is_pg: bool):
    c.execute(
        """CREATE TABLE IF NOT EXISTS auth_sessions (
            token_hash TEXT PRIMARY KEY,
            account_type TEXT NOT NULL,
            sap_id TEXT NOT NULL,
            pw_fp TEXT,
            created_at TEXT,
            last_used_at TEXT,
            expires_at TEXT,
            user_agent TEXT
        )"""
    )
    ensure_column(c, is_pg, "auth_sessions", "remember", "INTEGER DEFAULT 1")


def _password_row(c, is_pg, account_type, sap_id):
    ph = _ph(is_pg)
    if account_type == "super_admin":
        c.execute(f"SELECT password FROM admin_settings WHERE id = 1 AND sap_id = {ph}", (sap_id,))
    elif account_type == "admin":
        c.execute(f"SELECT password FROM admins WHERE sap_id = {ph}", (sap_id,))
    else:
        c.execute(f"SELECT password FROM users WHERE sap_id = {ph}", (sap_id,))
    return c.fetchone()


def _secure(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    return proto == "https"


def _set_cookie(response: Response, request: Request, raw: str, remember: bool = True):
    # تذكرني: كوكي 60 يوم. بدونها: كوكي جلسة يُمسح بقفل المتصفح (والسيرفر يحدّها بـ 12 ساعة من آخر استخدام)
    response.set_cookie(
        COOKIE_NAME, raw, max_age=(SESSION_DAYS * 86400) if remember else None, path=COOKIE_PATH,
        httponly=True, secure=_secure(request), samesite="lax",
    )


def issue_session(request: Request, response: Response, account_type: str, sap_id: str, remember: bool = False):
    """يُستدعى بعد تسجيل دخول ناجح. لا يرفع استثناء أبدًا حتى لا يعطل الدخول."""
    try:
        conn, is_pg = get_db()
        try:
            c = conn.cursor()
            ph = _ph(is_pg)
            row = _password_row(c, is_pg, account_type, sap_id)
            if not row:
                return
            raw = secrets.token_urlsafe(32)
            life = timedelta(days=SESSION_DAYS) if remember else timedelta(hours=SHORT_HOURS)
            exp = (datetime.utcnow() + life).strftime("%Y-%m-%d %H:%M:%S")
            c.execute(
                f"INSERT INTO auth_sessions (token_hash, account_type, sap_id, pw_fp, created_at, last_used_at, expires_at, user_agent, remember) "
                f"VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph})",
                (_hash(raw), account_type, str(sap_id), _fp(row[0]), _now(), _now(), exp,
                 (request.headers.get("user-agent") or "")[:200], 1 if remember else 0),
            )
            # تنظيف الجلسات المنتهية
            c.execute(f"DELETE FROM auth_sessions WHERE expires_at < {ph}", (_now(),))
            conn.commit()
        finally:
            conn.close()
        _set_cookie(response, request, raw, remember)
    except Exception as e:
        print(f"issue_session error: {e}")


def _clear_cookie(response: Response):
    response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH)


@router.post("/api/auth/session")
async def restore_session(request: Request, response: Response):
    raw = request.cookies.get(COOKIE_NAME)
    if not raw:
        raise HTTPException(status_code=401, detail="لا توجد جلسة محفوظة.")
    th = _hash(raw)
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        ph = _ph(is_pg)
        c.execute(
            f"SELECT account_type, sap_id, pw_fp, expires_at, last_used_at, remember FROM auth_sessions WHERE token_hash = {ph}",
            (th,),
        )
        s = c.fetchone()
        if not s or s[3] < _now():
            if s:
                c.execute(f"DELETE FROM auth_sessions WHERE token_hash = {ph}", (th,))
                conn.commit()
            _clear_cookie(response)
            raise HTTPException(status_code=401, detail="انتهت الجلسة المحفوظة.")
        atype, sap = s[0], str(s[1])
        pw = _password_row(c, is_pg, atype, sap)
        if not pw or _fp(pw[0]) != s[2]:
            # الحساب اتحذف أو كلمة المرور اتغيرت: إبطال الجلسة
            c.execute(f"DELETE FROM auth_sessions WHERE token_hash = {ph}", (th,))
            conn.commit()
            _clear_cookie(response)
            raise HTTPException(status_code=401, detail="تم تغيير بيانات الحساب، سجّل الدخول مرة أخرى.")

        if atype == "super_admin":
            from shared import ADMIN_PERMISSION_KEYS
            c.execute("SELECT sap_id, name, email FROM admin_settings WHERE id = 1")
            r = c.fetchone()
            body = {"status": "success", "role": "super_admin", "name": r[1], "email": r[2], "sap_id": r[0],
                    "permissions": ADMIN_PERMISSION_KEYS,
                    "token": create_token({"type": "super_admin", "sap_id": r[0], "permissions": ADMIN_PERMISSION_KEYS})}
        elif atype == "admin":
            c.execute(f"SELECT sap_id, name, email, permissions FROM admins WHERE sap_id = {ph}", (sap,))
            r = c.fetchone()
            try:
                perms = json.loads(r[3]) if r[3] else []
            except Exception:
                perms = []
            body = {"status": "success", "role": "admin", "name": r[1], "email": r[2], "sap_id": r[0],
                    "permissions": perms,
                    "token": create_token({"type": "admin", "sap_id": r[0], "permissions": perms})}
        else:
            c.execute(f"SELECT sap_id, name, role, department FROM users WHERE sap_id = {ph}", (sap,))
            r = c.fetchone()
            c.execute(
                f"SELECT t.name FROM user_teams ut JOIN teams t ON ut.team_id = t.id WHERE ut.sap_id = {ph}", (sap,)
            )
            teams = [x[0] for x in c.fetchall()]
            body = {"status": "success", "sap_id": r[0], "name": r[1], "role": r[2], "department": r[3],
                    "teams": teams, "token": create_token({"type": "user", "sap_id": r[0]})}

        # تجديد انزلاقي: تذكرني = مرة في اليوم على الأكثر لمدة 60 يوم، بدونها = كل 5 دقائق لمدة 12 ساعة
        remember = s[5] is None or int(s[5]) == 1
        gap = timedelta(days=1) if remember else timedelta(minutes=5)
        life = timedelta(days=SESSION_DAYS) if remember else timedelta(hours=SHORT_HOURS)
        if not s[4] or s[4] < (datetime.utcnow() - gap).strftime("%Y-%m-%d %H:%M:%S"):
            exp = (datetime.utcnow() + life).strftime("%Y-%m-%d %H:%M:%S")
            c.execute(
                f"UPDATE auth_sessions SET last_used_at = {ph}, expires_at = {ph} WHERE token_hash = {ph}",
                (_now(), exp, th),
            )
            conn.commit()
            _set_cookie(response, request, raw, remember)
        body["account_type"] = atype
        return body
    finally:
        conn.close()


@router.post("/api/auth/logout")
async def logout_session(request: Request, response: Response):
    raw = request.cookies.get(COOKIE_NAME)
    if raw:
        conn, is_pg = get_db()
        try:
            c = conn.cursor()
            c.execute(f"DELETE FROM auth_sessions WHERE token_hash = {_ph(is_pg)}", (_hash(raw),))
            conn.commit()
        finally:
            conn.close()
    _clear_cookie(response)
    return {"status": "success"}
