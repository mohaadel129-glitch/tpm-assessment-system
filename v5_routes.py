"""وحدة الحزمة الخامسة (v5): التقارير الإدارية الشهرية، تصدير Excel، مقارنة الفرق وترتيب
الأعضاء، شهادة عضو الشهر التلقائية، تذكير نهاية الشهر للقادة، فجوة الذاتي/القائد في PDF،
دورة اعتماد التقييمات من الإدارة، ربط المخالفات المتكررة بخطط تطوير، قفل الفترات والأرشيف
السنوي، إشعارات Push (PWA)، ومؤشر صحة TPM المركّب لكل فريق."""

import io
import json
import os
from datetime import datetime
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import StreamingResponse

import shared
import site_config
from shared import (
    create_notification,
    get_current_user,
    get_db,
    notify_all_admins,
    require_permission,
)
from eval_routes import (
    _EVAL_SELECT,
    _evaluation_with_items,
    _period_locked,
    _user_is_team_leader,
    _ar,
    _register_ar_font,
    _AR_FONT,
)

router = APIRouter()

# مستويات المهارات النصية → رقم (لحساب مكوّن المهارات في مؤشر الصحة)
def _level_num(text) -> int:
    if not text:
        return 0
    for n in (4, 3, 2, 1):
        if f"المستوى {n}" in str(text):
            return n
    return 0


def _ph(is_pg: bool) -> str:
    return "%s" if is_pg else "?"


# ==================== تهيئة جداول الحزمة الخامسة ====================

def init_v5_tables(c, is_pg: bool, id_type: str, ts_default: str):
    """تُستدعى من init_db_tables في app.py — تنشئ جداول v5 وتضيف أعمدة الاعتماد على
    الجداول القديمة دون فقدان بيانات."""
    # أعمدة دورة الاعتماد على جدول التقييمات (القيمة الافتراضية approved تحافظ على
    # التقييمات الحالية معتمدة؛ التقييمات الجديدة تُدرج صراحة كـ pending_review)
    for col, coldef in [
        ("status", "TEXT DEFAULT 'approved'"),
        ("review_note", "TEXT DEFAULT ''"),
        ("reviewed_by", "TEXT DEFAULT ''"),
        ("reviewed_at", "TIMESTAMP NULL"),
    ]:
        try:
            if is_pg:
                c.execute(f"ALTER TABLE evaluations ADD COLUMN IF NOT EXISTS {col} {coldef}")
            else:
                c.execute("PRAGMA table_info(evaluations)")
                cols = [r[1] for r in c.fetchall()]
                if col not in cols:
                    c.execute(f"ALTER TABLE evaluations ADD COLUMN {col} {coldef}")
        except Exception:
            pass

    c.execute(f"""CREATE TABLE IF NOT EXISTS eval_period_locks (
        period_label TEXT PRIMARY KEY,
        locked_by TEXT DEFAULT '',
        locked_at TIMESTAMP DEFAULT {ts_default}
    )""")

    c.execute(f"""CREATE TABLE IF NOT EXISTS development_actions (
        id {id_type},
        member_sap_id TEXT NOT NULL,
        team_id INTEGER NOT NULL,
        criteria_id INTEGER,
        violation_record_id INTEGER,
        period_label TEXT DEFAULT '',
        action_text TEXT DEFAULT '',
        status TEXT DEFAULT 'open',
        created_at TIMESTAMP DEFAULT {ts_default},
        done_at TIMESTAMP NULL,
        done_by TEXT DEFAULT ''
    )""")

    c.execute(f"""CREATE TABLE IF NOT EXISTS push_subscriptions (
        id {id_type},
        sap_id TEXT NOT NULL,
        endpoint TEXT NOT NULL UNIQUE,
        p256dh TEXT DEFAULT '',
        auth TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT {ts_default}
    )""")





# ==================== دورة اعتماد التقييمات (الإدارة / مكتب TPM) ====================

@router.get("/api/admin/eval/pending")
async def admin_pending_evaluations(_admin: Dict[str, object] = Depends(require_permission("teams"))):
    """التقييمات بانتظار اعتماد الإدارة، مع آخر المعتمدة/المرفوضة للمتابعة."""
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    q = _EVAL_SELECT + f" WHERE ev.status = {ph} ORDER BY ev.updated_at ASC"
    c.execute(q, ("pending_review",))
    pending = [_evaluation_with_items(c, is_pg, r) for r in c.fetchall()]
    q2 = _EVAL_SELECT + f" WHERE ev.status <> {ph} ORDER BY ev.updated_at DESC LIMIT 20"
    c.execute(q2, ("pending_review",))
    reviewed = [_evaluation_with_items(c, is_pg, r) for r in c.fetchall()]
    conn.close()
    return {"pending": pending, "reviewed": reviewed}


@router.post("/api/admin/eval/{evaluation_id}/review")
async def admin_review_evaluation(
    evaluation_id: int,
    request: Request,
    admin: Dict[str, object] = Depends(require_permission("teams")),
):
    """اعتماد أو رفض تقييم بانتظار المراجعة. الاعتماد يُظهره للعضو ويُشعره؛ الرفض يعيده للقائد بملاحظة."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="صيغة الطلب غير صحيحة.")
    action = str(body.get("action") or "").strip()
    note = str(body.get("note") or "").strip()[:500]
    if action not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="الإجراء يجب أن يكون approve أو reject.")

    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    c.execute(_EVAL_SELECT + f" WHERE ev.id = {ph}", (evaluation_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="التقييم غير موجود.")
    ev = _evaluation_with_items(c, is_pg, row)
    if ev.get("status") != "pending_review":
        conn.close()
        raise HTTPException(status_code=400, detail="هذا التقييم ليس بانتظار المراجعة.")
    if _period_locked(c, is_pg, ev["period_label"]):
        conn.close()
        raise HTTPException(status_code=403, detail=f"فترة {ev['period_label']} مقفولة — افتحها أولًا لو أردت تغيير القرار.")

    reviewer = str(admin.get("sap_id") or "")
    new_status = "approved" if action == "approve" else "rejected"
    c.execute(
        f"UPDATE evaluations SET status = {ph}, review_note = {ph}, reviewed_by = {ph}, reviewed_at = CURRENT_TIMESTAMP WHERE id = {ph}",
        (new_status, note, reviewer, evaluation_id),
    )
    if action == "approve":
        create_notification(
            c, is_pg, ev["member_sap_id"],
            "⭐ تم اعتماد تقييمك الشهري",
            f"اعتمدت الإدارة تقييمك لفترة {ev['period_label']} في {ev['team_name']}. افتح تبويب «تقييمي» للاطلاع والإقرار.",
            "eval",
        )
    else:
        create_notification(
            c, is_pg, ev["evaluator_sap_id"],
            "تقييم مرفوض من الإدارة — يحتاج مراجعة",
            f"تقييمك للعضو {ev['member_name']} عن فترة {ev['period_label']} رُفض." + (f" ملاحظة الإدارة: {note}" if note else "") + " عدّل التقييم وأعد إرساله.",
            "team-eval",
        )
    conn.commit()
    conn.close()
    msg = "تم اعتماد التقييم وإشعار العضو." if action == "approve" else "تم رفض التقييم وإشعار القائد بملاحظتك."
    return {"message": msg, "status": new_status}


# ==================== قفل الفترات والأرشيف السنوي ====================

@router.get("/api/admin/eval/periods")
async def admin_list_periods(_admin: Dict[str, object] = Depends(require_permission("teams"))):
    """كل فترات التقييم الموجودة فعلًا + حالة القفل لكل منها."""
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    c.execute("SELECT DISTINCT period_label FROM evaluations UNION SELECT DISTINCT period_label FROM violation_records WHERE period_label <> '' ORDER BY 1 DESC")
    periods = []
    for (p,) in c.fetchall():
        c.execute(f"SELECT locked_by, locked_at FROM eval_period_locks WHERE period_label = {ph}", (p,))
        lock = c.fetchone()
        c.execute(f"SELECT COUNT(*) FROM evaluations WHERE period_label = {ph}", (p,))
        evals = c.fetchone()[0]
        periods.append({
            "period_label": p, "locked": lock is not None,
            "locked_by": lock[0] if lock else "", "locked_at": str(lock[1]) if lock and lock[1] else None,
            "evaluations_count": evals,
        })
    conn.close()
    return {"periods": periods}


@router.post("/api/admin/eval/periods/{period_label}/lock")
async def admin_lock_period(period_label: str, admin: Dict[str, object] = Depends(require_permission("teams"))):
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    if _period_locked(c, is_pg, period_label):
        conn.close()
        return {"message": "الفترة مقفولة بالفعل."}
    c.execute(
        f"INSERT INTO eval_period_locks (period_label, locked_by) VALUES ({ph}, {ph})",
        (period_label, str(admin.get("sap_id") or "")),
    )
    conn.commit()
    conn.close()
    return {"message": f"تم قفل فترة {period_label} — لن يقبل النظام أي تعديل عليها."}


@router.post("/api/admin/eval/periods/{period_label}/unlock")
async def admin_unlock_period(period_label: str, _admin: Dict[str, object] = Depends(require_permission("teams"))):
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    c.execute(f"DELETE FROM eval_period_locks WHERE period_label = {ph}", (period_label,))
    conn.commit()
    conn.close()
    return {"message": f"تم فتح فترة {period_label} للتعديل مرة أخرى."}


@router.post("/api/admin/archive/year")
async def admin_archive_year(request: Request, _admin: Dict[str, object] = Depends(require_permission("backup"))):
    """أرشيف سنوي: لقطة JSON لكل بيانات التقييم والمخالفات لسنة كاملة، تُحفظ مع النسخ
    الاحتياطية ولا تُحذف مع دوران النسخ اليومية."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="صيغة الطلب غير صحيحة.")
    year = str(body.get("year") or "").strip()
    if not (year.isdigit() and len(year) == 4):
        raise HTTPException(status_code=400, detail="أدخل سنة صحيحة بصيغة YYYY.")

    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    like = f"{year}-%"
    snapshot: Dict[str, list] = {}
    queries = {
        "evaluations": f"SELECT * FROM evaluations WHERE period_label LIKE {ph}",
        "violation_records": f"SELECT * FROM violation_records WHERE period_label LIKE {ph}",
        "self_evaluations": f"SELECT * FROM self_evaluations WHERE period_label LIKE {ph}",
    }
    for table, q in queries.items():
        c.execute(q, (like,))
        cols = [d[0] for d in c.description]
        snapshot[table] = [dict(zip(cols, [str(v) if v is not None else None for v in row])) for row in c.fetchall()]
    eval_ids = [r["id"] for r in snapshot["evaluations"]]
    if eval_ids:
        marks = ",".join([ph] * len(eval_ids))
        c.execute(f"SELECT * FROM evaluation_items WHERE evaluation_id IN ({marks})", tuple(eval_ids))
        cols = [d[0] for d in c.description]
        snapshot["evaluation_items"] = [dict(zip(cols, [str(v) if v is not None else None for v in row])) for row in c.fetchall()]
    else:
        snapshot["evaluation_items"] = []

    payload = json.dumps({"archive_year": year, "created_at": datetime.now().isoformat(), "tables": snapshot}, ensure_ascii=False)
    c.execute(
        f"INSERT INTO auto_backups (label, size_bytes, data) VALUES ({ph}, {ph}, {ph})",
        (f"أرشيف سنة {year}", len(payload.encode("utf-8")), payload),
    )
    conn.commit()
    conn.close()
    total = sum(len(v) for v in snapshot.values())
    return {"message": f"تم إنشاء أرشيف سنة {year} ({total} سجل) — محفوظ مع النسخ الاحتياطية ولا يُحذف تلقائيًا."}


# ==================== شهادة عضو الشهر التلقائية ====================

def _top_member_of_period(c, is_pg: bool, period: str):
    """أعلى عضو صافي تقييم (معتمد فقط) في فترة — يرجع (sap, name, team_name, net_pct) أو None."""
    ph = _ph(is_pg)
    c.execute(
        _EVAL_SELECT + f" WHERE ev.period_label = {ph} AND ev.status = 'approved'", (period,)
    )
    best = None
    for r in c.fetchall():
        ev = _evaluation_with_items(c, is_pg, r)
        if ev["net_pct"] is None:
            continue
        if best is None or ev["net_pct"] > best[3]:
            best = (ev["member_sap_id"], ev["member_name"], ev["team_name"], ev["net_pct"])
    return best


def award_member_of_month(c, is_pg: bool, period: str, granted_by: str = "المنصة (تلقائي)"):
    """يصدر شهادة «عضو الشهر» لأعلى صافي تقييم في الفترة لو لم تُصدر من قبل.
    يرجع dict بالنتيجة أو None لو سبق إصدارها/لا توجد تقييمات."""
    ph = _ph(is_pg)
    c.execute(
        f"SELECT COUNT(*) FROM appreciation_certificates WHERE rank_type = 'member_of_month' AND exam_name = {ph}",
        (period,),
    )
    if c.fetchone()[0] > 0:
        return None
    best = _top_member_of_period(c, is_pg, period)
    if not best:
        return None
    sap, name, team_name, net = best
    reason = f"عضو الشهر المتميز — أعلى صافي تقييم ({net}%) في فترة {period} بفريق {team_name}"
    c.execute(
        f"""INSERT INTO appreciation_certificates (sap_id, user_name, reason_text, granted_by, rank_type, exam_name)
            VALUES ({ph}, {ph}, {ph}, {ph}, 'member_of_month', {ph})""",
        (sap, name, reason, granted_by, period),
    )
    create_notification(
        c, is_pg, sap,
        "🏆 تهانينا! أنت عضو الشهر",
        f"حصلت على شهادة عضو الشهر عن فترة {period} بصافي تقييم {net}%. ستجدها في لوحة الشرف.",
        "honor",
    )
    return {"sap_id": sap, "name": name, "team_name": team_name, "net_pct": net}


@router.post("/api/admin/awards/member-of-month")
async def admin_award_member_of_month(request: Request, _admin: Dict[str, object] = Depends(require_permission("appreciation"))):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="صيغة الطلب غير صحيحة.")
    period = str(body.get("period_label") or "").strip()
    if not period:
        raise HTTPException(status_code=400, detail="حدد الفترة (مثال: 2026-11).")
    conn, is_pg = get_db()
    c = conn.cursor()
    result = award_member_of_month(c, is_pg, period, granted_by=str(_admin.get("sap_id") or "الإدارة"))
    if result:
        conn.commit()
    conn.close()
    if not result:
        raise HTTPException(status_code=400, detail="الشهادة صدرت مسبقًا لهذه الفترة أو لا توجد تقييمات معتمدة فيها.")
    return {"message": f"صدرت شهادة عضو الشهر لـ {result['name']} ({result['net_pct']}%).", "winner": result}


@router.get("/api/admin/awards/member-of-month/candidate")
async def admin_member_of_month_candidate(period: str, _admin: Dict[str, object] = Depends(require_permission("appreciation"))):
    """يرشّح أعلى عضو للفترة قبل الإصدار + هل صدرت الشهادة بالفعل."""
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    c.execute(
        f"SELECT sap_id, user_name FROM appreciation_certificates WHERE rank_type = 'member_of_month' AND exam_name = {ph}",
        (period,),
    )
    awarded = c.fetchone()
    best = _top_member_of_period(c, is_pg, period)
    conn.close()
    return {
        "awarded": {"sap_id": awarded[0], "name": awarded[1]} if awarded else None,
        "candidate": {"sap_id": best[0], "name": best[1], "team_name": best[2], "net_pct": best[3]} if best else None,
    }


# ==================== خطط التطوير المرتبطة بالمخالفات المتكررة ====================

def _dev_action_rows(c, is_pg: bool, where: str, params: tuple) -> List[Dict[str, object]]:
    q = f"""
        SELECT da.id, da.member_sap_id, u.name, da.team_id, t.name, da.criteria_id, ec.title,
               da.period_label, da.action_text, da.status, da.created_at, da.done_at, da.done_by
        FROM development_actions da
        LEFT JOIN users u ON u.sap_id = da.member_sap_id
        LEFT JOIN teams t ON t.id = da.team_id
        LEFT JOIN eval_criteria ec ON ec.id = da.criteria_id
        {where} ORDER BY da.id DESC LIMIT 100"""
    c.execute(q, params)
    return [
        {"id": r[0], "member_sap_id": r[1], "member_name": r[2] or "", "team_id": r[3],
         "team_name": r[4] or "", "criteria_id": r[5], "criteria_title": r[6] or "",
         "period_label": r[7] or "", "action_text": r[8] or "", "status": r[9] or "open",
         "created_at": str(r[10]) if r[10] else None, "done_at": str(r[11]) if r[11] else None,
         "done_by": r[12] or ""}
        for r in c.fetchall()
    ]


@router.get("/api/user/dev-actions/my")
async def my_dev_actions(current_user: Dict[str, object] = Depends(get_current_user)):
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    rows = _dev_action_rows(c, is_pg, f"WHERE da.member_sap_id = {ph}", (current_user.get("sap_id"),))
    conn.close()
    return {"actions": rows}


@router.get("/api/user/dev-actions/team/{team_id}")
async def team_dev_actions(team_id: int, current_user: Dict[str, object] = Depends(get_current_user)):
    conn, is_pg = get_db()
    c = conn.cursor()
    if not _user_is_team_leader(c, is_pg, current_user.get("sap_id"), team_id):
        conn.close()
        raise HTTPException(status_code=403, detail="خطط التطوير متاحة لقائد الفريق فقط.")
    ph = _ph(is_pg)
    rows = _dev_action_rows(c, is_pg, f"WHERE da.team_id = {ph}", (team_id,))
    conn.close()
    return {"actions": rows}


@router.post("/api/user/dev-actions/{action_id}/done")
async def mark_dev_action_done(action_id: int, current_user: Dict[str, object] = Depends(get_current_user)):
    sap_id = current_user.get("sap_id")
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    c.execute(f"SELECT team_id FROM development_actions WHERE id = {ph}", (action_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="الخطة غير موجودة.")
    if not _user_is_team_leader(c, is_pg, sap_id, row[0]):
        conn.close()
        raise HTTPException(status_code=403, detail="إغلاق خطط التطوير متاح لقائد الفريق فقط.")
    c.execute(
        f"UPDATE development_actions SET status = 'done', done_at = CURRENT_TIMESTAMP, done_by = {ph} WHERE id = {ph}",
        (sap_id, action_id),
    )
    conn.commit()
    conn.close()
    return {"message": "تم إغلاق خطة التطوير كمنفَّذة."}


@router.get("/api/admin/dev-actions")
async def admin_dev_actions(_admin: Dict[str, object] = Depends(require_permission("teams"))):
    conn, is_pg = get_db()
    c = conn.cursor()
    rows = _dev_action_rows(c, is_pg, "", ())
    conn.close()
    return {"actions": rows}


# ==================== مؤشر صحة TPM المركّب + مقارنة الفرق + ترتيب الأعضاء ====================

def _team_members(c, is_pg: bool, team_id: int) -> List[str]:
    ph = _ph(is_pg)
    c.execute(f"SELECT sap_id FROM user_teams WHERE team_id = {ph}", (team_id,))
    return [r[0] for r in c.fetchall()]


def _team_eval_avg(c, is_pg: bool, team_id: int, period: str):
    """متوسط صافي التقييمات المعتمدة للفريق في الفترة + عددها."""
    ph = _ph(is_pg)
    c.execute(
        _EVAL_SELECT + f" WHERE ev.team_id = {ph} AND ev.period_label = {ph} AND ev.status = 'approved'",
        (team_id, period),
    )
    nets = []
    for r in c.fetchall():
        ev = _evaluation_with_items(c, is_pg, r)
        if ev["net_pct"] is not None:
            nets.append(ev["net_pct"])
    if not nets:
        return None, 0
    return round(sum(nets) / len(nets), 1), len(nets)


def _team_skills_avg(c, is_pg: bool, members: List[str]):
    """متوسط تحقق المهارات المقيّمة يدويًا (skill_overrides) لأعضاء الفريق، كنسبة من المطلوب."""
    if not members:
        return None
    ph = _ph(is_pg)
    marks = ",".join([ph] * len(members))
    c.execute(
        f"""SELECT so.achieved_level, sr.required_level FROM skill_overrides so
            JOIN skill_requirements sr ON sr.id = so.skill_requirement_id
            WHERE so.sap_id IN ({marks})""",
        tuple(members),
    )
    ratios = []
    for achieved, required in c.fetchall():
        a, rq = _level_num(achieved), _level_num(required)
        if rq > 0 and a > 0:
            ratios.append(min(1.0, a / rq))
    if not ratios:
        return None
    return round(sum(ratios) / len(ratios) * 100, 1)


def _team_exam_avg(c, is_pg: bool, members: List[str], period: str):
    """متوسط درجات الامتحانات لأعضاء الفريق في شهر الفترة (submissions.total_pct)."""
    if not members or len(period) < 7:
        return None
    ph = _ph(is_pg)
    marks = ",".join([ph] * len(members))
    c.execute(
        f"""SELECT AVG(total_pct) FROM submissions
            WHERE sap_id IN ({marks}) AND substr(CAST(submitted_at AS TEXT), 1, 7) = {ph}""",
        tuple(members) + (period[:7],),
    )
    val = c.fetchone()[0]
    return round(float(val), 1) if val is not None else None


def _team_violation_clean(c, is_pg: bool, team_id: int, members: List[str], period: str):
    """مكوّن الانضباط: 100 ناقصًا متوسط الخصومات لكل عضو × 5 (خصم 20 لكل عضو = صفر)."""
    if not members:
        return None
    ph = _ph(is_pg)
    c.execute(
        f"SELECT COALESCE(SUM(points_deducted), 0) FROM violation_records WHERE team_id = {ph} AND period_label = {ph}",
        (team_id, period),
    )
    total_ded = float(c.fetchone()[0] or 0)
    return round(max(0.0, 100.0 - (total_ded / max(1, len(members))) * 5.0), 1)


def _health_composite(components: Dict[str, Optional[float]]) -> Optional[float]:
    """مركّب موزون: تقييم 50%، مهارات 20%، امتحانات 20%، انضباط 10% — بإعادة ترجيح
    تلقائية لو مكوّن غير متاح بعد."""
    weights = {"eval": 0.5, "skills": 0.2, "exams": 0.2, "discipline": 0.1}
    avail = {k: (v, weights[k]) for k, v in components.items() if v is not None}
    if not avail:
        return None
    wsum = sum(w for _, w in avail.values())
    return round(sum(v * w for v, w in avail.values()) / wsum, 1)


@router.get("/api/admin/analytics/health")
async def admin_health_index(period: str = "", _admin: Dict[str, object] = Depends(require_permission("analytics"))):
    """مؤشر صحة TPM المركّب لكل فريق + العام للمنصة — عنوان لوحة الإدارة."""
    period = period or datetime.now().strftime("%Y-%m")
    conn, is_pg = get_db()
    c = conn.cursor()
    c.execute("SELECT id, name FROM teams ORDER BY name")
    teams = c.fetchall()
    out = []
    overall_components: Dict[str, List[float]] = {"eval": [], "skills": [], "exams": [], "discipline": []}
    for tid, tname in teams:
        members = _team_members(c, is_pg, tid)
        eval_avg, evals_done = _team_eval_avg(c, is_pg, tid, period)
        comp = {
            "eval": eval_avg,
            "skills": _team_skills_avg(c, is_pg, members),
            "exams": _team_exam_avg(c, is_pg, members, period),
            "discipline": _team_violation_clean(c, is_pg, tid, members, period),
        }
        for k, v in comp.items():
            if v is not None:
                overall_components[k].append(v)
        out.append({
            "team_id": tid, "team_name": tname, "members": len(members),
            "evaluations_done": evals_done, "components": comp,
            "health": _health_composite(comp),
        })
    overall = _health_composite({k: (round(sum(v) / len(v), 1) if v else None) for k, v in overall_components.items()})
    conn.close()
    return {"period": period, "overall": overall, "teams": out}


@router.get("/api/admin/analytics/teams-compare")
async def admin_teams_compare(period: str = "", _admin: Dict[str, object] = Depends(require_permission("analytics"))):
    """مقارنة الفرق في الفترة (متوسط الصافي + المخالفات + نسبة الإنجاز) + ترتيب الأعضاء."""
    period = period or datetime.now().strftime("%Y-%m")
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    c.execute("SELECT id, name FROM teams ORDER BY name")
    teams_out = []
    for tid, tname in c.fetchall():
        members = _team_members(c, is_pg, tid)
        eval_avg, evals_done = _team_eval_avg(c, is_pg, tid, period)
        c.execute(
            f"SELECT COUNT(*) FROM violation_records WHERE team_id = {ph} AND period_label = {ph}",
            (tid, period),
        )
        vcount = c.fetchone()[0]
        teams_out.append({
            "team_id": tid, "team_name": tname, "members": len(members),
            "evaluations_done": evals_done,
            "completion_pct": round(evals_done / len(members) * 100, 1) if members else 0,
            "avg_net_pct": eval_avg, "violations_count": vcount,
        })

    # ترتيب الأعضاء (أعلى 20 صافي تقييم معتمد في الفترة)
    c.execute(_EVAL_SELECT + f" WHERE ev.period_label = {ph} AND ev.status = 'approved'", (period,))
    leaders = []
    for r in c.fetchall():
        ev = _evaluation_with_items(c, is_pg, r)
        if ev["net_pct"] is not None:
            leaders.append({
                "member_sap_id": ev["member_sap_id"], "member_name": ev["member_name"],
                "team_name": ev["team_name"], "net_pct": ev["net_pct"],
                "deductions": ev["deductions"],
            })
    leaders.sort(key=lambda x: x["net_pct"], reverse=True)
    conn.close()
    return {"period": period, "teams": teams_out, "leaderboard": leaders[:20]}


# ==================== تصدير Excel (تقييمات / مخالفات / مهارات) ====================

def _xlsx_response(filename: str, sheet_title: str, headers: List[str], rows: List[list]) -> StreamingResponse:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title[:31]
    ws.sheet_view.rightToLeft = True
    ws.append(headers)
    for row in rows:
        ws.append(row)
    for i, h in enumerate(headers, 1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = max(14, min(46, len(str(h)) * 2 + 6))
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/api/admin/export/evaluations.xlsx")
async def export_evaluations(period: str = "", _admin: Dict[str, object] = Depends(require_permission("analytics"))):
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    q = _EVAL_SELECT + (f" WHERE ev.period_label = {ph} ORDER BY t.name, mu.name" if period
                        else " ORDER BY ev.period_label DESC, t.name, mu.name")
    c.execute(q, (period,)) if period else c.execute(q)
    rows = []
    for r in c.fetchall():
        ev = _evaluation_with_items(c, is_pg, r)
        rows.append([
            ev["period_label"], ev["team_name"], ev["member_name"], ev["member_sap_id"],
            ev["total_score"], ev["total_max"], ev["total_pct"], ev["deductions"], ev["net_pct"],
            {"approved": "معتمد", "pending_review": "بانتظار الاعتماد", "rejected": "مرفوض"}.get(ev.get("status"), ev.get("status") or ""),
            "نعم" if ev["acknowledged_at"] else "لا",
            ev["evaluator_name"], ev["updated_at"] or "",
        ])
    conn.close()
    return _xlsx_response(
        f"evaluations-{period or 'all'}.xlsx", "التقييمات",
        ["الفترة", "الفريق", "العضو", "الرقم", "الدرجة", "من", "النسبة %", "الخصومات", "الصافي %", "الحالة", "أقرّ بالاطلاع", "المقيِّم", "آخر تحديث"],
        rows,
    )


@router.get("/api/admin/export/violations.xlsx")
async def export_violations(period: str = "", _admin: Dict[str, object] = Depends(require_permission("analytics"))):
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    base = """SELECT vr.period_label, t.name, u.name, vr.member_sap_id, ec.title,
                     vr.occurrence_no, vr.consequence_text, vr.points_deducted, vr.note, vr.recorded_by, vr.created_at
              FROM violation_records vr
              LEFT JOIN teams t ON t.id = vr.team_id
              LEFT JOIN users u ON u.sap_id = vr.member_sap_id
              LEFT JOIN eval_criteria ec ON ec.id = vr.criteria_id"""
    if period:
        c.execute(base + f" WHERE vr.period_label = {ph} ORDER BY vr.id", (period,))
    else:
        c.execute(base + " ORDER BY vr.period_label DESC, vr.id")
    rows = [list(r)[:-1] + [str(r[-1]) if r[-1] else ""] for r in c.fetchall()]
    conn.close()
    return _xlsx_response(
        f"violations-{period or 'all'}.xlsx", "المخالفات",
        ["الفترة", "الفريق", "العضو", "الرقم", "البند", "رقم التكرار", "الجزاء", "خصم الدرجات", "ملاحظة", "سجّله", "التاريخ"],
        rows,
    )


@router.get("/api/admin/export/skills.xlsx")
async def export_skills(_admin: Dict[str, object] = Depends(require_permission("analytics"))):
    conn, is_pg = get_db()
    c = conn.cursor()
    c.execute("""SELECT u.name, so.sap_id, u.department, sr.skill_group, sr.skill_name,
                        sr.required_level, so.achieved_level, so.note, so.updated_at
                 FROM skill_overrides so
                 LEFT JOIN users u ON u.sap_id = so.sap_id
                 JOIN skill_requirements sr ON sr.id = so.skill_requirement_id
                 ORDER BY sr.skill_group, sr.skill_name, u.name""")
    rows = [list(r)[:-1] + [str(r[-1]) if r[-1] else ""] for r in c.fetchall()]
    conn.close()
    return _xlsx_response(
        "skills-matrix.xlsx", "مصفوفة المهارات",
        ["العضو", "الرقم", "القسم", "مجموعة المهارة", "المهارة", "المستوى المطلوب", "المستوى المحقق", "ملاحظة", "آخر تحديث"],
        rows,
    )


# ==================== التقرير الإداري الشهري (PDF) ====================

@router.get("/api/admin/reports/monthly")
async def admin_monthly_report(period: str, _admin: Dict[str, object] = Depends(require_permission("analytics"))):
    """تقرير PDF مجمّع لفترة: متوسطات الفرق، أكثر البنود مخالفة، المتميزون، ومن يحتاج تطويرًا."""
    from reportlab.lib import colors as rl_colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import cm
    from reportlab.pdfgen import canvas as rl_canvas

    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)

    teams_data = []
    c.execute("SELECT id, name FROM teams ORDER BY name")
    for tid, tname in c.fetchall():
        members = _team_members(c, is_pg, tid)
        eval_avg, evals_done = _team_eval_avg(c, is_pg, tid, period)
        c.execute(f"SELECT COUNT(*), COALESCE(SUM(points_deducted),0) FROM violation_records WHERE team_id = {ph} AND period_label = {ph}", (tid, period))
        vcount, vded = c.fetchone()
        teams_data.append({"name": tname, "members": len(members), "avg": eval_avg, "done": evals_done, "violations": vcount, "deductions": float(vded or 0)})

    c.execute(_EVAL_SELECT + f" WHERE ev.period_label = {ph} AND ev.status = 'approved'", (period,))
    all_evals = [_evaluation_with_items(c, is_pg, r) for r in c.fetchall()]
    with_net = [e for e in all_evals if e["net_pct"] is not None]
    top = sorted(with_net, key=lambda e: e["net_pct"], reverse=True)[:5]
    low = [e for e in with_net if e["net_pct"] < 60]

    c.execute(
        f"""SELECT ec.title, COUNT(*), COALESCE(SUM(vr.points_deducted),0)
            FROM violation_records vr JOIN eval_criteria ec ON ec.id = vr.criteria_id
            WHERE vr.period_label = {ph} GROUP BY ec.title ORDER BY 2 DESC LIMIT 5""",
        (period,),
    )
    top_violations = c.fetchall()
    conn.close()

    _register_ar_font()
    buf = io.BytesIO()
    pc = rl_canvas.Canvas(buf, pagesize=A4)
    W, H = A4
    y = H - 2 * cm
    pc.setFont(_AR_FONT, 18)
    pc.drawCentredString(W / 2, y, _ar(f"التقرير الإداري الشهري — {period}"))
    y -= 0.9 * cm
    pc.setFont(_AR_FONT, 10)
    pc.setFillColor(rl_colors.grey)
    pc.drawCentredString(W / 2, y, _ar(f"برنامج الصيانة الذاتية — {site_config.get('factory_name')}"))
    pc.setFillColor(rl_colors.black)
    y -= 1.1 * cm

    def heading(txt):
        nonlocal y
        if y < 3.5 * cm:
            pc.showPage(); y = H - 2 * cm
        pc.setFont(_AR_FONT, 14)
        pc.drawRightString(W - 2 * cm, y, _ar(txt))
        y -= 0.9 * cm
        pc.setFont(_AR_FONT, 11)

    def line(txt, indent=0):
        nonlocal y
        if y < 2.5 * cm:
            pc.showPage(); y = H - 2 * cm
            pc.setFont(_AR_FONT, 11)
        pc.drawRightString(W - (2 + indent) * cm, y, _ar(txt))
        y -= 0.72 * cm

    heading("أولًا: ملخص الفرق")
    if not teams_data:
        line("لا توجد فرق مسجّلة.")
    for t in teams_data:
        avg_txt = f"{t['avg']}%" if t["avg"] is not None else "لا تقييمات معتمدة"
        line(f"• {t['name']}: متوسط الصافي {avg_txt} — تقييمات مكتملة {t['done']}/{t['members']} — مخالفات {t['violations']} (خصم {t['deductions']} درجة)")

    heading("ثانيًا: الأعضاء المتميزون (أعلى صافي تقييم)")
    if not top:
        line("لا توجد تقييمات معتمدة في هذه الفترة بعد.")
    for i, e in enumerate(top, 1):
        line(f"{i}. {e['member_name']} ({e['team_name']}) — {e['net_pct']}%")

    heading("ثالثًا: أعضاء يحتاجون تطويرًا (صافي أقل من 60%)")
    if not low:
        line("لا يوجد — كل التقييمات المعتمدة فوق 60%.")
    for e in low:
        line(f"• {e['member_name']} ({e['team_name']}) — {e['net_pct']}% (خصومات {e['deductions']})")

    heading("رابعًا: أكثر بنود اللائحة مخالفة")
    if not top_violations:
        line("لا توجد مخالفات مسجّلة في هذه الفترة.")
    for title, count, ded in top_violations:
        line(f"• {title}: {count} مخالفة (إجمالي خصم {float(ded or 0)} درجة)")

    pc.setFont(_AR_FONT, 9)
    pc.setFillColor(rl_colors.grey)
    pc.drawCentredString(W / 2, 1.2 * cm, _ar(f"صادر من منصة {site_config.platform_full()} — {site_config.get('factory_name')}"))
    pc.save()
    buf.seek(0)
    return StreamingResponse(
        buf, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="monthly-report-{period}.pdf"'},
    )


# ==================== إشعارات Push الفورية (Web Push / PWA) ====================
# تعمل فقط عند ضبط متغيرات البيئة VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY / VAPID_SUBJECT
# على السيرفر. بدونها يتعطل الإرسال بصمت وتستمر الإشعارات الداخلية كما هي.
VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "")
VAPID_SUBJECT = os.getenv("VAPID_SUBJECT", "mailto:admin@company.com")


def push_enabled() -> bool:
    return bool(VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY)


@router.get("/api/push/config")
async def push_config():
    """مفتاح VAPID العام للواجهة — enabled=false لو الإشعارات الفورية غير مضبوطة على السيرفر."""
    return {"enabled": push_enabled(), "public_key": VAPID_PUBLIC_KEY if push_enabled() else ""}


@router.post("/api/user/push/subscribe")
async def push_subscribe(request: Request, current_user: Dict[str, object] = Depends(get_current_user)):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="صيغة الطلب غير صحيحة.")
    endpoint = str(body.get("endpoint") or "").strip()[:1000]
    keys = body.get("keys") or {}
    p256dh = str(keys.get("p256dh") or "")[:500]
    auth = str(keys.get("auth") or "")[:500]
    if not endpoint.startswith("https://") or not p256dh or not auth:
        raise HTTPException(status_code=400, detail="بيانات الاشتراك غير صالحة.")
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    sap_id = current_user.get("sap_id")
    q = (
        """INSERT INTO push_subscriptions (sap_id, endpoint, p256dh, auth) VALUES (%s, %s, %s, %s)
           ON CONFLICT (endpoint) DO UPDATE SET sap_id = EXCLUDED.sap_id, p256dh = EXCLUDED.p256dh, auth = EXCLUDED.auth""" if is_pg else
        "INSERT OR REPLACE INTO push_subscriptions (sap_id, endpoint, p256dh, auth) VALUES (?, ?, ?, ?)"
    )
    c.execute(q, (sap_id, endpoint, p256dh, auth))
    conn.commit()
    conn.close()
    return {"message": "تم تفعيل الإشعارات الفورية على هذا الجهاز."}


def send_push_to_sap(sap_id: str, title: str, body: str = "", link_tab: str = "", tag: str = ""):
    """إرسال فعلي best-effort — يُستدعى من خطاف shared.PUSH_HOOK بعد حفظ الإشعار الداخلي.
    أي فشل (شبكة/مفاتيح/اشتراك منتهٍ) لا يؤثر على حفظ الإشعار الداخلي إطلاقًا."""
    if not push_enabled():
        return
    try:
        from pywebpush import webpush
    except Exception:
        return
    try:
        conn, is_pg = get_db()
        c = conn.cursor()
        ph = _ph(is_pg)
        c.execute(f"SELECT id, endpoint, p256dh, auth FROM push_subscriptions WHERE sap_id = {ph}", (sap_id,))
        rows = c.fetchall()
        dead = []
        for sub_id, endpoint, p256dh, auth in rows:
            try:
                webpush(
                    subscription_info={"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}},
                    data=json.dumps({"title": title, "body": body, "link_tab": link_tab, "tag": tag}, ensure_ascii=False),
                    vapid_private_key=VAPID_PRIVATE_KEY,
                    vapid_claims={"sub": VAPID_SUBJECT},
                    timeout=8,
                )
            except Exception as e:
                if "410" in str(e) or "404" in str(e):
                    dead.append(sub_id)
        for sub_id in dead:
            c.execute(f"DELETE FROM push_subscriptions WHERE id = {ph}", (sub_id,))
        if dead:
            conn.commit()
        conn.close()
    except Exception:
        pass


@router.post("/api/user/push/test")
async def push_test(current_user: Dict[str, object] = Depends(get_current_user)):
    """اختبار ذاتي: يرسل إشعارًا تجريبيًا لأجهزة المستخدم نفسه فقط، ويرجع نتيجة كل جهاز."""
    if not push_enabled():
        return {"enabled": False, "subscriptions": 0, "sent": 0, "errors": ["مفاتيح الإشعارات الفورية غير مضبوطة على السيرفر."]}
    from pywebpush import webpush
    conn, is_pg = get_db()
    c = conn.cursor()
    ph = _ph(is_pg)
    c.execute(f"SELECT id, endpoint, p256dh, auth FROM push_subscriptions WHERE sap_id = {ph}", (str(current_user.get("sap_id")),))
    rows = c.fetchall()
    sent, errors, dead = 0, [], []
    for sub_id, endpoint, p256dh, auth in rows:
        try:
            webpush(
                subscription_info={"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}},
                data=json.dumps({"title": "اختبار الإشعارات ✅", "body": "الإشعارات شغالة على جهازك.", "link_tab": ""}, ensure_ascii=False),
                vapid_private_key=VAPID_PRIVATE_KEY, vapid_claims={"sub": VAPID_SUBJECT}, timeout=10,
            )
            sent += 1
        except Exception as e:
            msg = str(e)[:160]
            errors.append(msg)
            if "410" in msg or "404" in msg:
                dead.append(sub_id)
    for sub_id in dead:
        c.execute(f"DELETE FROM push_subscriptions WHERE id = {ph}", (sub_id,))
    if dead:
        conn.commit()
    conn.close()
    return {"enabled": True, "subscriptions": len(rows), "sent": sent, "errors": errors}


# تفعيل خطاف Push: كل إشعار داخلي جديد يُرسل أيضًا كإشعار فوري (لو مفاتيح VAPID مضبوطة)
shared.PUSH_HOOK = send_push_to_sap


# ==================== الصيانة اليومية للحزمة الخامسة ====================

def maybe_v5_daily():
    """تُستدعى مع النسخ الاحتياطي اليومي (من serve_home):
    1) من يوم 25: تذكير القادة بأعضاء لم يُقيَّموا بعد في الشهر الحالي (مرة واحدة لكل قائد/فترة).
    2) في أول 5 أيام من الشهر: إصدار شهادة عضو الشهر تلقائيًا عن الشهر السابق."""
    try:
        conn, is_pg = get_db()
        c = conn.cursor()
        ph = _ph(is_pg)
        now = datetime.now()
        period = now.strftime("%Y-%m")

        if now.day >= 25:
            c.execute("SELECT DISTINCT team_id, sap_id FROM user_teams WHERE role_in_team LIKE 'قائد%'")
            for team_id, leader_sap in c.fetchall():
                c.execute(f"SELECT name FROM teams WHERE id = {ph}", (team_id,))
                trow = c.fetchone()
                team_name = trow[0] if trow else "فريقك"
                c.execute(
                    f"""SELECT ut.sap_id FROM user_teams ut
                        WHERE ut.team_id = {ph} AND ut.sap_id <> {ph}
                          AND NOT EXISTS (SELECT 1 FROM evaluations ev
                                          WHERE ev.team_id = ut.team_id AND ev.member_sap_id = ut.sap_id
                                            AND ev.period_label = {ph})""",
                    (team_id, leader_sap, period),
                )
                missing = [r[0] for r in c.fetchall()]
                if not missing:
                    continue
                c.execute(
                    f"SELECT COUNT(*) FROM notifications WHERE sap_id = {ph} AND title LIKE 'تذكير تقييم نهاية الشهر%' AND body LIKE {ph}",
                    (leader_sap, f"%{period}%"),
                )
                if c.fetchone()[0] == 0:
                    create_notification(
                        c, is_pg, leader_sap,
                        "تذكير تقييم نهاية الشهر",
                        f"فترة {period}: تبقّى {len(missing)} عضوًا بدون تقييم في {team_name}. أنجزها قبل قفل الفترة.",
                        "team-eval",
                    )

        if now.day <= 5:
            prev = (now.replace(day=1) - __import__("datetime").timedelta(days=1)).strftime("%Y-%m")
            if award_member_of_month(c, is_pg, prev):
                conn.commit()

        conn.commit()
        conn.close()
    except Exception as e:
        print(f"v5 daily exception: {e}")
