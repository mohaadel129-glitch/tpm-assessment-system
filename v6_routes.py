"""وحدة الحزمة السادسة (v6): حالة العمل اليومية والورديات.

- الإجازات: الأدمن يرفع ملف Excel (الرقم الساب | الاسم | نوع الإجازة | التاريخ)،
  كل سطر يمثل يوم إجازة واحدًا لموظف، والنوع إما "مخططة" أو "بالخصم".
  الافتراضي لكل موظف في أي يوم بلا سجل: "شغال".
- الورديات: الأدمن يرفع ملف Excel (الرقم الساب | الاسم | الوردية | من تاريخ | إلى تاريخ).
  عند عدم رفع ملف جديد تظل آخر وردية مسجلة سارية.
- الإشعارات: عند رفع الإجازات يصل كل موظف متأثر إشعار بحالته في الأيام القادمة،
  ومع الجولة اليومية يصل كل موظف إشعار بحالة الغد (مرة واحدة يوميًا).
- الصفحة الشخصية تعرض حالة العمل يومًا بيوم والوردية الحالية والقادمة.
"""

import io
import uuid
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from openpyxl import load_workbook

import shared
from shared import cairo_now, cairo_today, create_notification, get_current_admin, get_current_user, get_db, require_permission

router = APIRouter()


def _ph(is_pg: bool) -> str:
    return "%s" if is_pg else "?"


LEAVE_TYPES = ("مخططة", "بالخصم")
SHIFT_TYPES = ("صباحية", "مسائية", "ليلية")


# ==================== تهيئة جداول الحزمة السادسة ====================

def init_v6_tables(c, is_pg: bool, id_type: str, ts_default: str):
    """تُستدعى من init_db_tables في app.py — تنشئ جداول v6 دون لمس أي بيانات قائمة."""
    c.execute(f"""CREATE TABLE IF NOT EXISTS member_leaves (
        id {id_type},
        sap_id TEXT NOT NULL,
        name TEXT DEFAULT '',
        leave_type TEXT NOT NULL,
        leave_date TEXT NOT NULL,
        batch_id TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT {ts_default}
    )""")

    c.execute(f"""CREATE TABLE IF NOT EXISTS member_shifts (
        id {id_type},
        sap_id TEXT NOT NULL,
        name TEXT DEFAULT '',
        shift TEXT NOT NULL,
        from_date TEXT NOT NULL,
        to_date TEXT NOT NULL,
        batch_id TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT {ts_default}
    )""")

    c.execute(f"""CREATE TABLE IF NOT EXISTS status_uploads (
        id {id_type},
        batch_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        filename TEXT DEFAULT '',
        rows_count INTEGER DEFAULT 0,
        uploaded_by TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT {ts_default}
    )""")


# ==================== أدوات تحليل ملفات Excel ====================

def _norm_header(v) -> str:
    return str(v or "").strip().replace(" ", "").replace("(", "").replace(")", "")


def _parse_date_value(v) -> Optional[str]:
    """يقبل خلايا تاريخ حقيقية أو نصوص YYYY-MM-DD وDD/MM/YYYY وDD-MM-YYYY ويرجع YYYY-MM-DD."""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = str(v).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _read_xlsx_rows(content: bytes):
    """يرجع (العناوين المعيارية, قائمة الصفوف) من أول ورقة في ملف xlsx."""
    try:
        wb = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    except Exception:
        raise HTTPException(status_code=400, detail="الملف ليس ملف Excel صالحًا (xlsx).")
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    if not rows:
        raise HTTPException(status_code=400, detail="الملف فارغ — لا توجد أي صفوف.")
    headers = [_norm_header(h) for h in rows[0]]
    data = [r for r in rows[1:] if any(v is not None and str(v).strip() for v in r)]
    return headers, data


def _col_idx(headers: List[str], *aliases: str) -> int:
    """يطابق عمودًا بالاسم: تطابق كامل أولًا ثم احتواء، بأولوية ترتيب البدائل."""
    norm_aliases = [_norm_header(a) for a in aliases]
    for a in norm_aliases:
        if a in headers:
            return headers.index(a)
    for a in norm_aliases:
        for i, h in enumerate(headers):
            if h.startswith(a) or a in h:
                return i
    return -1


def _cell(row, idx):
    if idx < 0 or idx >= len(row):
        return None
    return row[idx]


def _norm_leave_type(v) -> Optional[str]:
    s = str(v or "").strip()
    if not s:
        return None
    if "خصم" in s:
        return "بالخصم"
    if "مخطط" in s:
        return "مخططة"
    if "شغال" in s or "عمل" in s or "حضور" in s:
        return "شغال"  # سجل صريح بيوم عمل — آلية الاستثناء من عطلة الجمعة/السبت
    return None


def _norm_shift(v) -> Optional[str]:
    s = str(v or "").strip()
    if not s:
        return None
    if "صباح" in s:
        return "صباحية"
    if "مسا" in s or "عصر" in s:
        return "مسائية"
    if "ليل" in s:
        return "ليلية"
    return s  # نحتفظ بأي مسمى آخر يكتبه الأدمن كما هو


def _norm_sap(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _known_saps(c) -> set:
    c.execute("SELECT sap_id FROM users")
    return {str(r[0]) for r in c.fetchall()}


# ==================== رفع الإجازات ====================

@router.post("/api/admin/work-status/leaves/upload")
async def upload_leaves(file: UploadFile = File(...), admin: Dict = Depends(get_current_admin)):
    content = await file.read()
    headers, rows = _read_xlsx_rows(content)

    i_sap = _col_idx(headers, "الرقمالساب", "SAP", "sap")
    i_name = _col_idx(headers, "الاسم")
    i_type = _col_idx(headers, "نوعالإجازة", "النوع")
    i_date = _col_idx(headers, "التاريخ", "تاريخالإجازة")
    if i_sap < 0 or i_type < 0 or i_date < 0:
        raise HTTPException(
            status_code=400,
            detail="الأعمدة المطلوبة: الرقم الساب (SAP)، الاسم، نوع الإجازة، التاريخ — استخدم قالب الإجازات المعتمد.",
        )

    parsed, errors = [], []
    for n, row in enumerate(rows, start=2):
        sap = _norm_sap(_cell(row, i_sap))
        name = str(_cell(row, i_name) or "").strip()
        ltype = _norm_leave_type(_cell(row, i_type))
        ldate = _parse_date_value(_cell(row, i_date))
        if not sap:
            errors.append(f"سطر {n}: الرقم الساب فارغ")
            continue
        if not ltype:
            errors.append(f"سطر {n}: نوع الإجازة يجب أن يكون «مخططة» أو «بالخصم» أو «شغال» (استثناء يوم عمل)")
            continue
        if not ldate:
            errors.append(f"سطر {n}: التاريخ غير مفهوم — اكتبه بصيغة سنة-شهر-يوم (مثال 2026-11-30)")
            continue
        parsed.append((sap, name, ltype, ldate))

    if not parsed:
        raise HTTPException(
            status_code=400,
            detail="لم يتم العثور على أي سطر صالح في الملف. " + (" | ".join(errors[:5]) if errors else ""),
        )

    batch = uuid.uuid4().hex[:12]
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    try:
        known = _known_saps(c)
        # إحلال: أي سجل سابق لنفس الموظف في نفس اليوم يُستبدل بالقيمة الجديدة
        for sap, _n, _t, ldate in parsed:
            c.execute(f"DELETE FROM member_leaves WHERE sap_id = {ph} AND leave_date = {ph}", (sap, ldate))
        for sap, name, ltype, ldate in parsed:
            c.execute(
                f"INSERT INTO member_leaves (sap_id, name, leave_type, leave_date, batch_id) VALUES ({ph},{ph},{ph},{ph},{ph})",
                (sap, name, ltype, ldate, batch),
            )
        c.execute(
            f"INSERT INTO status_uploads (batch_id, kind, filename, rows_count, uploaded_by) VALUES ({ph},{ph},{ph},{ph},{ph})",
            (batch, "leaves", file.filename or "", len(parsed), str(admin.get("sap_id", ""))),
        )

        # إشعار كل موظف متأثر بحالته في كل يوم تم رفعه له
        per_member: Dict[str, List] = {}
        for sap, _n, ltype, ldate in parsed:
            per_member.setdefault(sap, []).append((ldate, ltype))
        for sap, items in per_member.items():
            if sap not in known:
                continue
            items.sort()
            if len(items) == 1:
                ldate, ltype = items[0]
                if ltype == "شغال":
                    title = f"حالتك يوم {ldate}: شغال (استثناء)"
                    body = "سجّلت الإدارة لك يوم عمل استثنائي في هذا اليوم."
                else:
                    title = f"حالتك يوم {ldate}: إجازة {ltype}"
                    body = "سجّلت الإدارة لك إجازة في هذا اليوم."
            else:
                first, last = items[0][0], items[-1][0]
                title = f"تم تسجيل {len(items)} يوم إجازة لك"
                body = f"من {first} إلى {last}. التفاصيل في صفحتك الشخصية."
            create_notification(c, is_pg, sap, title, body, "profile")

        conn.commit()
    finally:
        conn.close()

    unknown = sorted({sap for sap, _n, _t, _d in parsed} - known)
    return {
        "ok": True,
        "rows": len(parsed),
        "members": len(per_member),
        "skipped_errors": errors[:10],
        "unknown_saps": unknown,
    }


# ==================== رفع الورديات ====================

@router.post("/api/admin/work-status/shifts/upload")
async def upload_shifts(file: UploadFile = File(...), admin: Dict = Depends(get_current_admin)):
    content = await file.read()
    headers, rows = _read_xlsx_rows(content)

    i_sap = _col_idx(headers, "الرقمالساب", "SAP", "sap")
    i_name = _col_idx(headers, "الاسم")
    i_shift = _col_idx(headers, "الوردية", "الشيفت")
    i_from = _col_idx(headers, "منتاريخ", "من")
    i_to = _col_idx(headers, "إلىتاريخ", "الىتاريخ", "إلى", "الى")
    if i_sap < 0 or i_shift < 0 or i_from < 0 or i_to < 0:
        raise HTTPException(
            status_code=400,
            detail="الأعمدة المطلوبة: الرقم الساب (SAP)، الاسم، الوردية، من تاريخ، إلى تاريخ — استخدم قالب الورديات المعتمد.",
        )

    parsed, errors = [], []
    for n, row in enumerate(rows, start=2):
        sap = _norm_sap(_cell(row, i_sap))
        name = str(_cell(row, i_name) or "").strip()
        shift = _norm_shift(_cell(row, i_shift))
        d_from = _parse_date_value(_cell(row, i_from))
        d_to = _parse_date_value(_cell(row, i_to))
        if not sap:
            errors.append(f"سطر {n}: الرقم الساب فارغ")
            continue
        if not shift:
            errors.append(f"سطر {n}: الوردية فارغة")
            continue
        if not d_from or not d_to:
            errors.append(f"سطر {n}: تاريخا «من» و«إلى» مطلوبان بصيغة سنة-شهر-يوم")
            continue
        if d_to < d_from:
            errors.append(f"سطر {n}: «إلى تاريخ» يسبق «من تاريخ»")
            continue
        parsed.append((sap, name, shift, d_from, d_to))

    if not parsed:
        raise HTTPException(
            status_code=400,
            detail="لم يتم العثور على أي سطر صالح في الملف. " + (" | ".join(errors[:5]) if errors else ""),
        )

    batch = uuid.uuid4().hex[:12]
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    try:
        known = _known_saps(c)
        # آخر رفع يكسب: نحذف سجلات الموظف المتداخلة زمنيًا مع الفترة الجديدة ثم ندرج
        for sap, _n, _s, d_from, d_to in parsed:
            c.execute(
                f"DELETE FROM member_shifts WHERE sap_id = {ph} AND NOT (to_date < {ph} OR from_date > {ph})",
                (sap, d_from, d_to),
            )
        for sap, name, shift, d_from, d_to in parsed:
            c.execute(
                f"INSERT INTO member_shifts (sap_id, name, shift, from_date, to_date, batch_id) VALUES ({ph},{ph},{ph},{ph},{ph},{ph})",
                (sap, name, shift, d_from, d_to, batch),
            )
        c.execute(
            f"INSERT INTO status_uploads (batch_id, kind, filename, rows_count, uploaded_by) VALUES ({ph},{ph},{ph},{ph},{ph})",
            (batch, "shifts", file.filename or "", len(parsed), str(admin.get("sap_id", ""))),
        )

        per_member: Dict[str, List] = {}
        for sap, _n, shift, d_from, d_to in parsed:
            per_member.setdefault(sap, []).append((d_from, d_to, shift))
        for sap, items in per_member.items():
            if sap not in known:
                continue
            items.sort()
            d_from, d_to, shift = items[-1]
            create_notification(
                c, is_pg, sap,
                f"ورديتك من {d_from} إلى {d_to}: {shift}",
                "تم تحديث جدول ورديتك. التفاصيل في صفحتك الشخصية.",
                "profile",
            )

        conn.commit()
    finally:
        conn.close()

    unknown = sorted({sap for sap, _n, _s, _f, _t in parsed} - known)
    return {
        "ok": True,
        "rows": len(parsed),
        "members": len(per_member),
        "skipped_errors": errors[:10],
        "unknown_saps": unknown,
    }


# ==================== استعلامات الإدارة ====================

@router.get("/api/admin/work-status/leaves")
def admin_list_leaves(from_date: str = "", to_date: str = "", admin: Dict = Depends(get_current_admin)):
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    try:
        today = cairo_today().isoformat()
        d_from = from_date or today
        d_to = to_date or (cairo_today() + timedelta(days=14)).isoformat()
        c.execute(
            f"""SELECT id, sap_id, name, leave_type, leave_date FROM member_leaves
                WHERE leave_date >= {ph} AND leave_date <= {ph}
                ORDER BY leave_date, name""",
            (d_from, d_to),
        )
        rows = [
            {"id": r[0], "sap_id": r[1], "name": r[2], "leave_type": r[3], "leave_date": r[4]}
            for r in c.fetchall()
        ]
        return {"from_date": d_from, "to_date": d_to, "leaves": rows}
    finally:
        conn.close()


@router.delete("/api/admin/work-status/leaves/{row_id}")
def admin_delete_leave(row_id: int, admin: Dict = Depends(get_current_admin)):
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    try:
        c.execute(f"DELETE FROM member_leaves WHERE id = {ph}", (row_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@router.get("/api/admin/work-status/shifts")
def admin_list_shifts(admin: Dict = Depends(get_current_admin)):
    conn, is_pg = get_db()
    c = conn.cursor()
    try:
        c.execute(
            """SELECT id, sap_id, name, shift, from_date, to_date FROM member_shifts
               ORDER BY from_date DESC, name"""
        )
        rows = [
            {"id": r[0], "sap_id": r[1], "name": r[2], "shift": r[3], "from_date": r[4], "to_date": r[5]}
            for r in c.fetchall()
        ]
        return {"shifts": rows}
    finally:
        conn.close()


@router.delete("/api/admin/work-status/shifts/{row_id}")
def admin_delete_shift(row_id: int, admin: Dict = Depends(get_current_admin)):
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    try:
        c.execute(f"DELETE FROM member_shifts WHERE id = {ph}", (row_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@router.get("/api/admin/work-status/day")
def admin_day_overview(day: str = "", admin: Dict = Depends(get_current_admin)):
    """نظرة يوم واحد: كل المستخدمين المسجلين وحالة كل منهم وورديته في ذلك اليوم."""
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    try:
        d = day or cairo_today().isoformat()
        c.execute("SELECT sap_id, name, department FROM users ORDER BY name")
        users = c.fetchall()
        c.execute(f"SELECT sap_id, leave_type FROM member_leaves WHERE leave_date = {ph}", (d,))
        leave_map = {str(r[0]): r[1] for r in c.fetchall()}
        c.execute(
            f"""SELECT sap_id, shift FROM member_shifts
                WHERE from_date <= {ph} AND to_date >= {ph}
                ORDER BY created_at DESC""",
            (d, d),
        )
        shift_map = {}
        for r in c.fetchall():
            shift_map.setdefault(str(r[0]), r[1])
        out = []
        for sap, name, dept in users:
            sap = str(sap)
            shift = shift_map.get(sap, "")
            leave = leave_map.get(sap)
            if leave:
                status = leave
            else:
                wd = date.fromisoformat(d).weekday()
                if wd == 4:
                    status = OFFICIAL_OFF
                elif wd == 5 and (not shift or shift == "صباحية"):
                    status = OFFICIAL_OFF
                else:
                    status = "شغال"
            out.append({
                "sap_id": sap,
                "name": name,
                "department": dept,
                "status": status,
                "shift": shift,
            })
        return {"date": d, "members": out}
    finally:
        conn.close()


OFFICIAL_OFF = "إجازة رسمية"

SET_STATUS_CHOICES = ("شغال", "مخططة", "بالخصم", "تلقائي")


@router.post("/api/admin/work-status/set-status")
def admin_set_status(
    sap_id: str = Form(...),
    from_date: str = Form(...),
    to_date: str = Form(""),
    status: str = Form(""),
    shift: str = Form(""),
    notify: str = Form("1"),
    admin: Dict = Depends(require_permission("users")),
):
    """تعديل حالة فرد من شاشة الحالة والورديات: شغال / مخططة / بالخصم / تلقائي (حذف السجل الصريح).
    تغيير الحالة يحفظ سجلًا صريحًا في member_leaves بنفس منطق رفع الإكسل (الأحدث يكسب)،
    ولا يؤثر على التقييم أو الجزاءات (لا يوجد ربط لها بالإجازات)."""
    status = (status or "").strip()
    shift = (shift or "").strip()
    if status and status not in SET_STATUS_CHOICES:
        raise HTTPException(status_code=400, detail="الحالة لازم تكون: شغال أو مخططة أو بالخصم أو تلقائي.")
    if shift and shift not in SHIFT_TYPES:
        raise HTTPException(status_code=400, detail="الوردية لازم تكون: صباحية أو مسائية أو ليلية.")
    if not status and not shift:
        raise HTTPException(status_code=400, detail="اختر حالة جديدة أو وردية جديدة.")
    try:
        d1 = date.fromisoformat((from_date or "").strip())
        d2 = date.fromisoformat((to_date or "").strip() or from_date.strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="التاريخ غير صحيح.")
    if d2 < d1:
        raise HTTPException(status_code=400, detail="تاريخ النهاية قبل البداية.")
    if (d2 - d1).days > 30:
        raise HTTPException(status_code=400, detail="الحد الأقصى 31 يومًا في المرة الواحدة.")
    sap = (sap_id or "").strip()
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    try:
        c.execute(f"SELECT name FROM users WHERE sap_id = {ph}", (sap,))
        u = c.fetchone()
        if not u:
            raise HTTPException(status_code=404, detail="المشترك غير موجود.")
        name = u[0] or ""
        days = []
        d = d1
        while d <= d2:
            days.append(d.isoformat())
            d += timedelta(days=1)
        # الوردية أولًا (لأن قاعدة السبت تعتمد عليها). نقتطع/نقسّم الفترات المتداخلة بدل حذفها كاملة.
        if shift:
            f_iso, t_iso = days[0], ("2099-12-31" if not (to_date or "").strip() else days[-1])
            c.execute(
                f"SELECT id, name, shift, from_date, to_date, batch_id FROM member_shifts WHERE sap_id = {ph} AND NOT (to_date < {ph} OR from_date > {ph})",
                (sap, f_iso, t_iso),
            )
            for rid, rname, rshift, rf, rt, rb in c.fetchall():
                c.execute(f"DELETE FROM member_shifts WHERE id = {ph}", (rid,))
                if rf < f_iso:
                    left_to = (date.fromisoformat(f_iso) - timedelta(days=1)).isoformat()
                    c.execute(
                        f"INSERT INTO member_shifts (sap_id, name, shift, from_date, to_date, batch_id) VALUES ({ph},{ph},{ph},{ph},{ph},{ph})",
                        (sap, rname, rshift, rf, left_to, rb),
                    )
                if rt > t_iso:
                    right_from = (date.fromisoformat(t_iso) + timedelta(days=1)).isoformat()
                    c.execute(
                        f"INSERT INTO member_shifts (sap_id, name, shift, from_date, to_date, batch_id) VALUES ({ph},{ph},{ph},{ph},{ph},{ph})",
                        (sap, rname, rshift, right_from, rt, rb),
                    )
            c.execute(
                f"INSERT INTO member_shifts (sap_id, name, shift, from_date, to_date, batch_id) VALUES ({ph},{ph},{ph},{ph},{ph},{ph})",
                (sap, name, shift, f_iso, t_iso, "manual"),
            )
            if notify == "1":
                rng = f"من {f_iso}" + (f" إلى {t_iso}" if t_iso != "2099-12-31" else " حتى إشعار آخر")
                create_notification(c, is_pg, sap, f"ورديتك {rng}: {shift}", "عدّلت الإدارة وردية عملك. التفاصيل في صفحتك الشخصية.", "profile")
        results = []
        for iso in (days if status else []):
            c.execute(f"DELETE FROM member_leaves WHERE sap_id = {ph} AND leave_date = {ph}", (sap, iso))
            if status == "تلقائي":
                eff = _resolve_status(c, is_pg, sap, iso, None)
            elif status == "شغال" and _weekend_default(c, is_pg, sap, iso) is None:
                eff = "شغال"  # يوم عمل عادي أصلًا: لا حاجة لسجل صريح
            else:
                c.execute(
                    f"INSERT INTO member_leaves (sap_id, name, leave_type, leave_date, batch_id) VALUES ({ph},{ph},{ph},{ph},{ph})",
                    (sap, name, status, iso, "manual"),
                )
                eff = status
            results.append((iso, eff))
        eff_set = {e for _i, e in results}
        if notify == "1" and results:
            if len(results) == 1:
                iso, eff = results[0]
                title = f"حالتك يوم {iso}: " + ("شغال" if eff == "شغال" else (eff if eff == OFFICIAL_OFF else f"إجازة {eff}"))
                body = "عدّلت الإدارة حالتك في هذا اليوم."
            else:
                title = f"تم تعديل حالتك من {results[0][0]} إلى {results[-1][0]}"
                body = "الحالة الجديدة: " + "، ".join(sorted(eff_set)) + ". التفاصيل في صفحتك الشخصية."
            create_notification(c, is_pg, sap, title, body, "profile")
        c.execute(
            f"INSERT INTO status_uploads (batch_id, kind, filename, rows_count, uploaded_by) VALUES ({ph},{ph},{ph},{ph},{ph})",
            ("manual", "manual-status", f"{sap}:{status or '-'}:{shift or '-'}:{days[0]}..{days[-1]}", len(days), str(admin.get("sap_id", ""))),
        )
        conn.commit()
        return {"ok": True, "days": len(days), "effective": [{"date": i, "status": e} for i, e in results], "shift": shift, "notified": notify == "1"}
    finally:
        conn.close()


# ==================== واجهة الموظف ====================

def _weekend_default(c, is_pg: bool, sap: str, d_iso: str) -> Optional[str]:
    """قواعد عطلة الأسبوع المعتمدة: الجمعة إجازة رسمية للجميع؛ السبت إجازة رسمية
    للوردية الأولى (الصباحية — ومن لا وردية مسجلة له يُعامل معاملتها)، بينما
    الورديتان الثانية والثالثة أيام عمل عادية. يرجع None لو اليوم عمل عادي."""
    wd = date.fromisoformat(d_iso).weekday()  # الاثنين=0 ... الجمعة=4، السبت=5
    if wd == 4:
        return OFFICIAL_OFF
    if wd == 5:
        sh = _member_shift_for(c, is_pg, sap, d_iso)
        if ((sh or {}).get("shift") or "صباحية") == "صباحية":
            return OFFICIAL_OFF
    return None


def _resolve_status(c, is_pg: bool, sap: str, d_iso: str, leave_type: Optional[str]) -> str:
    """الحالة النهائية ليوم: السجل الصريح (بما فيه «شغال» الاستثنائي) يكسب،
    ثم قاعدة عطلة الأسبوع، ثم الافتراضي شغال."""
    if leave_type:
        return leave_type
    return _weekend_default(c, is_pg, sap, d_iso) or "شغال"

def _member_status_map(c, is_pg: bool, sap: str, d_from: str, d_to: str) -> Dict[str, str]:
    ph = _ph(is_pg)
    c.execute(
        f"SELECT leave_date, leave_type FROM member_leaves WHERE sap_id = {ph} AND leave_date >= {ph} AND leave_date <= {ph}",
        (sap, d_from, d_to),
    )
    leaves = {r[0]: r[1] for r in c.fetchall()}
    out = {}
    d, end = date.fromisoformat(d_from), date.fromisoformat(d_to)
    while d <= end:
        iso = d.isoformat()
        out[iso] = _resolve_status(c, is_pg, sap, iso, leaves.get(iso))
        d += timedelta(days=1)
    return out


def _member_shift_for(c, is_pg: bool, sap: str, d: str) -> Optional[Dict[str, str]]:
    """وردية الموظف في يوم معين؛ الأحدث رفعًا يكسب، وتظل آخر وردية سارية عند غياب رفع جديد."""
    ph = _ph(is_pg)
    c.execute(
        f"""SELECT shift, from_date, to_date FROM member_shifts
            WHERE sap_id = {ph} AND from_date <= {ph} AND to_date >= {ph}
            ORDER BY created_at DESC LIMIT 1""",
        (sap, d, d),
    )
    r = c.fetchone()
    if r:
        return {"shift": r[0], "from_date": r[1], "to_date": r[2]}
    # لا فترة تغطي اليوم: ارجع لآخر وردية مسجلة على الإطلاق (تظل سارية حتى رفع جديد)
    c.execute(
        f"""SELECT shift, from_date, to_date FROM member_shifts
            WHERE sap_id = {ph} ORDER BY to_date DESC, created_at DESC LIMIT 1""",
        (sap,),
    )
    r = c.fetchone()
    if r:
        return {"shift": r[0], "from_date": r[1], "to_date": r[2], "carried": True}
    return None


def _iso_week_bounds(d: date):
    start = d - timedelta(days=d.weekday())
    return start, start + timedelta(days=6)


@router.get("/api/work-status/me")
def my_work_status(user: Dict = Depends(get_current_user)):
    sap = str(user.get("sap_id", ""))
    conn, is_pg = get_db()
    c = conn.cursor()
    try:
        today = cairo_today()
        tomorrow = today + timedelta(days=1)
        horizon = today + timedelta(days=14)
        statuses = _member_status_map(c, is_pg, sap, today.isoformat(), horizon.isoformat())

        def _status(d: date) -> str:
            return statuses[d.isoformat()]

        # حالة الغد لا تظهر للأفراد قبل ساعة الإتاحة (الافتراضي 2:00 م بتوقيت القاهرة)؛
        # قبلها تظهر «قيد التحديد» بدل الحالة الفعلية، والأدمن يعدّل براحته.
        released = cairo_now().hour >= get_tomorrow_notify_hour(c, is_pg)
        PENDING = "قيد التحديد"

        def _shown(d: date) -> str:
            if d == tomorrow and not released:
                return PENDING
            return _status(d)

        days = [
            {"date": (today + timedelta(days=i)).isoformat(),
             "status": _shown(today + timedelta(days=i))}
            for i in range(15)
        ]

        w_start, w_end = _iso_week_bounds(today)
        nw_start, nw_end = w_start + timedelta(days=7), w_end + timedelta(days=7)
        shift_now = _member_shift_for(c, is_pg, sap, today.isoformat())
        # وردية الأسبوع القادم: منتصف الأسبوع القادم كي تلتقط الفترات الجزئية
        shift_next = _member_shift_for(c, is_pg, sap, (nw_start + timedelta(days=3)).isoformat())

        return {
            "today": {"date": today.isoformat(), "status": _status(today)},
            "tomorrow": {"date": tomorrow.isoformat(), "status": _shown(tomorrow), "released": released,
                         "release_hour": get_tomorrow_notify_hour(c, is_pg)},
            "days": days,
            "shift_current_week": shift_now,
            "shift_next_week": shift_next,
            "current_week": {"from": w_start.isoformat(), "to": w_end.isoformat()},
            "next_week": {"from": nw_start.isoformat(), "to": nw_end.isoformat()},
        }
    finally:
        conn.close()


# ==================== الإشعار اليومي بحالة الغد ====================

DEFAULT_TOMORROW_HOUR = 14  # 2:00 م بتوقيت القاهرة
_V6_DONE = {"day": ""}


def get_tomorrow_notify_hour(c, is_pg) -> int:
    try:
        ph = _ph(is_pg)
        c.execute(f"SELECT v FROM app_meta WHERE k = {ph}", ("tomorrow_notify_hour",))
        row = c.fetchone()
        if row and str(row[0]).isdigit() and 0 <= int(row[0]) <= 23:
            return int(row[0])
    except Exception:
        pass
    return DEFAULT_TOMORROW_HOUR


@router.get("/api/admin/tomorrow-notify-hour")
async def get_notify_hour(admin=Depends(require_permission("users"))):
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        return {"hour": get_tomorrow_notify_hour(c, is_pg), "default": DEFAULT_TOMORROW_HOUR}
    finally:
        conn.close()


@router.post("/api/admin/tomorrow-notify-hour")
async def set_notify_hour(hour: int = Form(...), admin=Depends(require_permission("users"))):
    if hour < 0 or hour > 23:
        raise HTTPException(status_code=400, detail="الساعة لازم تكون من 0 إلى 23.")
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        ph = _ph(is_pg)
        c.execute(
            f"INSERT INTO app_meta (k, v) VALUES ({ph}, {ph}) ON CONFLICT (k) DO UPDATE SET v = {ph}",
            ("tomorrow_notify_hour", str(hour), str(hour)),
        )
        conn.commit()
    finally:
        conn.close()
    return {"status": "success", "hour": hour}


def maybe_v6_daily():
    """تُستدعى من serve_home: تُشعر كل موظف بحالة الغد (شغال / إجازة)، مرة واحدة يوميًا،
    وبعد ساعة الإرسال (الافتراضي 2:00 م بتوقيت القاهرة) وليس من منتصف الليل."""
    try:
        now = cairo_now()
        today_key = now.date().isoformat()
        if _V6_DONE["day"] == today_key:
            return
        conn, is_pg = get_db()
        c = conn.cursor()
        ph = _ph(is_pg)
        if now.hour < get_tomorrow_notify_hour(c, is_pg):
            conn.close()
            return
        _V6_DONE["day"] = today_key
        tomorrow = (now.date() + timedelta(days=1)).isoformat()

        c.execute("SELECT sap_id FROM users")
        saps = [str(r[0]) for r in c.fetchall()]
        c.execute(f"SELECT sap_id, leave_type FROM member_leaves WHERE leave_date = {ph}", (tomorrow,))
        leave_map = {str(r[0]): r[1] for r in c.fetchall()}

        # استعلام واحد لكل من أُرسل له إشعار الغد بدل استعلام لكل موظف
        c.execute(
            f"SELECT DISTINCT sap_id FROM notifications WHERE title LIKE {ph}",
            (f"حالة الغد {tomorrow}%",),
        )
        already = {str(r[0]) for r in c.fetchall()}

        sent = 0
        for sap in saps:
            if sap in already:
                continue
            status = _resolve_status(c, is_pg, sap, tomorrow, leave_map.get(sap))
            if status == "شغال":
                title = f"حالة الغد {tomorrow}: شغال"
                body = "غدًا يوم عمل عادي. تفاصيل ورديتك في صفحتك الشخصية."
            elif status == OFFICIAL_OFF:
                title = f"حالة الغد {tomorrow}: إجازة رسمية"
                body = "غدًا إجازة رسمية. بالتوفيق."
            else:
                title = f"حالة الغد {tomorrow}: إجازة {status}"
                body = "غدًا إجازة مسجلة لك. بالتوفيق."
            create_notification(c, is_pg, sap, title, body, "profile")
            sent += 1
        if sent:
            conn.commit()
        conn.close()
    except Exception as e:
        print(f"v6 daily exception: {e}")
