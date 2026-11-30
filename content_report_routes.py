"""تقرير «نشاط المحتوى»: مين فتح/أنهى إيه من المحتوى التدريبي، مجمّع لكل موظف، مع فلتر بالقسم والمادة وتصدير إكسل.
للأدمن بصلاحية «المحتوى» (content) فقط. قراءة فقط، ما بيغيّرش أي بيانات.
"""
import io
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from shared import get_db, require_permission

router = APIRouter()


def _ph(is_pg):
    return "%s" if is_pg else "?"


def _s(v) -> str:
    return "" if v is None else str(v)[:16].replace("T", " ")


def _build(department: str, material_id: Optional[int], tab: str, status: str) -> Dict[str, object]:
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        p = _ph(is_pg)
        q = "SELECT id, name, tab, folder_id FROM content_materials"
        args: list = []
        if tab in ("training", "instructions"):
            q += f" WHERE tab = {p}"
            args.append(tab)
        c.execute(q + " ORDER BY name", tuple(args))
        mats = c.fetchall()
        c.execute("SELECT id, name, parent_id FROM content_folders")
        folders = {r[0]: (r[1], r[2]) for r in c.fetchall()}

        def path_of(fid):
            names, guard = [], 0
            while fid and fid in folders and guard < 12:
                names.insert(0, folders[fid][0])
                fid = folders[fid][1]
                guard += 1
            return " / ".join(names)

        materials = [{"id": m[0], "name": m[1], "tab": m[2], "path": path_of(m[3])} for m in mats]
        mat_ids = [m["id"] for m in materials]
        if material_id:
            mat_ids = [material_id] if material_id in mat_ids else []

        uq = "SELECT sap_id, name, department FROM users"
        uargs: list = []
        if department:
            uq += f" WHERE department = {p}"
            uargs.append(department)
        c.execute(uq + " ORDER BY name", tuple(uargs))
        users = c.fetchall()
        c.execute("SELECT DISTINCT department FROM users WHERE department IS NOT NULL ORDER BY department")
        departments = [r[0] for r in c.fetchall() if r[0]]

        prog: Dict[str, List[tuple]] = {}
        if mat_ids:
            ph = ",".join([p] * len(mat_ids))
            c.execute(
                f"""SELECT sap_id, material_id, completed, first_viewed_at, last_viewed_at, view_count
                    FROM content_progress WHERE material_id IN ({ph})""",
                tuple(mat_ids),
            )
            for r in c.fetchall():
                prog.setdefault(r[0], []).append(r)
    finally:
        conn.close()

    total = len(mat_ids)
    rows = []
    for sap, name, dept in users:
        pr = prog.get(sap, [])
        opened = len(pr)
        done = sum(1 for r in pr if r[2])
        views = sum(int(r[5] or 1) for r in pr)
        lasts = [str(r[4] or r[3]) for r in pr if (r[4] or r[3])]
        last = max(lasts) if lasts else ""
        if status == "none" and opened:
            continue
        if status == "opened" and not opened:
            continue
        if status == "completed" and not (total and done >= total):
            continue
        rows.append({
            "sap_id": sap, "name": name, "department": dept or "",
            "total": total, "opened": opened, "completed": done, "views": views,
            "last_viewed_at": _s(last),
        })
    rows.sort(key=lambda r: r["last_viewed_at"], reverse=True)
    return {
        "rows": rows, "materials": materials, "departments": departments,
        "summary": {"employees": len(users), "materials": total,
                    "viewed_any": sum(1 for r in rows if r["opened"])},
    }


@router.get("/api/admin/content/report")
def content_report(
    department: str = "", material_id: Optional[int] = None, tab: str = "", status: str = "all",
    _admin: Dict = Depends(require_permission("content")),
):
    return _build(department.strip(), material_id, tab, status)


@router.get("/api/admin/content/report/export")
def content_report_export(
    department: str = "", material_id: Optional[int] = None, tab: str = "", status: str = "all",
    _admin: Dict = Depends(require_permission("content")),
):
    data = _build(department.strip(), material_id, tab, status)
    wb = Workbook()
    ws = wb.active
    ws.title = "نشاط المحتوى"
    ws.sheet_view.rightToLeft = True
    ws.append(["الرقم الوظيفي", "الاسم", "القسم", "عدد المواد", "فتح", "أنهى", "إجمالي المشاهدات", "آخر مشاهدة"])
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1D4ED8")
        cell.alignment = Alignment(horizontal="center")
    for r in data["rows"]:
        ws.append([r["sap_id"], r["name"], r["department"], r["total"], r["opened"], r["completed"], r["views"], r["last_viewed_at"]])
    for i, w in enumerate([16, 28, 18, 12, 10, 10, 16, 20], 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=content_activity.xlsx"},
    )
