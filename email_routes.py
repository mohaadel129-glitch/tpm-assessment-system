"""وحدة الإيميل: ربط إيميل بكل مستخدم مع تأكيده، و«نسيت كلمة المرور» برابط على الإيميل.

الإرسال يتم عبر SMTP (مثلاً Gmail بكلمة مرور تطبيق) أو عبر Resend، حسب متغيّرات البيئة:
  SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASSWORD / EMAIL_FROM   (الأولوية لو SMTP_HOST مضبوط)
  RESEND_API_KEY / EMAIL_FROM                                       (بديل)
  APP_BASE_URL  (اختياري، مثل https://tpm-assessment-system.vercel.app)
أي مفتاح أو كلمة مرور تُقرأ من متغيّرات البيئة فقط ولا تُكتب في الكود.
"""

import hashlib
import json
import os
import re
import secrets
import smtplib
import urllib.request
from datetime import datetime, timedelta
from email.message import EmailMessage
from html import escape
from typing import Dict, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from shared import create_notification, get_current_user, get_db, hash_password

router = APIRouter()

VERIFY_HOURS = 24
RESET_MINUTES = 60
RESEND_COOLDOWN_SECONDS = 60
MIN_PASSWORD_LEN = 6
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _ph(is_pg: bool) -> str:
    return "%s" if is_pg else "?"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.utcnow()


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _parse(s) -> datetime:
    if isinstance(s, datetime):
        return s
    return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S")


# ==================== تهيئة الجداول ====================

def init_email_tables(c, is_pg: bool, id_type: str, ts_default: str):
    """تُستدعى من init_db_tables في app.py. تضيف أعمدة الإيميل للمستخدمين بدون لمس أي بيانات قائمة."""
    if is_pg:
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS email TEXT DEFAULT ''")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified INTEGER DEFAULT 0")
    else:
        c.execute("PRAGMA table_info(users)")
        cols = {r[1] for r in c.fetchall()}
        if "email" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN email TEXT DEFAULT ''")
        if "email_verified" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN email_verified INTEGER DEFAULT 0")

    c.execute(f"""CREATE TABLE IF NOT EXISTS email_tokens (
        id {id_type},
        sap_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        token_hash TEXT NOT NULL,
        email TEXT DEFAULT '',
        expires_at TEXT NOT NULL,
        used INTEGER DEFAULT 0,
        created_at TEXT NOT NULL
    )""")


# ==================== الإرسال ====================

def email_configured() -> bool:
    return bool(os.getenv("SMTP_HOST") or os.getenv("RESEND_API_KEY"))


def send_email(to: str, subject: str, html: str, text: str) -> bool:
    """يرسل رسالة. يرجّع True عند النجاح، False لو الخدمة غير مضبوطة أو فشل الإرسال."""
    sender = os.getenv("EMAIL_FROM") or os.getenv("SMTP_USER") or ""
    try:
        if os.getenv("SMTP_HOST"):
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = sender
            msg["To"] = to
            msg.set_content(text)
            msg.add_alternative(html, subtype="html")
            host = os.getenv("SMTP_HOST")
            port = int(os.getenv("SMTP_PORT") or 587)
            if port == 465:
                srv = smtplib.SMTP_SSL(host, port, timeout=15)
            else:
                srv = smtplib.SMTP(host, port, timeout=15)
                srv.starttls()
            try:
                srv.login(os.getenv("SMTP_USER", ""), os.getenv("SMTP_PASSWORD", ""))
                srv.send_message(msg)
            finally:
                try:
                    srv.quit()
                except Exception:
                    pass
            return True
        key = os.getenv("RESEND_API_KEY")
        if key:
            body = json.dumps(
                {"from": sender, "to": [to], "subject": subject, "html": html, "text": text}
            ).encode("utf-8")
            req = urllib.request.Request(
                "https://api.resend.com/emails",
                data=body,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                return 200 <= resp.status < 300
    except Exception as exc:  # لا نكشف تفاصيل الخطأ للمستخدم، ونسجّلها فقط
        print(f"[email] send failed: {type(exc).__name__}: {exc}")
        return False
    return False


def _base_url(request: Request) -> str:
    env = (os.getenv("APP_BASE_URL") or "").strip().rstrip("/")
    if env:
        return env
    return str(request.base_url).rstrip("/")


def _mail_shell(title: str, intro: str, button: str, link: str, footer: str) -> str:
    return f"""<div dir="rtl" style="font-family:Tahoma,Arial,sans-serif;background:#f1f5f9;padding:24px">
<div style="max-width:480px;margin:auto;background:#fff;border-radius:18px;padding:28px;border:1px solid #e2e8f0">
<h2 style="margin:0 0 10px;color:#1e293b">{escape(title)}</h2>
<p style="color:#475569;line-height:1.9;margin:0 0 20px">{escape(intro)}</p>
<a href="{escape(link)}" style="display:inline-block;background:#2563eb;color:#fff;text-decoration:none;padding:12px 26px;border-radius:12px;font-weight:bold">{escape(button)}</a>
<p style="color:#94a3b8;font-size:12px;line-height:1.8;margin:22px 0 0">{escape(footer)}</p>
<p style="color:#cbd5e1;font-size:11px;margin:10px 0 0;word-break:break-all">{escape(link)}</p>
</div></div>"""


# ==================== مساعدات الرموز ====================

def _issue_token(c, is_pg: bool, sap_id: str, kind: str, email: str, ttl: timedelta) -> str:
    ph = _ph(is_pg)
    # نلغي أي رموز سابقة غير مستخدمة من نفس النوع لنفس المستخدم
    c.execute(f"UPDATE email_tokens SET used = 1 WHERE sap_id = {ph} AND kind = {ph} AND used = 0", (sap_id, kind))
    token = secrets.token_urlsafe(32)
    c.execute(
        f"INSERT INTO email_tokens (sap_id, kind, token_hash, email, expires_at, created_at) VALUES ({ph},{ph},{ph},{ph},{ph},{ph})",
        (sap_id, kind, _hash_token(token), email, _fmt(_now() + ttl), _fmt(_now())),
    )
    return token


def _recent_token_exists(c, is_pg: bool, sap_id: str, kind: str) -> bool:
    ph = _ph(is_pg)
    c.execute(
        f"SELECT created_at FROM email_tokens WHERE sap_id = {ph} AND kind = {ph} ORDER BY id DESC LIMIT 1",
        (sap_id, kind),
    )
    row = c.fetchone()
    if not row:
        return False
    return (_now() - _parse(row[0])).total_seconds() < RESEND_COOLDOWN_SECONDS


def _consume_token(c, is_pg: bool, token: str, kind: str) -> Optional[tuple]:
    """يرجّع (id, sap_id, email) لو الرمز سليم وغير منتهٍ وغير مستخدم، وإلا None. لا يستهلكه."""
    ph = _ph(is_pg)
    c.execute(
        f"SELECT id, sap_id, email, expires_at, used FROM email_tokens WHERE token_hash = {ph} AND kind = {ph}",
        (_hash_token(token), kind),
    )
    row = c.fetchone()
    if not row or row[4]:
        return None
    if _parse(row[3]) < _now():
        return None
    return row[0], row[1], row[2]


def _send_verification(request: Request, c, is_pg: bool, sap_id: str, name: str, email: str) -> bool:
    token = _issue_token(c, is_pg, sap_id, "verify", email, timedelta(hours=VERIFY_HOURS))
    link = f"{_base_url(request)}/verify-email?token={token}"
    html = _mail_shell(
        "تأكيد البريد الإلكتروني",
        f"أهلاً {name}، اضغط الزر التالي لتأكيد بريدك الإلكتروني على منصة تقييم المهارات. الرابط صالح لمدة {VERIFY_HOURS} ساعة.",
        "تأكيد الإيميل", link,
        "لو لم تطلب هذا، تجاهل الرسالة ولن يتغيّر شيء.",
    )
    text = f"أهلاً {name}\nلتأكيد بريدك الإلكتروني افتح الرابط التالي (صالح {VERIFY_HOURS} ساعة):\n{link}\nلو لم تطلب هذا تجاهل الرسالة."
    return send_email(email, "تأكيد بريدك الإلكتروني - منصة TPM", html, text)


# ==================== صفحات HTML بالعربي ====================

def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)}</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px;
font-family:Tahoma,'Segoe UI',Arial,sans-serif;background:linear-gradient(135deg,#eff6ff,#ecfeff 50%,#fff7ed);color:#1e293b}}
.card{{width:100%;max-width:420px;background:rgba(255,255,255,.92);border:1px solid #e2e8f0;border-radius:28px;padding:34px 28px;
box-shadow:0 25px 50px -12px rgba(59,130,246,.25);text-align:center}}
h1{{font-size:22px;margin:0 0 10px}}p{{color:#64748b;line-height:1.9;font-size:14px;margin:0 0 18px}}
input{{width:100%;padding:14px 16px;border:1px solid #cbd5e1;border-radius:16px;font-size:15px;margin-bottom:12px;background:#f8fafc;outline:none}}
input:focus{{border-color:#3b82f6;box-shadow:0 0 0 3px rgba(59,130,246,.2);background:#fff}}
button,a.btn{{display:block;width:100%;padding:14px;border:0;border-radius:16px;background:linear-gradient(90deg,#2563eb,#0891b2);
color:#fff;font-weight:bold;font-size:15px;cursor:pointer;text-decoration:none}}
.ok{{color:#059669}}.err{{color:#e11d48}}.ic{{font-size:46px;margin-bottom:6px}}small{{display:block;margin-top:18px;color:#94a3b8;font-size:11px}}
</style></head><body><div class="card">{body}<small>تصميم وإعداد: م. محمد عادل</small></div></body></html>""")


def _result_page(ok: bool, title: str, text: str) -> HTMLResponse:
    icon = "✅" if ok else "⚠️"
    cls = "ok" if ok else "err"
    return _page(title, f'<div class="ic">{icon}</div><h1 class="{cls}">{escape(title)}</h1><p>{escape(text)}</p><a class="btn" href="/">الذهاب للمنصة</a>')


# ==================== واجهات المستخدم (بعد تسجيل الدخول) ====================

def _validate_email(raw: str) -> str:
    email = (raw or "").strip().lower()
    if not EMAIL_RE.match(email) or len(email) > 120:
        raise HTTPException(status_code=400, detail="صيغة البريد الإلكتروني غير صحيحة.")
    return email


@router.get("/api/user/email")
async def get_my_email(user: Dict[str, object] = Depends(get_current_user)):
    conn, is_pg = get_db()
    c = conn.cursor()
    c.execute(f"SELECT email, email_verified FROM users WHERE sap_id = {_ph(is_pg)}", (str(user["sap_id"]),))
    row = c.fetchone()
    conn.close()
    email = (row[0] or "") if row else ""
    return {"email": email, "verified": bool(row and row[1]), "mail_enabled": email_configured()}


@router.post("/api/user/email")
async def set_my_email(
    request: Request,
    email: str = Form(...),
    user: Dict[str, object] = Depends(get_current_user),
):
    sap_id = str(user["sap_id"])
    new_email = _validate_email(email)
    if not email_configured():
        raise HTTPException(status_code=503, detail="خدمة الإيميل غير مفعّلة بعد، تواصل مع الإدارة.")
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    c.execute(f"SELECT name, email, email_verified FROM users WHERE sap_id = {ph}", (sap_id,))
    me = c.fetchone()
    if not me:
        conn.close()
        raise HTTPException(status_code=404, detail="المستخدم غير موجود.")
    # إيميل مؤكَّد لمستخدم آخر لا يُسمح بتكراره
    c.execute(f"SELECT sap_id FROM users WHERE LOWER(email) = {ph} AND email_verified = 1 AND sap_id <> {ph}", (new_email, sap_id))
    if c.fetchone():
        conn.close()
        raise HTTPException(status_code=409, detail="هذا الإيميل مستخدم بالفعل في حساب آخر.")
    same = (me[1] or "").lower() == new_email
    if same and me[2]:
        conn.close()
        return {"status": "success", "verified": True, "message": "هذا الإيميل مؤكَّد بالفعل."}
    if _recent_token_exists(c, is_pg, sap_id, "verify"):
        conn.close()
        raise HTTPException(status_code=429, detail="تم إرسال رسالة قبل لحظات، انتظر دقيقة ثم حاول مرة أخرى.")
    c.execute(f"UPDATE users SET email = {ph}, email_verified = 0 WHERE sap_id = {ph}", (new_email, sap_id))
    sent = _send_verification(request, c, is_pg, sap_id, me[0], new_email)
    conn.commit()
    conn.close()
    if not sent:
        raise HTTPException(status_code=502, detail="تعذّر إرسال رسالة التأكيد الآن، حاول لاحقًا أو تواصل مع الإدارة.")
    return {"status": "success", "verified": False, "message": f"أرسلنا رابط التأكيد إلى {new_email}. افتحه لتأكيد الإيميل (صالح {VERIFY_HOURS} ساعة)."}


@router.post("/api/user/email/resend")
async def resend_verification(request: Request, user: Dict[str, object] = Depends(get_current_user)):
    sap_id = str(user["sap_id"])
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    c.execute(f"SELECT name, email, email_verified FROM users WHERE sap_id = {ph}", (sap_id,))
    me = c.fetchone()
    if not me or not me[1]:
        conn.close()
        raise HTTPException(status_code=400, detail="لا يوجد إيميل مسجّل لحسابك.")
    if me[2]:
        conn.close()
        return {"status": "success", "message": "الإيميل مؤكَّد بالفعل."}
    if _recent_token_exists(c, is_pg, sap_id, "verify"):
        conn.close()
        raise HTTPException(status_code=429, detail="انتظر دقيقة قبل إعادة الإرسال.")
    sent = _send_verification(request, c, is_pg, sap_id, me[0], me[1])
    conn.commit()
    conn.close()
    if not sent:
        raise HTTPException(status_code=502, detail="تعذّر إرسال الرسالة الآن، حاول لاحقًا.")
    return {"status": "success", "message": "أعدنا إرسال رابط التأكيد."}


@router.get("/verify-email")
async def verify_email_page(token: str = ""):
    if not token:
        return _result_page(False, "الرابط غير صالح", "الرابط ناقص. افتح الرابط كما وصلك في الإيميل.")
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    found = _consume_token(c, is_pg, token, "verify")
    if not found:
        conn.close()
        return _result_page(False, "الرابط منتهي أو مستخدم", "اطلب رابط تأكيد جديد من صفحتك الشخصية.")
    tid, sap_id, email = found
    c.execute(f"SELECT sap_id FROM users WHERE LOWER(email) = {ph} AND email_verified = 1 AND sap_id <> {ph}", (email, sap_id))
    if c.fetchone():
        conn.close()
        return _result_page(False, "لا يمكن التأكيد", "هذا الإيميل مؤكَّد في حساب آخر.")
    # الإيميل في الرمز لازم يطابق الإيميل الحالي في الحساب (لو غيّره بعد الإرسال يبطل الرمز)
    c.execute(f"SELECT email FROM users WHERE sap_id = {ph}", (sap_id,))
    cur = c.fetchone()
    if not cur or (cur[0] or "").lower() != (email or "").lower():
        conn.close()
        return _result_page(False, "الرابط لم يعد صالحًا", "تم تغيير الإيميل بعد إرسال هذا الرابط. اطلب رابطًا جديدًا.")
    c.execute(f"UPDATE users SET email_verified = 1 WHERE sap_id = {ph}", (sap_id,))
    c.execute(f"UPDATE email_tokens SET used = 1 WHERE id = {ph}", (tid,))
    try:
        create_notification(c, is_pg, sap_id, "تم تأكيد بريدك الإلكتروني", "تقدر الآن تستعيد كلمة المرور بنفسك من خلال الإيميل.", "")
    except Exception:
        pass
    conn.commit()
    conn.close()
    return _result_page(True, "تم تأكيد الإيميل", "تقدر الآن تستعيد كلمة المرور بنفسك من خلال هذا الإيميل لو نسيتها.")


# ==================== نسيت كلمة المرور ====================

GENERIC_FORGOT = "لو كان حسابك مرتبطًا بإيميل مؤكَّد، فقد أرسلنا إليه رابط إعادة تعيين كلمة المرور (صالح ساعة واحدة). راجع صندوق الوارد والرسائل غير المرغوبة."


@router.post("/api/auth/forgot-password")
async def forgot_password(request: Request, identifier: str = Form(...)):
    """identifier = رقم الساب أو الإيميل. الرد واحد دائمًا حتى لا نكشف وجود الحسابات."""
    ident = (identifier or "").strip().lower()
    if not ident:
        raise HTTPException(status_code=400, detail="أدخل رقم الساب أو الإيميل.")
    if not email_configured():
        raise HTTPException(status_code=503, detail="خدمة الإيميل غير مفعّلة بعد. استخدم «طلب استعادة من الإدارة».")
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    c.execute(
        f"SELECT sap_id, name, email FROM users WHERE email_verified = 1 AND (sap_id = {ph} OR LOWER(email) = {ph})",
        (ident, ident),
    )
    rows = c.fetchall()
    if len(rows) == 1 and rows[0][2] and not _recent_token_exists(c, is_pg, rows[0][0], "reset"):
        sap_id, name, email = rows[0]
        token = _issue_token(c, is_pg, sap_id, "reset", email, timedelta(minutes=RESET_MINUTES))
        link = f"{_base_url(request)}/reset-password?token={token}"
        html = _mail_shell(
            "إعادة تعيين كلمة المرور",
            f"أهلاً {name}، وصلنا طلب لإعادة تعيين كلمة المرور. اضغط الزر لاختيار كلمة مرور جديدة. الرابط صالح لمدة {RESET_MINUTES} دقيقة ويُستخدم مرة واحدة.",
            "اختيار كلمة مرور جديدة", link,
            "لو لم تطلب ذلك تجاهل الرسالة، وكلمة مرورك الحالية تبقى كما هي.",
        )
        text = f"أهلاً {name}\nلإعادة تعيين كلمة المرور افتح الرابط (صالح {RESET_MINUTES} دقيقة، مرة واحدة):\n{link}\nلو لم تطلب ذلك تجاهل الرسالة."
        conn.commit()
        send_email(email, "إعادة تعيين كلمة المرور - منصة TPM", html, text)
    conn.close()
    return {"status": "success", "message": GENERIC_FORGOT}


@router.get("/reset-password")
async def reset_password_page(token: str = ""):
    conn, is_pg = get_db()
    c = conn.cursor()
    ok = bool(token) and _consume_token(c, is_pg, token, "reset") is not None
    conn.close()
    if not ok:
        return _result_page(False, "الرابط منتهي أو مستخدم", "اطلب رابط إعادة تعيين جديد من شاشة الدخول.")
    return _page("كلمة مرور جديدة", f"""<div class="ic">🔐</div><h1>اختيار كلمة مرور جديدة</h1>
<p>اكتب كلمة المرور الجديدة (٦ أحرف على الأقل).</p>
<form id="f"><input type="password" id="p1" placeholder="كلمة المرور الجديدة" minlength="{MIN_PASSWORD_LEN}" required>
<input type="password" id="p2" placeholder="أعد كتابتها" minlength="{MIN_PASSWORD_LEN}" required>
<button type="submit">حفظ كلمة المرور</button></form><p id="m" style="margin:14px 0 0"></p>
<script>
document.getElementById('f').addEventListener('submit',async function(e){{e.preventDefault();
var m=document.getElementById('m'),a=document.getElementById('p1').value,b=document.getElementById('p2').value;
if(a!==b){{m.className='err';m.textContent='كلمتا المرور غير متطابقتين.';return;}}
var fd=new FormData();fd.append('token',{json.dumps(token)});fd.append('new_password',a);
try{{var r=await fetch('/api/auth/reset-password',{{method:'POST',body:fd}});var d=await r.json();
if(r.ok){{document.getElementById('f').style.display='none';m.className='ok';m.innerHTML='تم تغيير كلمة المرور ✅<br><br><a class="btn" href="/">تسجيل الدخول</a>';}}
else{{m.className='err';m.textContent=d.detail||'حدث خطأ.';}}}}catch(x){{m.className='err';m.textContent='تعذّر الاتصال، حاول مرة أخرى.';}}}});
</script>""")


@router.post("/api/auth/reset-password")
async def reset_password(token: str = Form(...), new_password: str = Form(...)):
    pw = (new_password or "").strip()
    if len(pw) < MIN_PASSWORD_LEN:
        raise HTTPException(status_code=400, detail=f"كلمة المرور لازم تكون {MIN_PASSWORD_LEN} أحرف على الأقل.")
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    found = _consume_token(c, is_pg, token, "reset")
    if not found:
        conn.close()
        raise HTTPException(status_code=400, detail="الرابط منتهي أو تم استخدامه. اطلب رابطًا جديدًا.")
    tid, sap_id, _email = found
    c.execute(f"UPDATE users SET password = {ph} WHERE sap_id = {ph}", (hash_password(pw), sap_id))
    c.execute(f"UPDATE email_tokens SET used = 1 WHERE id = {ph}", (tid,))
    c.execute(f"UPDATE email_tokens SET used = 1 WHERE sap_id = {ph} AND kind = 'reset'", (sap_id,))
    try:
        create_notification(c, is_pg, sap_id, "تم تغيير كلمة مرورك", "لو لم تكن أنت، تواصل مع الإدارة فورًا.", "")
    except Exception:
        pass
    conn.commit()
    conn.close()
    return {"status": "success", "message": "تم تغيير كلمة المرور. سجّل الدخول بالكلمة الجديدة."}
