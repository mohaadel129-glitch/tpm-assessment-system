"""استعادة كلمة مرور الإدارة (الأدمن المركزي والمديرين) عبر الإيميل المسجّل للحساب.

يستخدم نفس SMTP وجدول email_tokens (kind = 'admin_reset'). الرابط صالح ساعة واحدة ويُستخدم مرة واحدة.
الرد واحد دائمًا حتى لا نكشف وجود الحسابات.
"""
import json
from datetime import timedelta
from html import escape

from fastapi import APIRouter, Form, HTTPException, Request

from email_routes import (
    MIN_PASSWORD_LEN, _base_url, _consume_token, _issue_token, _mail_shell, _page,
    _recent_token_exists, _result_page, email_configured, send_email,
)
from fastapi import Depends
from shared import get_current_super_admin, get_db, hash_password

router = APIRouter()

KIND = "admin_reset"
TTL_MIN = 60
ADMIN_MIN_LEN = max(MIN_PASSWORD_LEN, 8)
GENERIC = f"لو البيانات مطابقة لحساب إدارة مسجّل، فقد أرسلنا رابط إعادة تعيين كلمة المرور إلى الإيميل المسجّل للحساب (صالح {TTL_MIN} دقيقة). راجع الوارد والرسائل غير المرغوبة."


def _ph(is_pg):
    return "%s" if is_pg else "?"


def _find_admin(c, is_pg, sap, email):
    """يرجّع (kind, name, email) للأدمن المركزي أو المدير المطابق للرقم والإيميل المسجّل، وإلا None."""
    ph = _ph(is_pg)
    c.execute(f"SELECT name, email FROM admin_settings WHERE id = 1 AND sap_id = {ph} AND LOWER(email) = {ph}", (sap, email))
    r = c.fetchone()
    if r:
        return "super_admin", r[0], r[1]
    c.execute(f"SELECT name, email FROM admins WHERE sap_id = {ph} AND LOWER(email) = {ph}", (sap, email))
    r = c.fetchone()
    if r:
        return "admin", r[0], r[1]
    return None


@router.post("/api/auth/admin-forgot-password")
async def admin_forgot_password(request: Request, sap_id: str = Form(...), email: str = Form(...)):
    sap = (sap_id or "").strip()
    em = (email or "").strip().lower()
    if not sap or not em:
        raise HTTPException(status_code=400, detail="أدخل رقم الساب والإيميل المسجّل للحساب.")
    if not email_configured():
        raise HTTPException(status_code=503, detail="خدمة الإيميل غير مفعّلة. تواصل مع مسؤول المنصة.")
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        found = _find_admin(c, is_pg, sap, em)
        if found and found[2] and not _recent_token_exists(c, is_pg, sap, KIND):
            _k, name, to = found
            token = _issue_token(c, is_pg, sap, KIND, to, timedelta(minutes=TTL_MIN))
            conn.commit()
            link = f"{_base_url(request)}/admin-reset-password?token={token}"
            html = _mail_shell(
                "إعادة تعيين كلمة مرور الإدارة",
                f"أهلاً {name}، وصلنا طلب لإعادة تعيين كلمة مرور حساب الإدارة. الرابط صالح {TTL_MIN} دقيقة ويُستخدم مرة واحدة.",
                "اختيار كلمة مرور جديدة", link,
                "لو لم تطلب ذلك تجاهل الرسالة، وكلمة مرورك الحالية تبقى كما هي.",
            )
            text = f"أهلاً {name}\nلإعادة تعيين كلمة مرور الإدارة افتح الرابط (صالح {TTL_MIN} دقيقة، مرة واحدة):\n{link}\nلو لم تطلب ذلك تجاهل الرسالة."
            send_email(to, "إعادة تعيين كلمة مرور الإدارة - منصة TPM", html, text)
    finally:
        conn.close()
    return {"status": "success", "message": GENERIC}


@router.get("/admin-reset-password")
async def admin_reset_page(token: str = ""):
    conn, is_pg = get_db()
    try:
        ok = bool(token) and _consume_token(conn.cursor(), is_pg, token, KIND) is not None
    finally:
        conn.close()
    if not ok:
        return _result_page(False, "الرابط منتهي أو مستخدم", "اطلب رابط جديد من شاشة دخول الإدارة (نسيت كلمة المرور).")
    return _page("كلمة مرور الإدارة", f"""<div class="ic">🔐</div><h1>كلمة مرور جديدة للإدارة</h1>
<p>اكتب كلمة المرور الجديدة ({ADMIN_MIN_LEN} أحرف على الأقل).</p>
<form id="f"><input type="password" id="p1" placeholder="كلمة المرور الجديدة" minlength="{ADMIN_MIN_LEN}" required>
<input type="password" id="p2" placeholder="أعد كتابتها" minlength="{ADMIN_MIN_LEN}" required>
<button type="submit">حفظ كلمة المرور</button></form><p id="m" style="margin:14px 0 0"></p>
<script>
document.getElementById('f').addEventListener('submit',async function(e){{e.preventDefault();
var m=document.getElementById('m'),a=document.getElementById('p1').value,b=document.getElementById('p2').value;
if(a!==b){{m.className='err';m.textContent='كلمتا المرور غير متطابقتين.';return;}}
var fd=new FormData();fd.append('token',{json.dumps(token)});fd.append('new_password',a);
try{{var r=await fetch('/api/auth/admin-reset-password',{{method:'POST',body:fd}});var d=await r.json();
if(r.ok){{document.getElementById('f').style.display='none';m.className='ok';m.innerHTML='تم تغيير كلمة المرور ✅<br><br><a class="btn" href="/">الذهاب لدخول الإدارة</a>';}}
else{{m.className='err';m.textContent=d.detail||'حدث خطأ.';}}}}catch(x){{m.className='err';m.textContent='تعذّر الاتصال، حاول مرة أخرى.';}}}});
</script>""")


@router.post("/api/auth/admin-reset-password")
async def admin_reset_password(token: str = Form(...), new_password: str = Form(...)):
    pw = (new_password or "").strip()
    if len(pw) < ADMIN_MIN_LEN:
        raise HTTPException(status_code=400, detail=f"كلمة المرور لازم تكون {ADMIN_MIN_LEN} أحرف على الأقل.")
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        ph = _ph(is_pg)
        found = _consume_token(c, is_pg, token, KIND)
        if not found:
            raise HTTPException(status_code=400, detail="الرابط منتهي أو تم استخدامه. اطلب رابطًا جديدًا.")
        tid, sap, em = found
        em = (em or "").lower()
        hp = hash_password(pw)
        # نتحقق أن الإيميل ما زال هو المسجّل للحساب وقت الاستخدام (لو اتغيّر، الرابط يبطل)
        target = _find_admin(c, is_pg, sap, em)
        if not target:
            raise HTTPException(status_code=400, detail="تغيّرت بيانات الحساب. اطلب رابطًا جديدًا.")
        if target[0] == "super_admin":
            c.execute(f"UPDATE admin_settings SET password = {ph} WHERE id = 1 AND sap_id = {ph}", (hp, sap))
        else:
            c.execute(f"UPDATE admins SET password = {ph} WHERE sap_id = {ph}", (hp, sap))
        c.execute(f"UPDATE email_tokens SET used = 1 WHERE sap_id = {ph} AND kind = {ph}", (sap, KIND))
        conn.commit()
    finally:
        conn.close()
    return {"status": "success", "message": "تم تغيير كلمة المرور. سجّل الدخول بالكلمة الجديدة."}


@router.post("/api/admin/admins/{sap_id}/send-reset")
async def send_admin_reset_link(request: Request, sap_id: str, _admin=Depends(get_current_super_admin)):
    """الأدمن المركزي يبعت رابط استعادة لمدير على الإيميل المسجّل له (الرابط لا يظهر له، يصل صاحب الحساب فقط)."""
    if not email_configured():
        raise HTTPException(status_code=503, detail="خدمة الإيميل غير مفعّلة.")
    sap = sap_id.strip()
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        ph = _ph(is_pg)
        c.execute(f"SELECT name, email FROM admins WHERE sap_id = {ph}", (sap,))
        r = c.fetchone()
        if not r or not r[1]:
            raise HTTPException(status_code=404, detail="المدير غير موجود أو لا يوجد إيميل مسجّل له.")
        if _recent_token_exists(c, is_pg, sap, KIND):
            raise HTTPException(status_code=429, detail="تم إرسال رابط من أقل من دقيقة. استنى شوية وجرّب تاني.")
        name, to = r
        token = _issue_token(c, is_pg, sap, KIND, to.lower(), timedelta(minutes=TTL_MIN))
        conn.commit()
        link = f"{_base_url(request)}/admin-reset-password?token={token}"
        html = _mail_shell(
            "إعادة تعيين كلمة مرور الإدارة",
            f"أهلاً {name}، طلبت الإدارة المركزية إرسال رابط لإعادة تعيين كلمة مرور حسابك. الرابط صالح {TTL_MIN} دقيقة ويُستخدم مرة واحدة.",
            "اختيار كلمة مرور جديدة", link,
            "لو لم تكن تتوقع هذه الرسالة تجاهلها.",
        )
        ok = send_email(to, "إعادة تعيين كلمة مرور الإدارة - منصة TPM", html, f"افتح الرابط لاختيار كلمة مرور جديدة (صالح {TTL_MIN} دقيقة):\n{link}")
    finally:
        conn.close()
    if not ok:
        raise HTTPException(status_code=502, detail="تعذّر إرسال الإيميل. حاول مرة أخرى.")
    return {"status": "success", "message": f"تم إرسال رابط الاستعادة إلى الإيميل المسجّل للمدير {name}."}
