"""صورة مصمم المنصة في صفحة الترحيب: رفع من الأدمن المركزي فقط.

الصورة تتقص مربعة على جهاز الأدمن (معاينة دائرية + سحب وتكبير) وتُرفع بحجم 512x512.
التخزين على Cloudinary لو مفاتيحه موجودة، وإلا في قاعدة البيانات كاحتياط. لو لا توجد صورة مرفوعة تبقى الصورة الأصلية.
"""
import os
from typing import Dict, Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import RedirectResponse, Response

from shared import get_current_super_admin, get_db

router = APIRouter()

NAME = "site-designer-avatar"
MAX_BYTES = 3 * 1024 * 1024


def _ph(is_pg):
    return "%s" if is_pg else "?"


def _ensure_table(c, is_pg):
    blob = "BYTEA" if is_pg else "BLOB"
    c.execute(f"""CREATE TABLE IF NOT EXISTS site_assets (
        name TEXT PRIMARY KEY, url TEXT DEFAULT '', public_id TEXT DEFAULT '',
        mime TEXT DEFAULT '', data {blob}, updated_at TEXT DEFAULT ''
    )""")


def _cloud_ready() -> bool:
    return bool(os.getenv("CLOUDINARY_CLOUD_NAME") and os.getenv("CLOUDINARY_API_KEY"))


def get_override() -> Optional[Response]:
    """تُستدعى من مسار الصور العامة: ترجّع رد الصورة المرفوعة أو None للرجوع للأصلية."""
    try:
        conn, is_pg = get_db()
        try:
            c = conn.cursor()
            c.execute(f"SELECT url, mime, data FROM site_assets WHERE name = {_ph(is_pg)}", (NAME,))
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
        return Response(content=bytes(data), media_type=mime or "image/jpeg")
    return None


def _looks_like_image(b: bytes) -> Optional[str]:
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return None


@router.get("/api/admin/site-avatar")
def avatar_status(_admin: Dict = Depends(get_current_super_admin)):
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        _ensure_table(c, is_pg)
        conn.commit()
        c.execute(f"SELECT url, updated_at FROM site_assets WHERE name = {_ph(is_pg)}", (NAME,))
        r = c.fetchone()
    finally:
        conn.close()
    return {"custom": bool(r), "updated_at": r[1] if r else "", "storage": "cloudinary" if _cloud_ready() else "database"}


@router.post("/api/admin/site-avatar")
async def upload_avatar(file: UploadFile = File(...), _admin: Dict = Depends(get_current_super_admin)):
    data = await file.read()
    if not data or len(data) > MAX_BYTES:
        raise HTTPException(status_code=400, detail="حجم الصورة لازم يكون أقل من 3 ميجا.")
    mime = _looks_like_image(data)
    if not mime:
        raise HTTPException(status_code=400, detail="الملف مش صورة صالحة (JPG أو PNG أو WEBP).")
    url, public_id, blob = "", "", None
    if _cloud_ready():
        try:
            import cloudinary.uploader
            res = cloudinary.uploader.upload(
                data, folder="exam_system", public_id="site_designer_avatar", overwrite=True, invalidate=True,
            )
            url, public_id = res.get("secure_url") or "", res.get("public_id") or ""
        except Exception:
            url = ""
    if not url:
        blob = data  # احتياطي: تخزين في القاعدة (صورة صغيرة 512px)
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        _ensure_table(c, is_pg)
        ph = _ph(is_pg)
        c.execute(f"DELETE FROM site_assets WHERE name = {ph}", (NAME,))
        if is_pg:
            import psycopg2
            blob = psycopg2.Binary(blob) if blob is not None else None
        c.execute(
            f"INSERT INTO site_assets (name, url, public_id, mime, data, updated_at) VALUES ({ph},{ph},{ph},{ph},{ph},CURRENT_TIMESTAMP)",
            (NAME, url, public_id, mime, blob),
        )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "storage": "cloudinary" if url else "database"}


@router.delete("/api/admin/site-avatar")
def reset_avatar(_admin: Dict = Depends(get_current_super_admin)):
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        _ensure_table(c, is_pg)
        ph = _ph(is_pg)
        c.execute(f"SELECT public_id FROM site_assets WHERE name = {ph}", (NAME,))
        r = c.fetchone()
        c.execute(f"DELETE FROM site_assets WHERE name = {ph}", (NAME,))
        conn.commit()
    finally:
        conn.close()
    if r and r[0] and _cloud_ready():
        try:
            import cloudinary.uploader
            cloudinary.uploader.destroy(r[0])
        except Exception:
            pass
    return {"ok": True}
