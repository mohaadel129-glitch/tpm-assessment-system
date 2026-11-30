"""متابعة قاعدة بيانات الصور والملفات (Cloudinary): المساحة المستهلكة والمتبقية وتوزيعها على أجزاء المنصة.
للأدمن المركزي فقط. قراءة فقط. الأرقام من Admin API الخاص بـCloudinary (usage + resources)، مع كاش 10 دقائق
عشان ما نستهلكش حد طلبات الـAPI. أرقام «أصول المشروع» (صور الأفراد وملفات التصميم) مقاسة من ملفات المنصة نفسها.
"""
import os
import time
from typing import Dict, List

from fastapi import APIRouter, Depends

from shared import BASE_DIR, create_notification, get_current_super_admin, get_db

router = APIRouter()

# مجلدات Cloudinary -> اسم الجزء في المنصة. الأجزاء الجديدة (OPL/كايزن/تاجات/ماكينات) تظهر لما يبقى فيها ملفات.
MODULE_FOLDERS = [
    ("exam_system", "صور المنصة والمعرض وصور الأسئلة"),
    ("tpm_training_content", "المحتوى التدريبي"),
    ("tpm_opl", "OPL"),
    ("tpm_kaizen", "كايزن"),
    ("tpm_tags", "التاجات"),
    ("tpm_machines", "الماكينات"),
    ("tpm_whywhy", "لماذا-لماذا"),
    ("tpm_knowwhy", "اعرف لماذا"),
]
CACHE_SECONDS = 600
MAX_PAGES = 12  # حد أمان: 12 صفحة × 500 ملف لكل نوع
_cache: Dict[str, object] = {"at": 0.0, "data": None}


def _cloud_ready() -> bool:
    return bool(os.getenv("CLOUDINARY_CLOUD_NAME") and os.getenv("CLOUDINARY_API_KEY") and os.getenv("CLOUDINARY_API_SECRET"))


def _folder_stats(api, prefix: str) -> Dict[str, float]:
    count, size = 0, 0
    for rtype in ("image", "video", "raw"):
        cursor = None
        for _ in range(MAX_PAGES):
            kwargs = {"type": "upload", "prefix": prefix + "/", "max_results": 500, "resource_type": rtype}
            if cursor:
                kwargs["next_cursor"] = cursor
            try:
                res = api.resources(**kwargs)
            except Exception:
                break
            for r in res.get("resources", []):
                count += 1
                size += int(r.get("bytes") or 0)
            cursor = res.get("next_cursor")
            if not cursor:
                break
    return {"count": count, "bytes": size}


def _dir_bytes(path) -> int:
    total = 0
    try:
        for root, _d, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    except Exception:
        pass
    return total


def build_media_usage(force: bool = False) -> Dict[str, object]:
    now = time.time()
    if not force and _cache["data"] is not None and now - float(_cache["at"]) < CACHE_SECONDS:
        return _cache["data"]  # type: ignore[return-value]
    out: Dict[str, object] = {"configured": _cloud_ready()}
    # ملفات المشروع نفسه (صور الأفراد وملفات التصميم): مش على Cloudinary ومش بتتحسب عليه
    out["project_assets_mb"] = round(_dir_bytes(BASE_DIR / "assets") / 1048576, 1)
    # أعداد من قاعدة البيانات (بدون أي محتوى)
    try:
        conn, _is_pg = get_db()
        try:
            c = conn.cursor()
            c.execute("SELECT COUNT(*) FROM media_gallery")
            out["gallery_count"] = int(c.fetchone()[0])
            c.execute("SELECT COUNT(*) FROM questions WHERE image_url IS NOT NULL AND image_url <> ''")
            out["question_images"] = int(c.fetchone()[0])
            c.execute("SELECT COUNT(*) FROM content_materials")
            out["content_items"] = int(c.fetchone()[0])
        finally:
            conn.close()
    except Exception:
        pass
    if not out["configured"]:
        out["error"] = "Cloudinary غير مُفعّل على السيرفر."
        return out
    try:
        import cloudinary.api as api
        u = api.usage()
    except Exception as e:
        out["error"] = f"تعذّر قراءة بيانات Cloudinary ({type(e).__name__})."
        return out

    def g(d, *keys, default=0):
        for k in keys:
            if not isinstance(d, dict):
                return default
            d = d.get(k)
        return default if d is None else d

    storage_b = float(g(u, "storage", "usage"))
    credits_limit = float(g(u, "credits", "limit")) or 0.0
    credits_used = float(g(u, "credits", "usage"))
    pct = float(g(u, "credits", "used_percent")) or (round(credits_used / credits_limit * 100, 1) if credits_limit else 0.0)
    out.update({
        "plan": u.get("plan", ""),
        "storage_mb": round(storage_b / 1048576, 1),
        "resources": int(u.get("resources") or 0),
        "derived": int(u.get("derived_resources") or 0),
        "bandwidth_gb_30d": round(float(g(u, "bandwidth", "usage")) / 1073741824, 2),
        "transformations_30d": int(g(u, "transformations", "usage")),
        "credits_used": round(credits_used, 2),
        "credits_limit": credits_limit,
        "percent": round(pct, 1),
        # 1 رصيد = 1 جيجا تخزين (أو 1 جيجا ترافيك): المتاح نظريًا للتخزين لو الترافيك صفر
        "free_gb_upper_bound": round(max(credits_limit - credits_used, 0), 2),
        "level": "danger" if pct >= 90 else ("warn" if pct >= 70 else "ok"),
    })
    modules: List[Dict[str, object]] = []
    known = 0
    for prefix, label in MODULE_FOLDERS:
        s = _folder_stats(api, prefix)
        known += int(s["bytes"])
        if s["count"] or prefix in ("exam_system", "tpm_training_content"):
            modules.append({"folder": prefix, "label": label, "count": s["count"], "mb": round(s["bytes"] / 1048576, 2)})
    other = max(storage_b - known, 0)
    if other > 1048576:
        modules.append({"folder": "", "label": "أخرى / نسخ مشتقة", "count": None, "mb": round(other / 1048576, 2)})
    out["modules"] = modules
    _cache["at"], _cache["data"] = now, out
    return out


def check_media_alert(data: Dict[str, object]):
    """إشعار للأدمن المركزي فقط مرة عند 70% ومرة عند 90% من رصيد Cloudinary الشهري."""
    try:
        if "percent" not in data:
            return
        pct = float(data["percent"])
        level = 90 if pct >= 90 else (70 if pct >= 70 else 0)
        conn, is_pg = get_db()
        try:
            c = conn.cursor()
            p = "%s" if is_pg else "?"
            c.execute(f"SELECT v FROM app_meta WHERE k = {p}", ("media_alert_level",))
            row = c.fetchone()
            prev = int(row[0]) if row and str(row[0]).isdigit() else 0
            if level != prev:
                if row:
                    c.execute(f"UPDATE app_meta SET v = {p} WHERE k = {p}", (str(level), "media_alert_level"))
                else:
                    c.execute(f"INSERT INTO app_meta (k, v) VALUES ({p}, {p})", ("media_alert_level", str(level)))
                if level > prev:
                    c.execute("SELECT sap_id FROM admin_settings WHERE id = 1")
                    sa = c.fetchone()
                    if sa:
                        create_notification(
                            c, is_pg, sa[0], f"تنبيه: رصيد الصور والملفات (Cloudinary) وصل {pct}%",
                            "راجع كارت «الصور والملفات» في الإعدادات.", "admin-tab-settings",
                        )
                conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"media alert skipped: {e}")


@router.get("/api/admin/media-usage")
def media_usage(refresh: int = 0, _admin: Dict = Depends(get_current_super_admin)):
    data = build_media_usage(force=bool(refresh))
    check_media_alert(data)
    return data
