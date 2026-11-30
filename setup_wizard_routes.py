"""صفحة الإعداد الأول /setup لمالك جديد للمنصة.

تظهر فقط عندما لا يوجد حساب مدير مركزي (نشر جديد تمامًا): تجمع اسم المالك وبريده
وكلمة مروره واسم المصنع والشركة ولوجو اختياري، تنشئ حساب المدير المركزي (بكلمة مرور
مشفّرة) وتحفظ هوية المنصة في site_settings، ثم تتعطّل تلقائيًا للأبد.
النشر القائم (فيه مدير مركزي بالفعل) لا يتأثّر إطلاقًا: /setup يحوّل للصفحة الرئيسية.

لتعطيل المعالج والرجوع لسلوك الباسورد المؤقت القديم: SETUP_WIZARD=0 في البيئة.
"""

import os
from typing import Dict, Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.requests import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from shared import BASE_DIR, get_db, hash_password
import site_config

router = APIRouter()
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

LOGO_NAME = "site-logo-1"
MAX_LOGO_BYTES = 3 * 1024 * 1024


def _ph(is_pg: bool) -> str:
    return "%s" if is_pg else "?"


def _guard() -> None:
    """يرفض أي وصول للمعالج بعد اكتمال الإعداد أو لو معطّل من البيئة."""
    _ensure_db()
    if not site_config.wizard_enabled() or not site_config.setup_pending():
        raise HTTPException(status_code=404, detail="Not found")


def _ensure_db() -> None:
    """يتأكد أن الجداول أُنشئت (أول طلب على نشر جديد قد يكون /setup نفسه).
    استدعاء كسول لدالة التهيئة من app لتجنّب الاستيراد الدائري."""
    try:
        from app import ensure_db_ready
        ensure_db_ready()
    except Exception:
        pass


def _looks_like_image(b: bytes) -> Optional[str]:
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return None


def _cloud_ready() -> bool:
    return bool(os.getenv("CLOUDINARY_CLOUD_NAME") and os.getenv("CLOUDINARY_API_KEY"))


def _ensure_assets_table(c, is_pg: bool) -> None:
    blob = "BYTEA" if is_pg else "BLOB"
    c.execute(f"""CREATE TABLE IF NOT EXISTS site_assets (
        name TEXT PRIMARY KEY, url TEXT DEFAULT '', public_id TEXT DEFAULT '',
        mime TEXT DEFAULT '', data {blob}, updated_at TEXT DEFAULT ''
    )""")


def logo_override(which: int) -> Optional[Response]:
    """لو المالك رفع لوجو من صفحة الإعداد: يُعرض بدل ملف assets الافتراضي.
    تُستدعى من مسار /api/public/logo/{which} في app.py قبل البحث في الملفات."""
    if which != 1:
        return None
    try:
        conn, is_pg = get_db()
        try:
            c = conn.cursor()
            c.execute(
                f"SELECT url, mime, data FROM site_assets WHERE name = {_ph(is_pg)}",
                (LOGO_NAME,),
            )
            r = c.fetchone()
        finally:
            conn.close()
    except Exception:
        return None
    if not r:
        return None
    url, mime, data = r
    if url:
        return RedirectResponse(url, status_code=302)
    if data:
        return Response(content=bytes(data), media_type=mime or "image/png")
    return None


def _save_logo(data: bytes, mime: str) -> str:
    """يخزّن اللوجو على Cloudinary لو مفاتيحه موجودة، وإلا في قاعدة البيانات."""
    url, public_id, blob = "", "", None
    if _cloud_ready():
        try:
            import cloudinary.uploader
            res = cloudinary.uploader.upload(
                data, folder="site_branding", public_id="site_logo_1",
                overwrite=True, invalidate=True,
            )
            url, public_id = res.get("secure_url") or "", res.get("public_id") or ""
        except Exception:
            url = ""
    if not url:
        blob = data
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        _ensure_assets_table(c, is_pg)
        ph = _ph(is_pg)
        c.execute(f"DELETE FROM site_assets WHERE name = {ph}", (LOGO_NAME,))
        if is_pg and blob is not None:
            import psycopg2
            blob = psycopg2.Binary(blob)
        c.execute(
            f"INSERT INTO site_assets (name, url, public_id, mime, data, updated_at) "
            f"VALUES ({ph},{ph},{ph},{ph},{ph},CURRENT_TIMESTAMP)",
            (LOGO_NAME, url, public_id, mime, blob),
        )
        conn.commit()
    finally:
        conn.close()
    return "cloudinary" if url else "database"


@router.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request):
    _ensure_db()
    if not site_config.wizard_enabled() or not site_config.setup_pending():
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(request, "setup.html", {"site": site_config.get_all()})


@router.post("/api/setup")
async def run_setup(
    owner_name: str = Form(...),
    owner_email: str = Form(...),
    password: str = Form(...),
    password2: str = Form(...),
    factory_name: str = Form(...),
    company_name: str = Form(""),
    company_short: str = Form(""),
    logo: Optional[UploadFile] = File(None),
):
    _guard()
    owner_name = (owner_name or "").strip()
    owner_email = (owner_email or "").strip()
    factory_name = (factory_name or "").strip()
    if len(owner_name) < 2:
        raise HTTPException(status_code=400, detail="اكتب اسم المالك.")
    if "@" not in owner_email or "." not in owner_email:
        raise HTTPException(status_code=400, detail="اكتب بريدًا إلكترونيًا صحيحًا.")
    if len(password or "") < 8:
        raise HTTPException(status_code=400, detail="كلمة المرور لازم تكون 8 أحرف على الأقل.")
    if password != password2:
        raise HTTPException(status_code=400, detail="كلمتا المرور غير متطابقتين.")
    if len(factory_name) < 2:
        raise HTTPException(status_code=400, detail="اكتب اسم المصنع.")

    logo_data = b""
    logo_mime = ""
    if logo is not None and logo.filename:
        logo_data = await logo.read()
        if logo_data:
            if len(logo_data) > MAX_LOGO_BYTES:
                raise HTTPException(status_code=400, detail="حجم اللوجو لازم يكون أقل من 3 ميجا.")
            logo_mime = _looks_like_image(logo_data) or ""
            if not logo_mime:
                raise HTTPException(status_code=400, detail="ملف اللوجو مش صورة صالحة (JPG أو PNG أو WEBP).")

    # إنشاء حساب المدير المركزي (نفس بنية الجدول الحالية — id=1)
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        ph = _ph(is_pg)
        # فحص أخير داخل نفس الاتصال ضد أي تزامن
        c.execute("SELECT COUNT(*) FROM admin_settings WHERE id = 1")
        if c.fetchone()[0] != 0:
            raise HTTPException(status_code=409, detail="المنصة مُعدّة بالفعل.")
        c.execute(
            f"INSERT INTO admin_settings (id, sap_id, name, email, password) "
            f"VALUES (1, {ph}, {ph}, {ph}, {ph})",
            ("ADMIN01", owner_name, owner_email, hash_password(password)),
        )
        conn.commit()
    finally:
        conn.close()

    site_config.save({
        "factory_name": factory_name,
        "company_name": company_name,
        "company_short": company_short or company_name,
    })

    storage = ""
    if logo_data:
        try:
            storage = _save_logo(logo_data, logo_mime)
        except Exception:
            storage = ""

    return {"ok": True, "logo_storage": storage}
