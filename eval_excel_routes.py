"""رفع تقييم الفريق الشهري بملف Excel (بديل/إضافة للتسجيل اليدوي فرد فرد).

- قالب جاهز: أعضاء الفريق + بنود التقييم الفعّالة (بحدودها القصوى) + ملاحظة عامة.
- معاينة قبل الحفظ مع تحقق كامل برسائل عربية، ولا يُحفظ شيء لو فيه أخطاء.
- الحفظ بنفس منطق التسجيل اليدوي (upsert لكل فريق+عضو+فترة، حالة «بانتظار الاعتماد»، احترام قفل الفترة)
  في معاملة واحدة، مع إشعار واحد مجمّع للإدارة.
- القائد لفريقه فقط.
"""

import io
import re
from typing import Dict, List

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from eval_routes import _fetch_active_criteria, _user_is_team_leader, ensure_period_open
from shared import get_current_user, get_db, notify_all_admins

router = APIRouter()

MAX_FILE_BYTES = 2 * 1024 * 1024
PERIOD_RE = re.compile(r"^\d{4}-\d{2}$")


def _ph(is_pg):
    return "%s" if is_pg else "?"


def _norm(s) -> str:
    t = str(s or "").strip()
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"[\u064B-\u0652\u0640]", "", t)
    t = t.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ى", "ي").replace("ة", "ه")
    return t.lower()


def _col_title(cr) -> str:
    mx = cr["max_score"]
    mx = int(mx) if float(mx).is_integer() else mx
    return f"{cr['title']} (من {mx})"


def _team_members(c, is_pg, team_id):
    ph = _ph(is_pg)
    c.execute(
        f"""SELECT u.sap_id, u.name FROM user_teams ut JOIN users u ON u.sap_id = ut.sap_id
            WHERE ut.team_id = {ph} ORDER BY u.name ASC""",
        (team_id,),
    )
    return [(str(r[0]), r[1] or "") for r in c.fetchall()]


def _check_leader(c, is_pg, user, team_id):
    if not _user_is_team_leader(c, is_pg, str(user.get("sap_id")), team_id):
        raise HTTPException(status_code=403, detail="رفع تقييم الفريق متاح لقائد الفريق فقط.")


def _check_period(period: str):
    if not PERIOD_RE.match(period or ""):
        raise HTTPException(status_code=400, detail="فترة التقييم غير صحيحة (الصيغة المتوقعة: 2026-11).")


@router.get("/api/user/eval/leader/team/{team_id}/excel-template")
async def excel_template(team_id: int, period: str = "", user: Dict[str, object] = Depends(get_current_user)):
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        _check_leader(c, is_pg, user, team_id)
        criteria = _fetch_active_criteria(c, is_pg)
        if not criteria:
            raise HTTPException(status_code=400, detail="لا توجد بنود تقييم فعّالة بعد. راجع الإدارة.")
        members = [m for m in _team_members(c, is_pg, team_id) if m[0] != str(user.get("sap_id"))]
        c.execute(f"SELECT name FROM teams WHERE id = {_ph(is_pg)}", (team_id,))
        row = c.fetchone()
        team_name = row[0] if row else "الفريق"
    finally:
        conn.close()

    wb = Workbook()
    ws = wb.active
    ws.title = "التقييم"
    ws.sheet_view.rightToLeft = True
    headers = (["الرقم الساب (SAP)", "الاسم"] + [_col_title(cr) for cr in criteria]
               + [f"ملاحظة: {cr['title']}" for cr in criteria] + ["ملاحظة عامة (اختياري)"])
    ws.append(headers)
    head_fill = PatternFill("solid", fgColor="1E3A8A")
    for i, _h in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=i)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = 14 if i != 2 else 26
        if i > 2 + len(criteria):
            ws.column_dimensions[get_column_letter(i)].width = 24
    ws.row_dimensions[1].height = 48
    ws.column_dimensions[get_column_letter(len(headers))].width = 30
    for sap, name in members:
        ws.append([sap, name] + [None] * (2 * len(criteria) + 1))
    for r in range(2, len(members) + 2):
        ws.cell(row=r, column=1).number_format = "@"
    ws.freeze_panes = "C2"

    info = wb.create_sheet("تعليمات")
    info.sheet_view.rightToLeft = True
    info.column_dimensions["A"].width = 90
    lines = [
        f"قالب تقييم فريق: {team_name}" + (f" — فترة {period}" if period else ""),
        "املأ درجة كل عضو لكل بند (من 0 إلى الحد الأقصى المكتوب في عنوان العمود). لا تغيّر عناوين الأعمدة ولا الرقم الساب.",
        "صف عضو فارغ تمامًا يُتجاهل (لا يُقيَّم). يمكنك ترك بعض البنود فارغة (تقييم جزئي) وسيُحسب الإجمالي من البنود المملوءة فقط.",
        "لا يوجد صف لك (لا يمكنك تقييم نفسك). التقييم يُرسل بحالة «بانتظار اعتماد الإدارة» مثل التسجيل اليدوي.",
        "المخالفات تُسجَّل من الشاشة يدويًا. لكل بند عمود «ملاحظة: اسم البند» اختياري، وفي آخر الملف ملاحظة عامة اختيارية لكل عضو.",
        "البنود الفعّالة حاليًا:",
    ] + [f"- {_col_title(cr)}" for cr in criteria]
    for ln in lines:
        info.append([ln])

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=\"team-eval-template.xlsx\""},
    )


def _parse(raw: bytes, criteria, members, leader_sap):
    """يرجع (rows, errors, warnings). rows جاهزة للحفظ لو errors فارغة."""
    errors: List[str] = []
    warnings: List[str] = []
    rows: List[Dict[str, object]] = []
    try:
        wb = load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        ws = wb["التقييم"] if "التقييم" in wb.sheetnames else wb.worksheets[0]
        data = list(ws.iter_rows(values_only=True))
    except Exception:
        return [], ["تعذّر قراءة الملف. تأكد إنه ملف Excel بصيغة xlsx (حمّل القالب من نفس الصفحة)."], []
    if not data:
        return [], ["الملف فارغ."], []

    header = [str(h).strip() if h is not None else "" for h in data[0]]
    hn = [_norm(h) for h in header]

    def find(pred):
        for i, h in enumerate(hn):
            if pred(h):
                return i
        return None

    sap_i = find(lambda h: "الساب" in h or h == "sap" or "sap" in h)
    name_i = find(lambda h: h == "الاسم")
    note_i = find(lambda h: h.startswith("ملاحظه عامه"))
    if sap_i is None:
        return [], ["عمود «الرقم الساب (SAP)» غير موجود. استخدم القالب كما هو."], []
    crit_idx = {}
    for cr in criteria:
        t = _norm(cr["title"])
        idx = find(lambda h, t=t: h == t or h.startswith(t + " ("))
        if idx is None:
            errors.append(f"عمود البند «{cr['title']}» غير موجود في الملف.")
        else:
            crit_idx[cr["id"]] = idx
    note_idx = {}
    for cr in criteria:
        nt = _norm("ملاحظة: " + str(cr["title"]))
        j = find(lambda h, nt=nt: h == nt)
        if j is not None:
            note_idx[cr["id"]] = j
    if errors:
        errors.append("حمّل القالب الحالي من نفس الصفحة (البنود الفعّالة قد تكون اتغيّرت).")
        return [], errors, []

    by_sap = {sap: name for sap, name in members}
    seen = set()
    for n, r in enumerate(data[1:], start=2):
        r = list(r) + [None] * (len(header) - len(r))
        sap_raw = r[sap_i]
        sap = str(int(sap_raw)) if isinstance(sap_raw, float) and float(sap_raw).is_integer() else str(sap_raw or "").strip()
        vals = {cid: r[i] for cid, i in crit_idx.items()}
        if not sap and all(v in (None, "") for v in vals.values()):
            continue  # صف فاضي تمامًا
        if not sap:
            errors.append(f"صف {n}: الرقم الساب فارغ.")
            continue
        if sap == leader_sap:
            warnings.append(f"صف {n}: تم تجاهل صفك (لا يمكنك تقييم نفسك).")
            continue
        if sap not in by_sap:
            errors.append(f"صف {n}: الرقم الساب {sap} ليس ضمن هذا الفريق.")
            continue
        if sap in seen:
            errors.append(f"صف {n}: العضو {by_sap[sap]} ({sap}) مكرر في الملف.")
            continue
        seen.add(sap)
        if name_i is not None and r[name_i] not in (None, "") and _norm(r[name_i]) != _norm(by_sap[sap]):
            errors.append(f"صف {n}: الاسم «{r[name_i]}» لا يطابق اسم العضو صاحب الرقم {sap} في الفريق («{by_sap[sap]}»).")
            continue
        filled = {cid: v for cid, v in vals.items() if v not in (None, "")}
        if not filled:
            warnings.append(f"{by_sap[sap]} ({sap}): صف بلا درجات، لن يُقيَّم.")
            continue
        row_err = False
        scores = []
        total = 0.0
        total_max = 0.0
        for cr in criteria:
            v = vals[cr["id"]]
            mx = float(cr["max_score"] or 10)
            if v in (None, ""):
                continue  # درجة جزئية مسموحة زي التسجيل اليدوي
            if isinstance(v, bool):
                errors.append(f"{by_sap[sap]} ({sap}) صف {n}: قيمة غير صالحة في «{cr['title']}».")
                row_err = True
                continue
            try:
                f = float(str(v).replace(",", ".").strip()) if not isinstance(v, (int, float)) else float(v)
            except ValueError:
                errors.append(f"{by_sap[sap]} ({sap}) صف {n}: قيمة غير رقمية «{v}» في «{cr['title']}».")
                row_err = True
                continue
            if f < 0 or f > mx:
                errors.append(f"{by_sap[sap]} ({sap}) صف {n}: درجة «{cr['title']}» = {f:g} خارج المسموح (0 إلى {mx:g}).")
                row_err = True
                continue
            cn = r[note_idx[cr["id"]]] if cr["id"] in note_idx else None
            cn = str(cn).strip()[:500] if cn not in (None, "") else ""
            scores.append({"criteria_id": cr["id"], "score": f, "note": cn})
            total += f
            total_max += mx
        if row_err:
            continue
        note = str(r[note_i]).strip() if note_i is not None and r[note_i] not in (None, "") else ""
        rows.append({
            "sap_id": sap, "name": by_sap[sap], "scores": scores, "general_note": note[:500],
            "total_score": total, "total_max": total_max,
            "total_pct": round(total / total_max * 100, 1) if total_max else None,
        })
    if not rows and not errors:
        errors.append("لا يوجد أي عضو بدرجات في الملف.")
    unevaluated = [f"{nm} ({s})" for s, nm in members if s != leader_sap and s not in seen]
    if unevaluated and rows:
        warnings.append("أعضاء غير موجودين في الملف (لن يتغيّر تقييمهم): " + "، ".join(unevaluated))
    return rows, errors, warnings


async def _read_and_parse(team_id, period, file, user):
    _check_period(period)
    raw = await file.read()
    if len(raw) > MAX_FILE_BYTES:
        raise HTTPException(status_code=400, detail="حجم الملف كبير (الحد 2 ميجا).")
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        _check_leader(c, is_pg, user, team_id)
        criteria = _fetch_active_criteria(c, is_pg)
        if not criteria:
            raise HTTPException(status_code=400, detail="لا توجد بنود تقييم فعّالة بعد. راجع الإدارة.")
        members = _team_members(c, is_pg, team_id)
        rows, errors, warnings = _parse(raw, criteria, members, str(user.get("sap_id")))
        return conn, is_pg, c, criteria, rows, errors, warnings
    except Exception:
        conn.close()
        raise


@router.post("/api/user/eval/leader/team/{team_id}/excel-preview")
async def excel_preview(
    team_id: int, period: str = Form(...), file: UploadFile = File(...),
    user: Dict[str, object] = Depends(get_current_user),
):
    conn, is_pg, c, criteria, rows, errors, warnings = await _read_and_parse(team_id, period, file, user)
    try:
        locked = None
        try:
            ensure_period_open(c, is_pg, period)
        except HTTPException as e:
            locked = e.detail
        if locked:
            errors.append(locked)
    finally:
        conn.close()
    titles = {cr["id"]: cr["title"] for cr in criteria}
    return {
        "ok": not errors, "errors": errors, "warnings": warnings,
        "criteria": [{"id": cr["id"], "title": cr["title"], "max": cr["max_score"]} for cr in criteria],
        "rows": [{**r, "scores": {str(s["criteria_id"]): s["score"] for s in r["scores"]}} for r in rows],
        "count": len(rows),
    }


@router.post("/api/user/eval/leader/team/{team_id}/excel-commit")
async def excel_commit(
    team_id: int, period: str = Form(...), file: UploadFile = File(...),
    user: Dict[str, object] = Depends(get_current_user),
):
    conn, is_pg, c, criteria, rows, errors, warnings = await _read_and_parse(team_id, period, file, user)
    ph = _ph(is_pg)
    try:
        if errors:
            raise HTTPException(status_code=400, detail="الملف فيه أخطاء، لم يُحفظ شيء:\n" + "\n".join(errors[:15]))
        ensure_period_open(c, is_pg, period)
        leader = str(user.get("sap_id"))
        for r in rows:
            c.execute(
                f"SELECT id FROM evaluations WHERE team_id = {ph} AND member_sap_id = {ph} AND period_label = {ph}",
                (team_id, r["sap_id"], period),
            )
            ex = c.fetchone()
            if ex:
                eval_id = ex[0]
                c.execute(
                    f"UPDATE evaluations SET evaluator_sap_id = {ph}, general_note = {ph}, total_pct = {ph}, total_score = {ph}, total_max = {ph}, status = 'pending_review', review_note = '', reviewed_by = '', reviewed_at = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = {ph}",
                    (leader, r["general_note"], r["total_pct"], r["total_score"], r["total_max"], eval_id),
                )
                c.execute(f"DELETE FROM evaluation_items WHERE evaluation_id = {ph}", (eval_id,))
            else:
                q = (f"INSERT INTO evaluations (team_id, member_sap_id, evaluator_sap_id, period_label, general_note, total_pct, total_score, total_max, status) VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},'pending_review')"
                     + (" RETURNING id" if is_pg else ""))
                c.execute(q, (team_id, r["sap_id"], leader, period, r["general_note"], r["total_pct"], r["total_score"], r["total_max"]))
                eval_id = c.fetchone()[0] if is_pg else c.lastrowid
            for s in r["scores"]:
                c.execute(
                    f"INSERT INTO evaluation_items (evaluation_id, criteria_id, score, note) VALUES ({ph},{ph},{ph},{ph})",
                    (eval_id, s["criteria_id"], s["score"], s.get("note", "")),
                )
        c.execute(f"SELECT name FROM teams WHERE id = {ph}", (team_id,))
        t = c.fetchone()
        notify_all_admins(
            c, is_pg, "تقييمات جديدة بانتظار الاعتماد",
            f"قائد {t[0] if t else 'الفريق'} رفع تقييم {len(rows)} عضو لفترة {period} (ملف Excel). راجعها من تبويب «بنود تقييم الأعضاء».",
            "admin-tab-eval-criteria",
        )
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise HTTPException(status_code=500, detail="حدث خطأ أثناء الحفظ، لم يُحفظ شيء. حاول مرة أخرى.")
    finally:
        conn.close()
    return {"message": f"تم حفظ تقييم {len(rows)} عضو — بانتظار اعتماد الإدارة ليظهر للأعضاء.", "saved": len(rows), "warnings": warnings}
