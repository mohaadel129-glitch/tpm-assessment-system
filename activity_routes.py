"""نشاط المشتركين: آخر فتح للتطبيق + قراءة الإشعارات فقط (بدون أي تتبع أوسع).

- users.last_seen_at: حقل واحد يُحدَّث (لا سجل متراكم)، بحد أدنى دقيقة بين تحديثين.
- notifications.read_at: وقت قراءة العضو للإشعار (يُكتب عند فتح الإشعار أو «تعليم الكل كمقروء»).
"""

from datetime import datetime, timedelta
from typing import Dict

from fastapi import APIRouter, Depends

from shared import get_current_user, get_db, require_permission

router = APIRouter()


def _ph(is_pg: bool) -> str:
    return "%s" if is_pg else "?"


def _utc_now() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def init_activity_tables(c, is_pg: bool):
    if is_pg:
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen_at TEXT")
        c.execute("ALTER TABLE notifications ADD COLUMN IF NOT EXISTS read_at TEXT")
    else:
        c.execute("PRAGMA table_info(users)")
        if "last_seen_at" not in {r[1] for r in c.fetchall()}:
            c.execute("ALTER TABLE users ADD COLUMN last_seen_at TEXT")
        c.execute("PRAGMA table_info(notifications)")
        if "read_at" not in {r[1] for r in c.fetchall()}:
            c.execute("ALTER TABLE notifications ADD COLUMN read_at TEXT")


@router.post("/api/user/ping")
async def ping(user: Dict[str, object] = Depends(get_current_user)):
    """يُستدعى من الواجهة عند فتح التطبيق: يحدّث «آخر فتح» فقط."""
    if user.get("type") != "user":
        return {"status": "ignored"}
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    cutoff = (datetime.utcnow() - timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
    c.execute(
        f"UPDATE users SET last_seen_at = {ph} WHERE sap_id = {ph} AND (last_seen_at IS NULL OR last_seen_at < {ph})",
        (_utc_now(), str(user["sap_id"]), cutoff),
    )
    conn.commit()
    conn.close()
    return {"status": "ok"}


@router.get("/api/admin/activity")
async def activity_overview(_admin: Dict[str, object] = Depends(require_permission("users"))):
    conn, is_pg = get_db()
    c = conn.cursor()
    c.execute("""SELECT u.sap_id, u.name, u.department, u.last_seen_at,
                        COALESCE(SUM(CASE WHEN n.is_read = 0 THEN 1 ELSE 0 END), 0),
                        COUNT(n.id), MAX(n.read_at)
                 FROM users u LEFT JOIN notifications n ON n.sap_id = u.sap_id
                 GROUP BY u.sap_id, u.name, u.department, u.last_seen_at
                 ORDER BY (u.last_seen_at IS NULL), u.last_seen_at DESC""")
    rows = c.fetchall()
    conn.close()
    return [
        {"sap_id": r[0], "name": r[1], "department": r[2], "last_seen_at": r[3] or "",
         "unread": int(r[4] or 0), "total": int(r[5] or 0), "last_read_at": r[6] or ""}
        for r in rows
    ]


@router.get("/api/admin/activity/{sap_id}/notifications")
async def activity_notifications(
    sap_id: str, _admin: Dict[str, object] = Depends(require_permission("users"))
):
    conn, is_pg = get_db()
    c = conn.cursor()
    c.execute(
        f"SELECT id, title, created_at, is_read, read_at FROM notifications WHERE sap_id = {_ph(is_pg)} ORDER BY id DESC LIMIT 50",
        (sap_id.strip(),),
    )
    rows = c.fetchall()
    conn.close()
    return [
        {"id": r[0], "title": r[1], "created_at": str(r[2]), "is_read": bool(r[3]), "read_at": r[4] or ""}
        for r in rows
    ]
