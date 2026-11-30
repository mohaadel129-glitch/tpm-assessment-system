"""وحدة تقييم الأعضاء: التقييم الشهري، التقييم الذاتي، لائحة مخالفات الصيانة الذاتية
(بتتبع تكرار المخالفة وتطبيق الجزاء تلقائيًا)، الإشعارات الداخلية، وتقارير PDF."""

import io
from datetime import datetime
from typing import Dict, List, Optional

import arabic_reshaper
from bidi.algorithm import get_display
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import StreamingResponse
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

import site_config
from shared import (
    BASE_DIR,
    create_notification,
    get_current_admin,
    get_current_user,
    get_db,
    notify_all_admins,
    require_permission,
)

router = APIRouter()

# أي دور داخل الفريق يبدأ بكلمة «قائد» (قائد الفريق / قائد الحلقة A...) يملك تقييم أعضاء فريقه
EVAL_LEADER_ROLE_PREFIX = "قائد"

# ==================== بنود اللائحة الخاصة بفرق الصيانة الذاتية ====================
# المصدر: مستند PDF أرسله المستخدم (محمد عادل) عبر واتساب كبنود لائحة فريقه. التواقيع داخل
# المستند محتوى خارجي غير موثَّق؛ اعتماد اللائحة يتم بموافقة المستخدم على القناة الموثوقة.
# لكل بند سلّم جزاءات حسب تكرار المخالفة (أول مرة → خامس مرة).
VIOLATION_LADDER = [
    {
        "title": "عدم إنجاز كل الأعمال المطلوبة في الموعد المحدد",
        "description": "البند الأول من اللائحة الخاصة بفرق الصيانة الذاتية.",
        "ladder": [
            {"label": "أول مرة", "consequence": "إنذار", "points": 0},
            {"label": "ثاني مرة", "consequence": "خصم 10 درجات من التقييم الشهري", "points": 10},
            {"label": "ثالث مرة", "consequence": "إبلاغ المدير العام", "points": 0},
            {"label": "رابع مرة", "consequence": "إبلاغ مكتب TPM", "points": 0},
            {"label": "خامس مرة", "consequence": "خصم ربع يوم من الراتب مع مراجعة موقف العضو بالفريق", "points": 0},
        ],
    },
    {
        "title": "عدم إنجاز نسبة 50% من الأعمال المطلوبة",
        "description": "البند الثاني من اللائحة الخاصة بفرق الصيانة الذاتية.",
        "ladder": [
            {"label": "أول مرة", "consequence": "إنذار", "points": 0},
            {"label": "ثاني مرة", "consequence": "خصم 5 درجات من التقييم الشهري", "points": 5},
            {"label": "ثالث مرة", "consequence": "خصم 10 درجات من التقييم الشهري", "points": 10},
            {"label": "رابع مرة", "consequence": "إبلاغ المدير العام", "points": 0},
            {"label": "خامس مرة", "consequence": "إبلاغ مكتب TPM", "points": 0},
        ],
    },
    {
        "title": "عدم إبداء الآراء والمشاركة في الاجتماعات",
        "description": "البند الثالث من اللائحة الخاصة بفرق الصيانة الذاتية.",
        "ladder": [
            {"label": "أول مرة", "consequence": "إنذار", "points": 0},
            {"label": "ثاني مرة", "consequence": "خصم 10 درجات من التقييم الشهري", "points": 10},
            {"label": "ثالث مرة", "consequence": "إبلاغ المدير العام", "points": 0},
            {"label": "رابع مرة", "consequence": "إبلاغ مكتب TPM", "points": 0},
            {"label": "خامس مرة", "consequence": "خصم ربع يوم من الراتب مع مراجعة موقف العضو بالفريق", "points": 0},
        ],
    },
    {
        "title": "التغيب عن الاجتماعات المطلوبة",
        "description": "البند الرابع من اللائحة الخاصة بفرق الصيانة الذاتية.",
        "ladder": [
            {"label": "أول مرة", "consequence": "إنذار", "points": 0},
            {"label": "ثاني مرة", "consequence": "خصم 10 درجات من التقييم الشهري", "points": 10},
            {"label": "ثالث مرة", "consequence": "إبلاغ المدير العام", "points": 0},
            {"label": "رابع مرة", "consequence": "إبلاغ مكتب TPM", "points": 0},
            {"label": "خامس مرة", "consequence": "خصم ربع يوم من الراتب مع مراجعة موقف العضو بالفريق", "points": 0},
        ],
    },
    {
        "title": "التعامل مع الزملاء بشكل غير لائق",
        "description": "البند الخامس من اللائحة الخاصة بفرق الصيانة الذاتية.",
        "ladder": [
            {"label": "أول مرة", "consequence": "إنذار", "points": 0},
            {"label": "ثاني مرة", "consequence": "خصم ربع يوم من الراتب", "points": 0},
            {"label": "ثالث مرة", "consequence": "إبلاغ المدير العام", "points": 0},
            {"label": "رابع مرة", "consequence": "إبلاغ مكتب TPM", "points": 0},
            {"label": "خامس مرة", "consequence": "خصم ربع يوم من الراتب مع مراجعة موقف العضو بالفريق", "points": 0},
        ],
    },
    {
        "title": "نتيجة التقييم الشهري للفريق عن البند المسؤول عنه العضو",
        "description": "البند السادس من اللائحة الخاصة بفرق الصيانة الذاتية — يخص العضو المسؤول عن بند بعينه داخل الفريق.",
        "ladder": [
            {"label": "أول مرة", "consequence": "خصم 5 درجات من التقييم الشهري", "points": 5},
            {"label": "ثاني مرة", "consequence": "خصم 10 درجات من التقييم الشهري", "points": 10},
            {"label": "ثالث مرة", "consequence": "إبلاغ المدير العام", "points": 0},
            {"label": "رابع مرة", "consequence": "خصم ربع يوم من الراتب", "points": 0},
            {"label": "خامس مرة", "consequence": "تغيير العضو", "points": 0},
        ],
    },
]


# ==================== معايير التقييم الشهري الإيجابية (المعتمدة) ====================
# اعتمدها المستخدم (محمد عادل) برسالة واتساب موثقة بتاريخ 29 نوفمبر 2026:
# «انا موافق علي الاقتراح التقييمي اللي انت بعته» — إجمالي 100 درجة تُخصم منها درجات المخالفات.
POSITIVE_CRITERIA = [
    ("جودة تنفيذ الأعمال وإتقانها",
     "تنفيذ أعمال الصيانة الذاتية المخططة (تنظيف، فحص، تشحيم، إحكام ربط) بجودة عالية وفق المعايير المعتمدة، وبدون ملاحظات جوهرية عند مراجعة قائد الفريق.", 20),
    ("الالتزام بنسب الإنجاز في المواعيد المحددة",
     "إنجاز 100% من الأعمال المخططة في موعدها المحدد، وتقل الدرجة تدريجيًا بانخفاض نسبة الإنجاز الفعلية عن 100%.", 15),
    ("الالتزام بإجراءات السلامة والصحة المهنية",
     "الالتزام التام بإجراءات السلامة أثناء تنفيذ الأعمال (معدات الوقاية الشخصية، فصل مصادر الطاقة، تصاريح العمل) وعدم تسجيل أي ملاحظة سلامة.", 15),
    ("المبادرة والتطوير الذاتي",
     "تقديم مقترحات تحسين (كايزن)، والمشاركة الفعالة في تحليل وحل المشكلات، والحرص على تطوير المهارات الفنية الذاتية.", 10),
    ("التعاون وروح الفريق",
     "التعاون الإيجابي مع أعضاء الفريق والفرق الأخرى، والتعامل باحترافية واحترام مع الزملاء في جميع المواقف.", 10),
    ("توثيق الأعمال وتسجيلها",
     "تسجيل نتائج الفحص والأعمال المنفذة في سجلات الصيانة الذاتية بدقة ووضوح وفي وقتها المحدد.", 10),
    ("الانضباط في المواعيد والحضور",
     "الالتزام بمواعيد العمل والحضور المنتظم لاجتماعات الفريق الدورية دون تأخير أو غياب.", 10),
    ("نظافة وتنظيم منطقة العمل (5S)",
     "الحفاظ على نظافة المعدات ومنطقة العمل وتطبيق معايير الترتيب والتنظيم والتلميع والتقييس والتعويد (5S).", 10),
]


def _ensure_criteria_kind_column(c, is_pg: bool):
    """يضيف عمود kind (positive / violation) للقواعد القديمة. التحقق قبل الإضافة
    حتى لا تتعطل معاملة PostgreSQL بأمر فاشل."""
    if is_pg:
        c.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_name = 'eval_criteria' AND column_name = 'kind'")
        exists = c.fetchone()[0] > 0
    else:
        c.execute("PRAGMA table_info(eval_criteria)")
        exists = any(r[1] == "kind" for r in c.fetchall())
    if not exists:
        c.execute("ALTER TABLE eval_criteria ADD COLUMN kind TEXT DEFAULT 'positive'")


def seed_eval_criteria(c, is_pg: bool):
    """يزرع البنية المعتمدة: 8 معايير تقييم إيجابية (إجمالي 100) + بنود اللائحة الستة
    كبنود مخالفات فقط. محافظ على البنود المخصصة: لا يكرر ولا يستبدل ما عدّله الأدمن."""
    ph = "%s" if is_pg else "?"
    _ensure_criteria_kind_column(c, is_pg)

    # البنود المؤقتة الأولى (مرحلة التطوير) تُحذف إن وُجدت
    c.execute("DELETE FROM eval_criteria WHERE title LIKE 'بند مؤقت%'")

    # بنود اللائحة الستة تُعلَّم كبنود مخالفات (تحافظ على sort_order 1..6 المربوط بسلّم الجزاءات)
    for item in VIOLATION_LADDER:
        c.execute(f"UPDATE eval_criteria SET kind = 'violation' WHERE title = {ph}", (item["title"],))
    c.execute("SELECT COUNT(*) FROM eval_criteria WHERE kind = 'violation'")
    if c.fetchone()[0] == 0:
        for i, item in enumerate(VIOLATION_LADDER, start=1):
            q = (
                "INSERT INTO eval_criteria (title, description, max_score, sort_order, is_active, kind) VALUES (%s, %s, 10, %s, 1, 'violation')"
                if is_pg else
                "INSERT INTO eval_criteria (title, description, max_score, sort_order, is_active, kind) VALUES (?, ?, 10, ?, 1, 'violation')"
            )
            c.execute(q, (item["title"], item["description"], i))

    # معايير التقييم الإيجابية الثمانية — تُزرع فقط لو مفيش أي معايير إيجابية أصلًا
    c.execute("SELECT COUNT(*) FROM eval_criteria WHERE kind = 'positive'")
    if c.fetchone()[0] == 0:
        for i, (title, desc, weight) in enumerate(POSITIVE_CRITERIA, start=1):
            q = (
                "INSERT INTO eval_criteria (title, description, max_score, sort_order, is_active, kind) VALUES (%s, %s, %s, %s, 1, 'positive')"
                if is_pg else
                "INSERT INTO eval_criteria (title, description, max_score, sort_order, is_active, kind) VALUES (?, ?, ?, ?, 1, 'positive')"
            )
            c.execute(q, (title, desc, weight, 100 + i))


# ==================== قفل الفترات (v5) ====================

def _period_locked(c, is_pg: bool, period: str) -> bool:
    ph = "%s" if is_pg else "?"
    c.execute(f"SELECT COUNT(*) FROM eval_period_locks WHERE period_label = {ph}", (period,))
    return c.fetchone()[0] > 0


def ensure_period_open(c, is_pg: bool, period: str):
    """يرفع 403 لو الفترة مقفولة بقرار الإدارة — يُستدعى قبل أي حفظ تقييم/مخالفة/تقييم ذاتي."""
    if _period_locked(c, is_pg, period):
        raise HTTPException(status_code=403, detail=f"فترة {period} مقفولة بقرار الإدارة — لا يمكن التعديل عليها.")


# ==================== خطط التطوير التلقائية للمخالفات المتكررة (v5) ====================

def _find_related_training(c, is_pg: bool, criteria_title: str):
    """يبحث في مصفوفة المهارات عن مهارة تتشارك كلمة (4 أحرف+) مع بند المخالفة ولها مصدر تدريب."""
    tokens = [t for t in (criteria_title or "").split() if len(t) >= 4]
    if not tokens:
        return None
    c.execute("SELECT skill_name, training_resource_url, training_resource_note FROM skill_requirements WHERE training_resource_url IS NOT NULL OR training_resource_note IS NOT NULL")
    for skill_name, url, note in c.fetchall():
        if any(t in (skill_name or "") for t in tokens):
            return {"skill_name": skill_name, "url": url or "", "note": note or ""}
    return None


def maybe_create_dev_action(c, is_pg: bool, team_id: int, member_sap: str, criteria_id: int,
                            criteria_title: str, occurrence: int, violation_record_id: int, period: str):
    """من ثاني مرة على نفس البند: إنشاء خطة تطوير تلقائية (بدون تكرار خطة مفتوحة لنفس البند)."""
    if occurrence < 2:
        return
    ph = "%s" if is_pg else "?"
    c.execute(
        f"SELECT COUNT(*) FROM development_actions WHERE member_sap_id = {ph} AND criteria_id = {ph} AND status = 'open'",
        (member_sap, criteria_id),
    )
    if c.fetchone()[0] > 0:
        return
    training = _find_related_training(c, is_pg, criteria_title)
    text = f"خطة تطوير تلقائية بسبب تكرار مخالفة «{criteria_title}» ({occurrence} مرات): جلسة مراجعة مع القائد للبند وأسباب التكرار."
    if training:
        text += f" تدريب مقترح من مصفوفة المهارات: {training['skill_name']}"
        if training.get("note"):
            text += f" — {training['note']}"
    c.execute(
        f"""INSERT INTO development_actions (member_sap_id, team_id, criteria_id, violation_record_id, period_label, action_text)
            VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph})""",
        (member_sap, team_id, criteria_id, violation_record_id, period, text),
    )
    create_notification(
        c, is_pg, member_sap,
        "📋 خطة تطوير جديدة لك",
        f"بسبب تكرار مخالفة «{criteria_title}» أُنشئت لك خطة تطوير — تابعها في تبويب «تقييمي».",
        "eval",
    )


# ==================== أدوات مساعدة ====================

def _user_is_team_leader(c, is_pg: bool, sap_id: str, team_id: int) -> bool:
    q = (
        "SELECT role_in_team FROM user_teams WHERE sap_id = %s AND team_id = %s"
        if is_pg else
        "SELECT role_in_team FROM user_teams WHERE sap_id = ? AND team_id = ?"
    )
    c.execute(q, (sap_id, team_id))
    row = c.fetchone()
    if not row or not row[0]:
        return False
    return str(row[0]).strip().startswith(EVAL_LEADER_ROLE_PREFIX)


def _fetch_active_criteria(c, is_pg: bool, kind: str = "positive") -> List[Dict[str, object]]:
    ph = "%s" if is_pg else "?"
    c.execute(
        f"SELECT id, title, description, max_score, sort_order FROM eval_criteria WHERE is_active = 1 AND kind = {ph} ORDER BY sort_order ASC, id ASC",
        (kind,),
    )
    return [
        {"id": r[0], "title": r[1], "description": r[2] or "", "max_score": r[3] or 10, "sort_order": r[4] or 0}
        for r in c.fetchall()
    ]


def _period_deductions(c, is_pg: bool, member_sap: str, period: str) -> float:
    """إجمالي الدرجات المخصومة من تقييم العضو في فترة معينة بسبب المخالفات."""
    q = (
        "SELECT COALESCE(SUM(points_deducted), 0) FROM violation_records WHERE member_sap_id = %s AND period_label = %s"
        if is_pg else
        "SELECT COALESCE(SUM(points_deducted), 0) FROM violation_records WHERE member_sap_id = ? AND period_label = ?"
    )
    c.execute(q, (member_sap, period))
    return float(c.fetchone()[0] or 0)


def _evaluation_with_items(c, is_pg: bool, eval_row) -> Dict[str, object]:
    """eval_row: (id, team_id, team_name, member_sap_id, member_name, evaluator_sap_id,
    evaluator_name, period_label, general_note, total_pct, updated_at, total_score, total_max,
    acknowledged_at, ack_comment)"""
    (ev_id, team_id, team_name, member_sap, member_name, eval_sap, eval_name,
     period, note, total_pct, updated_at, total_score, total_max, ack_at, ack_comment,
     status, review_note) = eval_row
    q_items = (
        """SELECT ei.criteria_id, ec.title, ec.max_score, ei.score, ei.note
           FROM evaluation_items ei JOIN eval_criteria ec ON ec.id = ei.criteria_id
           WHERE ei.evaluation_id = %s ORDER BY ec.sort_order ASC, ec.id ASC"""
        if is_pg else
        """SELECT ei.criteria_id, ec.title, ec.max_score, ei.score, ei.note
           FROM evaluation_items ei JOIN eval_criteria ec ON ec.id = ei.criteria_id
           WHERE ei.evaluation_id = ? ORDER BY ec.sort_order ASC, ec.id ASC"""
    )
    c.execute(q_items, (ev_id,))
    items = [
        {"criteria_id": r[0], "title": r[1], "max_score": r[2] or 10, "score": r[3] or 0, "note": r[4] or ""}
        for r in c.fetchall()
    ]
    # الخصومات المترتبة على مخالفات نفس الفترة تُطرح من إجمالي التقييم
    deductions = _period_deductions(c, is_pg, member_sap, period)
    net_pct = None
    if total_score is not None and total_max:
        net_pct = round(max(0.0, (float(total_score) - deductions) / float(total_max)) * 100, 1)
    elif total_pct is not None:
        net_pct = total_pct
    return {
        "id": ev_id, "team_id": team_id, "team_name": team_name,
        "member_sap_id": member_sap, "member_name": member_name,
        "evaluator_sap_id": eval_sap, "evaluator_name": eval_name,
        "period_label": period, "general_note": note or "",
        "total_pct": round(total_pct, 1) if total_pct is not None else None,
        "total_score": total_score, "total_max": total_max,
        "deductions": deductions, "net_pct": net_pct,
        "acknowledged_at": str(ack_at) if ack_at else None,
        "ack_comment": ack_comment or "",
        "status": status or "approved",
        "review_note": review_note or "",
        "updated_at": str(updated_at) if updated_at else None,
        "items": items,
    }


_EVAL_SELECT = """
    SELECT ev.id, ev.team_id, t.name, ev.member_sap_id, mu.name,
           ev.evaluator_sap_id, eu.name, ev.period_label, ev.general_note, ev.total_pct, ev.updated_at,
           ev.total_score, ev.total_max, ev.acknowledged_at, ev.ack_comment, ev.status, ev.review_note
    FROM evaluations ev
    JOIN teams t ON t.id = ev.team_id
    LEFT JOIN users mu ON mu.sap_id = ev.member_sap_id
    LEFT JOIN users eu ON eu.sap_id = ev.evaluator_sap_id
"""


# ==================== البنود ====================

@router.get("/api/user/eval/criteria")
async def get_eval_criteria_user(current_user: Dict[str, object] = Depends(get_current_user)):
    """البنود الفعّالة — تظهر للعضو ليعرف على ماذا سيُقيَّم."""
    conn, is_pg = get_db()
    c = conn.cursor()
    criteria = _fetch_active_criteria(c, is_pg)
    conn.close()
    return {"criteria": criteria}


@router.get("/api/user/violations/ladder")
async def get_violation_ladder(current_user: Dict[str, object] = Depends(get_current_user)):
    """لائحة الجزاءات كاملة (البنود + سلّم العواقب) للاطلاع."""
    return {"ladder": VIOLATION_LADDER}


# ==================== تقييم العضو (عرض) ====================

@router.get("/api/user/eval/my")
async def get_my_evaluations(current_user: Dict[str, object] = Depends(get_current_user)):
    """تقييمات العضو الحالي مرتبة من الأحدث للأقدم، مع الخصومات والصافي وحالة الاطلاع."""
    sap_id = current_user.get("sap_id")
    conn, is_pg = get_db()
    c = conn.cursor()
    q = _EVAL_SELECT + (" WHERE ev.member_sap_id = %s AND ev.status = 'approved' ORDER BY ev.updated_at DESC, ev.id DESC" if is_pg
                        else " WHERE ev.member_sap_id = ? AND ev.status = 'approved' ORDER BY ev.updated_at DESC, ev.id DESC")
    c.execute(q, (sap_id,))
    result = [_evaluation_with_items(c, is_pg, r) for r in c.fetchall()]
    conn.close()
    return {"evaluations": result}


@router.post("/api/user/eval/{evaluation_id}/acknowledge")
async def acknowledge_evaluation(
    evaluation_id: int,
    request: Request,
    current_user: Dict[str, object] = Depends(get_current_user),
):
    """إقرار العضو بالاطلاع على تقييمه، مع تعليق اختياري يصل للقائد."""
    sap_id = current_user.get("sap_id")
    try:
        body = await request.json()
    except Exception:
        body = {}
    comment = str((body or {}).get("comment") or "").strip()[:500]
    conn, is_pg = get_db()
    c = conn.cursor()
    q = (
        "SELECT id, member_sap_id, evaluator_sap_id, period_label, status FROM evaluations WHERE id = %s" if is_pg
        else "SELECT id, member_sap_id, evaluator_sap_id, period_label, status FROM evaluations WHERE id = ?"
    )
    c.execute(q, (evaluation_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="التقييم غير موجود.")
    if row[1] != sap_id:
        conn.close()
        raise HTTPException(status_code=403, detail="يمكنك الإقرار بتقييمك أنت فقط.")
    if (row[4] or "approved") != "approved":
        conn.close()
        raise HTTPException(status_code=400, detail="التقييم يظهر لك بعد اعتماد الإدارة فقط.")
    q_upd = (
        "UPDATE evaluations SET acknowledged_at = CURRENT_TIMESTAMP, ack_comment = %s WHERE id = %s" if is_pg
        else "UPDATE evaluations SET acknowledged_at = CURRENT_TIMESTAMP, ack_comment = ? WHERE id = ?"
    )
    c.execute(q_upd, (comment, evaluation_id))
    # إشعار للقائد بإقرار العضو
    try:
        q_name = ("SELECT name FROM users WHERE sap_id = %s" if is_pg else "SELECT name FROM users WHERE sap_id = ?")
        c.execute(q_name, (sap_id,))
        member_name = (c.fetchone() or [sap_id])[0]
        create_notification(
            c, is_pg, row[2],
            "إقرار بالاطلاع على التقييم",
            f"{member_name} اطّلع على تقييمه لفترة {row[3]}." + (f" تعليقه: {comment}" if comment else ""),
            "team-eval",
        )
    except Exception:
        pass
    conn.commit()
    conn.close()
    return {"message": "تم تسجيل اطلاعك على التقييم."}


# ==================== التقييم الذاتي ====================

@router.post("/api/user/eval/self/submit")
async def submit_self_evaluation(
    request: Request,
    current_user: Dict[str, object] = Depends(get_current_user),
):
    """العضو يقيّم نفسه على بنود اللائحة قبل/بعد تقييم القائد — upsert لكل فريق+فترة."""
    sap_id = current_user.get("sap_id")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="صيغة الطلب غير صحيحة.")
    team_id = body.get("team_id")
    period = str(body.get("period_label") or "").strip()
    scores = body.get("scores") or []
    if not team_id or not period:
        raise HTTPException(status_code=400, detail="بيانات ناقصة: الفريق والفترة مطلوبة.")

    conn, is_pg = get_db()
    c = conn.cursor()
    try:
        q_member = (
            "SELECT COUNT(*) FROM user_teams WHERE sap_id = %s AND team_id = %s" if is_pg
            else "SELECT COUNT(*) FROM user_teams WHERE sap_id = ? AND team_id = ?"
        )
        c.execute(q_member, (sap_id, team_id))
        if c.fetchone()[0] == 0:
            raise HTTPException(status_code=403, detail="أنت لست عضوًا في هذا الفريق.")
        ensure_period_open(c, is_pg, period)

        criteria_map = {cr["id"]: cr for cr in _fetch_active_criteria(c, is_pg)}
        clean = []
        for s in scores:
            try:
                cid = int(s.get("criteria_id"))
                val = float(s.get("score"))
            except (TypeError, ValueError):
                continue
            cr = criteria_map.get(cid)
            if not cr:
                continue
            clean.append((cid, max(0.0, min(val, float(cr["max_score"] or 10)))))
        if not clean:
            raise HTTPException(status_code=400, detail="لم تصل أي درجات صالحة.")

        q_find = (
            "SELECT id FROM self_evaluations WHERE team_id = %s AND member_sap_id = %s AND period_label = %s" if is_pg
            else "SELECT id FROM self_evaluations WHERE team_id = ? AND member_sap_id = ? AND period_label = ?"
        )
        c.execute(q_find, (team_id, sap_id, period))
        row = c.fetchone()
        if row:
            se_id = row[0]
            q_upd = ("UPDATE self_evaluations SET updated_at = CURRENT_TIMESTAMP WHERE id = %s" if is_pg
                     else "UPDATE self_evaluations SET updated_at = CURRENT_TIMESTAMP WHERE id = ?")
            c.execute(q_upd, (se_id,))
            q_del = ("DELETE FROM self_evaluation_items WHERE self_eval_id = %s" if is_pg
                     else "DELETE FROM self_evaluation_items WHERE self_eval_id = ?")
            c.execute(q_del, (se_id,))
        else:
            q_ins = (
                "INSERT INTO self_evaluations (team_id, member_sap_id, period_label) VALUES (%s, %s, %s) RETURNING id" if is_pg
                else "INSERT INTO self_evaluations (team_id, member_sap_id, period_label) VALUES (?, ?, ?)"
            )
            c.execute(q_ins, (team_id, sap_id, period))
            se_id = c.fetchone()[0] if is_pg else c.lastrowid
        for cid, val in clean:
            q_item = (
                "INSERT INTO self_evaluation_items (self_eval_id, criteria_id, score) VALUES (%s, %s, %s)" if is_pg
                else "INSERT INTO self_evaluation_items (self_eval_id, criteria_id, score) VALUES (?, ?, ?)"
            )
            c.execute(q_item, (se_id, cid, val))
        conn.commit()
    except HTTPException:
        conn.rollback()
        conn.close()
        raise
    except Exception:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail="حدث خطأ أثناء حفظ التقييم الذاتي.")
    conn.close()
    return {"message": "تم حفظ تقييمك الذاتي."}


@router.get("/api/user/eval/self")
async def get_self_evaluation(
    team_id: int,
    period: str,
    current_user: Dict[str, object] = Depends(get_current_user),
):
    """تقييم العضو الذاتي لفريق وفترة (للعضو نفسه أو لقائد الفريق)."""
    sap_id = current_user.get("sap_id")
    conn, is_pg = get_db()
    c = conn.cursor()
    q = (
        "SELECT id, member_sap_id FROM self_evaluations WHERE team_id = %s AND period_label = %s AND member_sap_id = %s" if is_pg
        else "SELECT id, member_sap_id FROM self_evaluations WHERE team_id = ? AND period_label = ? AND member_sap_id = ?"
    )
    c.execute(q, (team_id, period, sap_id))
    row = c.fetchone()
    if not row:
        conn.close()
        return {"scores": {}}
    q_items = (
        "SELECT criteria_id, score FROM self_evaluation_items WHERE self_eval_id = %s" if is_pg
        else "SELECT criteria_id, score FROM self_evaluation_items WHERE self_eval_id = ?"
    )
    c.execute(q_items, (row[0],))
    rows = c.fetchall()
    conn.close()
    return {"scores": {str(r[0]): r[1] for r in rows}}


# ==================== سياق القائد وتسجيل التقييم ====================

@router.get("/api/user/eval/leader/context")
async def get_leader_eval_context(current_user: Dict[str, object] = Depends(get_current_user)):
    """سياق القائد: البنود + الفرق التي يقودها + أعضاء كل فريق."""
    sap_id = current_user.get("sap_id")
    conn, is_pg = get_db()
    c = conn.cursor()
    criteria = _fetch_active_criteria(c, is_pg)
    q_teams = (
        "SELECT t.id, t.name FROM user_teams ut JOIN teams t ON t.id = ut.team_id WHERE ut.sap_id = %s AND ut.role_in_team LIKE %s ORDER BY t.name ASC"
        if is_pg else
        "SELECT t.id, t.name FROM user_teams ut JOIN teams t ON t.id = ut.team_id WHERE ut.sap_id = ? AND ut.role_in_team LIKE ? ORDER BY t.name ASC"
    )
    c.execute(q_teams, (sap_id, EVAL_LEADER_ROLE_PREFIX + "%"))
    teams = []
    for tid, tname in c.fetchall():
        q_members = (
            """SELECT u.sap_id, u.name, u.department, ut.role_in_team
               FROM user_teams ut JOIN users u ON u.sap_id = ut.sap_id
               WHERE ut.team_id = %s ORDER BY u.name ASC"""
            if is_pg else
            """SELECT u.sap_id, u.name, u.department, ut.role_in_team
               FROM user_teams ut JOIN users u ON u.sap_id = ut.sap_id
               WHERE ut.team_id = ? ORDER BY u.name ASC"""
        )
        c.execute(q_members, (tid,))
        members = [
            {"sap_id": r[0], "name": r[1], "department": r[2] or "", "role_in_team": r[3] or "", "is_me": r[0] == sap_id}
            for r in c.fetchall()
        ]
        teams.append({"id": tid, "name": tname, "members": members})
    violation_criteria = _fetch_active_criteria(c, is_pg, kind="violation")
    conn.close()
    return {"criteria": criteria, "violation_criteria": violation_criteria, "teams": teams}


@router.get("/api/user/eval/leader/team/{team_id}")
async def get_team_evaluations_for_period(
    team_id: int,
    period: str,
    current_user: Dict[str, object] = Depends(get_current_user),
):
    """تقييمات أعضاء فريق في فترة محددة + تقييماتهم الذاتية + خصوماتهم — للقائد فقط."""
    sap_id = current_user.get("sap_id")
    conn, is_pg = get_db()
    c = conn.cursor()
    if not _user_is_team_leader(c, is_pg, sap_id, team_id):
        conn.close()
        raise HTTPException(status_code=403, detail="تقييم الأعضاء متاح لقائد الفريق فقط.")
    q = _EVAL_SELECT + (" WHERE ev.team_id = %s AND ev.period_label = %s" if is_pg
                        else " WHERE ev.team_id = ? AND ev.period_label = ?")
    c.execute(q, (team_id, period))
    evaluations = [_evaluation_with_items(c, is_pg, r) for r in c.fetchall()]

    # التقييمات الذاتية لأعضاء الفريق في نفس الفترة
    q_self = (
        """SELECT se.member_sap_id, sei.criteria_id, sei.score
           FROM self_evaluations se JOIN self_evaluation_items sei ON sei.self_eval_id = se.id
           WHERE se.team_id = %s AND se.period_label = %s""" if is_pg else
        """SELECT se.member_sap_id, sei.criteria_id, sei.score
           FROM self_evaluations se JOIN self_evaluation_items sei ON sei.self_eval_id = se.id
           WHERE se.team_id = ? AND se.period_label = ?"""
    )
    c.execute(q_self, (team_id, period))
    self_scores: Dict[str, Dict[str, float]] = {}
    for member, cid, score in c.fetchall():
        self_scores.setdefault(member, {})[str(cid)] = score
    conn.close()
    return {"evaluations": evaluations, "self_scores": self_scores}


@router.post("/api/user/eval/submit")
async def submit_member_evaluation(
    request: Request,
    current_user: Dict[str, object] = Depends(get_current_user),
):
    """حفظ/تحديث تقييم عضو (upsert لكل فريق+عضو+فترة) + إشعار للعضو."""
    sap_id = current_user.get("sap_id")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="صيغة الطلب غير صحيحة.")

    team_id = body.get("team_id")
    member_sap = str(body.get("member_sap_id") or "").strip()
    period = str(body.get("period_label") or "").strip()
    general_note = str(body.get("general_note") or "").strip()
    scores = body.get("scores") or []

    if not team_id or not member_sap or not period:
        raise HTTPException(status_code=400, detail="بيانات ناقصة: الفريق والعضو والفترة مطلوبة.")
    if len(period) > 40:
        raise HTTPException(status_code=400, detail="اسم الفترة طويل جدًا.")
    if member_sap == sap_id:
        raise HTTPException(status_code=400, detail="لا يمكنك تقييم نفسك.")

    conn, is_pg = get_db()
    c = conn.cursor()
    try:
        if not _user_is_team_leader(c, is_pg, sap_id, int(team_id)):
            raise HTTPException(status_code=403, detail="تقييم الأعضاء متاح لقائد الفريق فقط.")
        ensure_period_open(c, is_pg, period)

        q_member = (
            "SELECT COUNT(*) FROM user_teams WHERE sap_id = %s AND team_id = %s" if is_pg
            else "SELECT COUNT(*) FROM user_teams WHERE sap_id = ? AND team_id = ?"
        )
        c.execute(q_member, (member_sap, team_id))
        if c.fetchone()[0] == 0:
            raise HTTPException(status_code=400, detail="هذا العضو ليس ضمن هذا الفريق.")

        criteria = _fetch_active_criteria(c, is_pg)
        criteria_map = {cr["id"]: cr for cr in criteria}
        if not criteria_map:
            raise HTTPException(status_code=400, detail="لا توجد بنود تقييم فعّالة بعد. راجع الإدارة.")

        clean_scores = []
        total_score = 0.0
        total_max = 0.0
        for s in scores:
            try:
                cid = int(s.get("criteria_id"))
                val = float(s.get("score"))
            except (TypeError, ValueError):
                continue
            cr = criteria_map.get(cid)
            if not cr:
                continue
            max_s = float(cr["max_score"] or 10)
            val = max(0.0, min(val, max_s))
            clean_scores.append((cid, val, str(s.get("note") or "").strip()))
            total_score += val
            total_max += max_s
        if not clean_scores:
            raise HTTPException(status_code=400, detail="لم تصل أي درجات صالحة.")
        total_pct = round((total_score / total_max) * 100, 1) if total_max > 0 else None

        q_find = (
            "SELECT id FROM evaluations WHERE team_id = %s AND member_sap_id = %s AND period_label = %s" if is_pg
            else "SELECT id FROM evaluations WHERE team_id = ? AND member_sap_id = ? AND period_label = ?"
        )
        c.execute(q_find, (team_id, member_sap, period))
        row = c.fetchone()
        if row:
            eval_id = row[0]
            q_upd = (
                "UPDATE evaluations SET evaluator_sap_id = %s, general_note = %s, total_pct = %s, total_score = %s, total_max = %s, status = 'pending_review', review_note = '', reviewed_by = '', reviewed_at = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = %s" if is_pg
                else "UPDATE evaluations SET evaluator_sap_id = ?, general_note = ?, total_pct = ?, total_score = ?, total_max = ?, status = 'pending_review', review_note = '', reviewed_by = '', reviewed_at = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = ?"
            )
            c.execute(q_upd, (sap_id, general_note, total_pct, total_score, total_max, eval_id))
            q_del = ("DELETE FROM evaluation_items WHERE evaluation_id = %s" if is_pg
                     else "DELETE FROM evaluation_items WHERE evaluation_id = ?")
            c.execute(q_del, (eval_id,))
        else:
            q_ins = (
                "INSERT INTO evaluations (team_id, member_sap_id, evaluator_sap_id, period_label, general_note, total_pct, total_score, total_max, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'pending_review') RETURNING id" if is_pg
                else "INSERT INTO evaluations (team_id, member_sap_id, evaluator_sap_id, period_label, general_note, total_pct, total_score, total_max, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending_review')"
            )
            c.execute(q_ins, (team_id, member_sap, sap_id, period, general_note, total_pct, total_score, total_max))
            eval_id = c.fetchone()[0] if is_pg else c.lastrowid

        for cid, val, note in clean_scores:
            q_item = (
                "INSERT INTO evaluation_items (evaluation_id, criteria_id, score, note) VALUES (%s, %s, %s, %s)" if is_pg
                else "INSERT INTO evaluation_items (evaluation_id, criteria_id, score, note) VALUES (?, ?, ?, ?)"
            )
            c.execute(q_item, (eval_id, cid, val, note))

        # إشعار للإدارة بوجود تقييم بانتظار الاعتماد (العضو يُشعَر عند الاعتماد فقط)
        q_team = ("SELECT name FROM teams WHERE id = %s" if is_pg else "SELECT name FROM teams WHERE id = ?")
        c.execute(q_team, (team_id,))
        team_name = (c.fetchone() or ["فريقك"])[0]
        q_mn = ("SELECT name FROM users WHERE sap_id = %s" if is_pg else "SELECT name FROM users WHERE sap_id = ?")
        c.execute(q_mn, (member_sap,))
        member_name = (c.fetchone() or [member_sap])[0]
        notify_all_admins(
            c, is_pg,
            "تقييم جديد بانتظار الاعتماد",
            f"قائد {team_name} سجّل تقييم {member_name} لفترة {period}. راجعه من تبويب «بنود تقييم الأعضاء».",
            "admin-tab-eval-criteria",
        )
        deductions = _period_deductions(c, is_pg, member_sap, period)
        conn.commit()
    except HTTPException:
        conn.rollback()
        conn.close()
        raise
    except Exception:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail="حدث خطأ أثناء حفظ التقييم. حاول مرة أخرى.")
    conn.close()
    net = round(max(0.0, (total_score - deductions) / total_max) * 100, 1) if total_max else None
    return {"message": "تم حفظ التقييم — بانتظار اعتماد الإدارة ليظهر للعضو.", "evaluation_id": eval_id, "total_pct": total_pct, "net_pct": net, "status": "pending_review"}


# ==================== سجل المخالفات (لائحة الصيانة الذاتية) ====================

@router.post("/api/user/violations/record")
async def record_violation(
    request: Request,
    current_user: Dict[str, object] = Depends(get_current_user),
):
    """القائد يسجّل مخالفة على عضو: النظام يحسب رقم التكرار تلقائيًا ويطبّق جزاء اللائحة.
    لو الجزاء خصم درجات، يُخصم تلقائيًا من إجمالي تقييم العضو لنفس الفترة."""
    sap_id = current_user.get("sap_id")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="صيغة الطلب غير صحيحة.")
    team_id = body.get("team_id")
    member_sap = str(body.get("member_sap_id") or "").strip()
    criteria_id = body.get("criteria_id")
    period = str(body.get("period_label") or "").strip()
    note = str(body.get("note") or "").strip()[:500]
    if not team_id or not member_sap or not criteria_id or not period:
        raise HTTPException(status_code=400, detail="بيانات ناقصة: الفريق والعضو والبند والفترة مطلوبة.")
    if member_sap == sap_id:
        raise HTTPException(status_code=400, detail="لا يمكنك تسجيل مخالفة على نفسك.")

    conn, is_pg = get_db()
    c = conn.cursor()
    try:
        if not _user_is_team_leader(c, is_pg, sap_id, int(team_id)):
            raise HTTPException(status_code=403, detail="تسجيل المخالفات متاح لقائد الفريق فقط.")
        ensure_period_open(c, is_pg, period)
        q_member = (
            "SELECT u.name FROM user_teams ut JOIN users u ON u.sap_id = ut.sap_id WHERE ut.sap_id = %s AND ut.team_id = %s" if is_pg
            else "SELECT u.name FROM user_teams ut JOIN users u ON u.sap_id = ut.sap_id WHERE ut.sap_id = ? AND ut.team_id = ?"
        )
        c.execute(q_member, (member_sap, team_id))
        mrow = c.fetchone()
        if not mrow:
            raise HTTPException(status_code=400, detail="هذا العضو ليس ضمن هذا الفريق.")
        member_name = mrow[0]

        # البند + موقعه في اللائحة
        q_cr = (
            "SELECT title, sort_order FROM eval_criteria WHERE id = %s" if is_pg
            else "SELECT title, sort_order FROM eval_criteria WHERE id = ?"
        )
        c.execute(q_cr, (criteria_id,))
        crow = c.fetchone()
        if not crow:
            raise HTTPException(status_code=404, detail="بند المخالفة غير موجود.")
        cr_title, sort_order = crow
        ladder_item = VIOLATION_LADDER[(sort_order or 1) - 1] if 1 <= (sort_order or 1) <= len(VIOLATION_LADDER) else None

        # حساب رقم التكرار التراكمي لهذا العضو على هذا البند
        q_count = (
            "SELECT COUNT(*) FROM violation_records WHERE member_sap_id = %s AND criteria_id = %s" if is_pg
            else "SELECT COUNT(*) FROM violation_records WHERE member_sap_id = ? AND criteria_id = ?"
        )
        c.execute(q_count, (member_sap, criteria_id))
        occurrence = c.fetchone()[0] + 1
        step = None
        if ladder_item:
            step = ladder_item["ladder"][min(occurrence, len(ladder_item["ladder"])) - 1]
        consequence = step["consequence"] if step else "يُراجع من الإدارة"
        occ_label = step["label"] if step and occurrence <= 5 else f"المرة رقم {occurrence}"
        points = float(step["points"]) if step else 0.0

        q_ins = (
            """INSERT INTO violation_records
               (team_id, member_sap_id, criteria_id, occurrence_no, consequence_text, points_deducted, period_label, note, recorded_by)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""" if is_pg else
            """INSERT INTO violation_records
               (team_id, member_sap_id, criteria_id, occurrence_no, consequence_text, points_deducted, period_label, note, recorded_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"""
        )
        c.execute(q_ins, (team_id, member_sap, criteria_id, occurrence, consequence, points, period, note, sap_id))
        rec_id = c.fetchone()[0] if is_pg else c.lastrowid

        # إشعار للعضو بالمخالفة وجزائها
        create_notification(
            c, is_pg, member_sap,
            f"مخالفة مسجّلة: {cr_title}",
            f"{occ_label} — الجزاء حسب اللائحة: {consequence}.",
            "eval",
        )
        # من ثاني مرة: خطة تطوير تلقائية مرتبطة بالبند (مع اقتراح تدريب من مصفوفة المهارات)
        maybe_create_dev_action(c, is_pg, int(team_id), member_sap, int(criteria_id), cr_title, occurrence, rec_id, period)
        # من ثالث مرة فأكثر يُخطَر مديرو المنصة (المخالفة وصلت مستوى الإبلاغ)
        if occurrence >= 3:
            notify_all_admins(
                c, is_pg,
                f"مخالفة متكررة ({occ_label})",
                f"{member_name}: {cr_title} — الجزاء: {consequence}.",
                "admin-tab-eval-criteria",
            )
        conn.commit()
    except HTTPException:
        conn.rollback()
        conn.close()
        raise
    except Exception:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail="حدث خطأ أثناء تسجيل المخالفة.")
    conn.close()
    return {
        "message": "تم تسجيل المخالفة وتطبيق الجزاء.",
        "record": {
            "id": rec_id, "occurrence_no": occurrence, "occurrence_label": occ_label,
            "consequence": consequence, "points_deducted": points,
        },
    }


@router.get("/api/user/violations/my")
async def get_my_violations(current_user: Dict[str, object] = Depends(get_current_user)):
    """سجل مخالفات العضو الحالي."""
    sap_id = current_user.get("sap_id")
    conn, is_pg = get_db()
    c = conn.cursor()
    q = (
        """SELECT vr.id, vr.criteria_id, ec.title, vr.occurrence_no, vr.consequence_text,
                  vr.points_deducted, vr.period_label, vr.note, vr.created_at, t.name
           FROM violation_records vr
           LEFT JOIN eval_criteria ec ON ec.id = vr.criteria_id
           LEFT JOIN teams t ON t.id = vr.team_id
           WHERE vr.member_sap_id = %s ORDER BY vr.created_at DESC, vr.id DESC LIMIT 100""" if is_pg else
        """SELECT vr.id, vr.criteria_id, ec.title, vr.occurrence_no, vr.consequence_text,
                  vr.points_deducted, vr.period_label, vr.note, vr.created_at, t.name
           FROM violation_records vr
           LEFT JOIN eval_criteria ec ON ec.id = vr.criteria_id
           LEFT JOIN teams t ON t.id = vr.team_id
           WHERE vr.member_sap_id = ? ORDER BY vr.created_at DESC, vr.id DESC LIMIT 100"""
    )
    c.execute(q, (sap_id,))
    rows = c.fetchall()
    conn.close()
    return {"violations": [
        {"id": r[0], "criteria_id": r[1], "title": r[2] or "", "occurrence_no": r[3],
         "consequence": r[4] or "", "points_deducted": r[5] or 0, "period_label": r[6] or "",
         "note": r[7] or "", "created_at": str(r[8]), "team_name": r[9] or ""}
        for r in rows
    ]}


@router.get("/api/user/violations/leader/team/{team_id}")
async def get_team_violations(
    team_id: int,
    current_user: Dict[str, object] = Depends(get_current_user),
):
    """مخالفات أعضاء الفريق — للقائد فقط."""
    sap_id = current_user.get("sap_id")
    conn, is_pg = get_db()
    c = conn.cursor()
    if not _user_is_team_leader(c, is_pg, sap_id, team_id):
        conn.close()
        raise HTTPException(status_code=403, detail="عرض مخالفات الفريق متاح لقائد الفريق فقط.")
    q = (
        """SELECT vr.id, vr.member_sap_id, u.name, vr.criteria_id, ec.title, vr.occurrence_no,
                  vr.consequence_text, vr.points_deducted, vr.period_label, vr.note, vr.created_at
           FROM violation_records vr
           LEFT JOIN eval_criteria ec ON ec.id = vr.criteria_id
           LEFT JOIN users u ON u.sap_id = vr.member_sap_id
           WHERE vr.team_id = %s ORDER BY vr.created_at DESC, vr.id DESC LIMIT 200""" if is_pg else
        """SELECT vr.id, vr.member_sap_id, u.name, vr.criteria_id, ec.title, vr.occurrence_no,
                  vr.consequence_text, vr.points_deducted, vr.period_label, vr.note, vr.created_at
           FROM violation_records vr
           LEFT JOIN eval_criteria ec ON ec.id = vr.criteria_id
           LEFT JOIN users u ON u.sap_id = vr.member_sap_id
           WHERE vr.team_id = ? ORDER BY vr.created_at DESC, vr.id DESC LIMIT 200"""
    )
    c.execute(q, (team_id,))
    rows = c.fetchall()
    conn.close()
    return {"violations": [
        {"id": r[0], "member_sap_id": r[1], "member_name": r[2] or r[1], "criteria_id": r[3],
         "title": r[4] or "", "occurrence_no": r[5], "consequence": r[6] or "",
         "points_deducted": r[7] or 0, "period_label": r[8] or "", "note": r[9] or "",
         "created_at": str(r[10])}
        for r in rows
    ]}


@router.delete("/api/user/violations/{record_id}")
async def delete_violation(
    record_id: int,
    current_user: Dict[str, object] = Depends(get_current_user),
):
    """حذف مخالفة مسجّلة بالخطأ — قائد الفريق المعني فقط. (الحذف لا يعيد ترقيم السجلات الأقدم.)"""
    sap_id = current_user.get("sap_id")
    conn, is_pg = get_db()
    c = conn.cursor()
    q = (
        "SELECT team_id, period_label FROM violation_records WHERE id = %s" if is_pg
        else "SELECT team_id, period_label FROM violation_records WHERE id = ?"
    )
    c.execute(q, (record_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="السجل غير موجود.")
    ensure_period_open(c, is_pg, row[1] or "")
    if not _user_is_team_leader(c, is_pg, sap_id, row[0]):
        conn.close()
        raise HTTPException(status_code=403, detail="حذف المخالفات متاح لقائد الفريق فقط.")
    q_del = (
        "DELETE FROM violation_records WHERE id = %s" if is_pg
        else "DELETE FROM violation_records WHERE id = ?"
    )
    c.execute(q_del, (record_id,))
    conn.commit()
    conn.close()
    return {"message": "تم حذف المخالفة."}


# ==================== الإشعارات ====================

def _now_utc_str() -> str:
    from datetime import datetime as _dt
    return _dt.utcnow().strftime("%Y-%m-%d %H:%M:%S")


@router.get("/api/user/notifications")
async def get_my_notifications(current_user: Dict[str, object] = Depends(get_current_user)):
    sap_id = current_user.get("sap_id")
    conn, is_pg = get_db()
    c = conn.cursor()
    q = (
        "SELECT id, title, body, link_tab, is_read, created_at FROM notifications WHERE sap_id = %s ORDER BY id DESC LIMIT 30" if is_pg
        else "SELECT id, title, body, link_tab, is_read, created_at FROM notifications WHERE sap_id = ? ORDER BY id DESC LIMIT 30"
    )
    c.execute(q, (sap_id,))
    rows = c.fetchall()
    q_unread = (
        "SELECT COUNT(*) FROM notifications WHERE sap_id = %s AND is_read = 0" if is_pg
        else "SELECT COUNT(*) FROM notifications WHERE sap_id = ? AND is_read = 0"
    )
    c.execute(q_unread, (sap_id,))
    unread = c.fetchone()[0]
    conn.close()
    return [
        {"id": r[0], "title": r[1], "body": r[2] or "", "link_tab": r[3] or "",
         "is_read": bool(r[4]), "created_at": str(r[5])}
        for r in rows
    ]


@router.post("/api/user/notifications/mark-read")
async def mark_notifications_read(
    request: Request,
    current_user: Dict[str, object] = Depends(get_current_user),
):
    sap_id = current_user.get("sap_id")
    try:
        body = await request.json()
    except Exception:
        body = {}
    notif_id = (body or {}).get("id")
    conn, is_pg = get_db()
    c = conn.cursor()
    if notif_id:
        q = (
            "UPDATE notifications SET is_read = 1, read_at = COALESCE(read_at, %s) WHERE id = %s AND sap_id = %s" if is_pg
            else "UPDATE notifications SET is_read = 1, read_at = COALESCE(read_at, ?) WHERE id = ? AND sap_id = ?"
        )
        c.execute(q, (_now_utc_str(), notif_id, sap_id))
    else:
        q = (
            "UPDATE notifications SET is_read = 1, read_at = COALESCE(read_at, %s) WHERE sap_id = %s AND is_read = 0" if is_pg
            else "UPDATE notifications SET is_read = 1, read_at = COALESCE(read_at, ?) WHERE sap_id = ? AND is_read = 0"
        )
        c.execute(q, (_now_utc_str(), sap_id))
    conn.commit()
    conn.close()
    return {"message": "تم."}


# ==================== إشعارات المشرفين ====================

@router.get("/api/admin/notifications")
async def get_admin_notifications(admin: Dict[str, object] = Depends(get_current_admin)):
    sap_id = admin.get("sap_id")
    conn, is_pg = get_db()
    c = conn.cursor()
    q = (
        "SELECT id, title, body, link_tab, is_read, created_at FROM notifications WHERE sap_id = %s ORDER BY id DESC LIMIT 30" if is_pg
        else "SELECT id, title, body, link_tab, is_read, created_at FROM notifications WHERE sap_id = ? ORDER BY id DESC LIMIT 30"
    )
    c.execute(q, (sap_id,))
    rows = c.fetchall()
    conn.close()
    return [
        {"id": r[0], "title": r[1], "body": r[2] or "", "link_tab": r[3] or "",
         "is_read": bool(r[4]), "created_at": str(r[5])}
        for r in rows
    ]


@router.post("/api/admin/notifications/mark-read")
async def mark_admin_notifications_read(request: Request, admin: Dict[str, object] = Depends(get_current_admin)):
    sap_id = admin.get("sap_id")
    try:
        body = await request.json()
    except Exception:
        body = {}
    notif_id = (body or {}).get("id")
    conn, is_pg = get_db()
    c = conn.cursor()
    if notif_id:
        q = (
            "UPDATE notifications SET is_read = 1 WHERE id = %s AND sap_id = %s" if is_pg
            else "UPDATE notifications SET is_read = 1 WHERE id = ? AND sap_id = ?"
        )
        c.execute(q, (notif_id, sap_id))
    else:
        q = (
            "UPDATE notifications SET is_read = 1 WHERE sap_id = %s" if is_pg
            else "UPDATE notifications SET is_read = 1 WHERE sap_id = ?"
        )
        c.execute(q, (sap_id,))
    conn.commit()
    conn.close()
    return {"message": "تم."}


# ==================== تقرير PDF لتقييم عضو ====================

_AR_FONT = "AmiriEval"
_AR_FONT_REGISTERED = False


def _ar(text) -> str:
    return get_display(arabic_reshaper.reshape(str(text)))


def _register_ar_font():
    global _AR_FONT_REGISTERED
    if not _AR_FONT_REGISTERED:
        pdfmetrics.registerFont(TTFont(_AR_FONT, str(BASE_DIR / "fonts" / "Amiri-Regular.ttf")))
        _AR_FONT_REGISTERED = True


def _build_evaluation_pdf(ev: Dict[str, object], violations: List[Dict[str, object]], self_scores: Optional[Dict[int, float]] = None) -> bytes:
    _register_ar_font()
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    W, H = A4
    y = H - 2 * cm

    c.setFont(_AR_FONT, 18)
    c.drawCentredString(W / 2, y, _ar("تقرير تقييم عضو — برنامج الصيانة الذاتية"))
    y -= 1.2 * cm
    c.setFont(_AR_FONT, 12)
    lines = [
        f"العضو: {ev['member_name'] or ''} ({ev['member_sap_id']})",
        f"الفريق: {ev['team_name']}    فترة التقييم: {ev['period_label']}",
        f"المقيِّم: {ev['evaluator_name'] or ''}",
        f"إجمالي التقييم قبل الخصومات: {ev['total_pct'] if ev['total_pct'] is not None else '-'}%",
        f"خصومات المخالفات: {ev['deductions']} درجة",
        f"صافي التقييم: {ev['net_pct'] if ev['net_pct'] is not None else '-'}%",
    ]
    for line in lines:
        c.drawRightString(W - 2 * cm, y, _ar(line))
        y -= 0.85 * cm

    y -= 0.4 * cm
    c.setFont(_AR_FONT, 14)
    c.drawRightString(W - 2 * cm, y, _ar("تفصيل درجات البنود:"))
    y -= 0.9 * cm
    c.setFont(_AR_FONT, 11)
    for it in ev["items"]:
        line = f"• {it['title']}: {it['score']} / {it['max_score']}"
        c.drawRightString(W - 2 * cm, y, _ar(line))
        y -= 0.75 * cm
        if self_scores and it["criteria_id"] in self_scores:
            self_val = self_scores[it["criteria_id"]]
            gap = round(float(it["score"]) - float(self_val), 1)
            gap_txt = f"+{gap}" if gap > 0 else str(gap)
            c.setFont(_AR_FONT, 10)
            c.setFillColor(colors.HexColor("#6d28d9"))
            c.drawRightString(W - 2.6 * cm, y, _ar(f"تقييم العضو الذاتي: {self_val} — فرق القائد عن الذاتي: {gap_txt}"))
            c.setFillColor(colors.black)
            y -= 0.7 * cm
            c.setFont(_AR_FONT, 11)
        if it.get("note"):
            c.setFont(_AR_FONT, 10)
            c.drawRightString(W - 2.6 * cm, y, _ar(f"ملاحظة: {it['note']}"))
            y -= 0.7 * cm
            c.setFont(_AR_FONT, 11)
        if y < 3 * cm:
            c.showPage()
            y = H - 2 * cm
            c.setFont(_AR_FONT, 11)

    if ev.get("general_note"):
        y -= 0.3 * cm
        c.drawRightString(W - 2 * cm, y, _ar(f"ملاحظة القائد: {ev['general_note']}"))
        y -= 0.85 * cm

    if violations:
        y -= 0.4 * cm
        c.setFont(_AR_FONT, 14)
        c.drawRightString(W - 2 * cm, y, _ar("المخالفات المسجّلة في هذه الفترة:"))
        y -= 0.9 * cm
        c.setFont(_AR_FONT, 11)
        for v in violations:
            line = f"• {v['title']} (المرة {v['occurrence_no']}): {v['consequence']}"
            c.drawRightString(W - 2 * cm, y, _ar(line))
            y -= 0.75 * cm
            if y < 3 * cm:
                c.showPage()
                y = H - 2 * cm
                c.setFont(_AR_FONT, 11)

    if ev.get("acknowledged_at"):
        y -= 0.4 * cm
        c.setFont(_AR_FONT, 11)
        c.drawRightString(W - 2 * cm, y, _ar(f"إقرار العضو بالاطلاع: نعم ({ev['acknowledged_at']})"))
        y -= 0.75 * cm
        if ev.get("ack_comment"):
            c.drawRightString(W - 2 * cm, y, _ar(f"تعليق العضو: {ev['ack_comment']}"))

    c.setFont(_AR_FONT, 9)
    c.setFillColor(colors.grey)
    c.drawCentredString(W / 2, 1.2 * cm, _ar(f"صادر من منصة {site_config.platform_full()} — {site_config.get('factory_name')}"))
    c.save()
    buf.seek(0)
    return buf.read()


@router.get("/api/user/eval/{evaluation_id}/pdf")
async def download_evaluation_pdf(
    evaluation_id: int,
    current_user: Dict[str, object] = Depends(get_current_user),
):
    """تحميل تقرير PDF للتقييم — للعضو صاحبه، أو قائد فريقه، أو الإدارة."""
    sap_id = current_user.get("sap_id")
    conn, is_pg = get_db()
    c = conn.cursor()
    q = _EVAL_SELECT + (" WHERE ev.id = %s" if is_pg else " WHERE ev.id = ?")
    c.execute(q, (evaluation_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="التقييم غير موجود.")
    ev = _evaluation_with_items(c, is_pg, row)
    is_owner = ev["member_sap_id"] == sap_id
    is_leader = _user_is_team_leader(c, is_pg, sap_id, ev["team_id"])
    if not (is_owner or is_leader):
        conn.close()
        raise HTTPException(status_code=403, detail="غير مصرّح لك بتحميل هذا التقرير.")
    if is_owner and not is_leader and ev.get("status") != "approved":
        conn.close()
        raise HTTPException(status_code=403, detail="التقرير يتاح بعد اعتماد الإدارة للتقييم.")

    # التقييم الذاتي لنفس الفترة — لعرض فجوة «ذاتي / القائد» في التقرير
    self_scores = {}
    q_se = (
        """SELECT sei.criteria_id, sei.score FROM self_evaluations se
           JOIN self_evaluation_items sei ON sei.self_eval_id = se.id
           WHERE se.team_id = %s AND se.member_sap_id = %s AND se.period_label = %s""" if is_pg else
        """SELECT sei.criteria_id, sei.score FROM self_evaluations se
           JOIN self_evaluation_items sei ON sei.self_eval_id = se.id
           WHERE se.team_id = ? AND se.member_sap_id = ? AND se.period_label = ?"""
    )
    c.execute(q_se, (ev["team_id"], ev["member_sap_id"], ev["period_label"]))
    for cid, sc in c.fetchall():
        self_scores[cid] = sc

    q_v = (
        """SELECT vr.occurrence_no, vr.consequence_text, ec.title
           FROM violation_records vr LEFT JOIN eval_criteria ec ON ec.id = vr.criteria_id
           WHERE vr.member_sap_id = %s AND vr.period_label = %s ORDER BY vr.id ASC""" if is_pg else
        """SELECT vr.occurrence_no, vr.consequence_text, ec.title
           FROM violation_records vr LEFT JOIN eval_criteria ec ON ec.id = vr.criteria_id
           WHERE vr.member_sap_id = ? AND vr.period_label = ? ORDER BY vr.id ASC"""
    )
    c.execute(q_v, (ev["member_sap_id"], ev["period_label"]))
    violations = [{"occurrence_no": r[0], "consequence": r[1] or "", "title": r[2] or ""} for r in c.fetchall()]
    conn.close()

    pdf_bytes = _build_evaluation_pdf(ev, violations, self_scores)
    filename = f"evaluation-{ev['member_sap_id']}-{ev['period_label']}.pdf"
    return StreamingResponse(
        io.BytesIO(pdf_bytes), media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ==================== إدارة البنود (الأدمن) ====================

@router.get("/api/admin/eval/criteria")
async def admin_list_eval_criteria(_admin: Dict[str, object] = Depends(require_permission("teams"))):
    conn, is_pg = get_db()
    c = conn.cursor()
    c.execute("SELECT id, title, description, max_score, sort_order, is_active, kind FROM eval_criteria ORDER BY sort_order ASC, id ASC")
    criteria = [
        {"id": r[0], "title": r[1], "description": r[2] or "", "max_score": r[3] or 10, "sort_order": r[4] or 0, "is_active": r[5], "kind": r[6] or "positive"}
        for r in c.fetchall()
    ]
    conn.close()
    return {"criteria": criteria}


@router.post("/api/admin/eval/criteria/add")
async def admin_add_eval_criteria(
    title: str = Form(...),
    description: str = Form(""),
    max_score: int = Form(10),
    kind: str = Form("positive"),
    _admin: Dict[str, object] = Depends(require_permission("teams")),
):
    title = title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="عنوان البند مطلوب.")
    if kind not in ("positive", "violation"):
        kind = "positive"
    max_score = max(1, min(int(max_score or 10), 100))
    conn, is_pg = get_db()
    c = conn.cursor()
    c.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM eval_criteria")
    next_order = c.fetchone()[0]
    q = (
        "INSERT INTO eval_criteria (title, description, max_score, sort_order, is_active, kind) VALUES (%s, %s, %s, %s, 1, %s)" if is_pg
        else "INSERT INTO eval_criteria (title, description, max_score, sort_order, is_active, kind) VALUES (?, ?, ?, ?, 1, ?)"
    )
    c.execute(q, (title, description.strip(), max_score, next_order, kind))
    conn.commit()
    conn.close()
    return {"message": "تمت إضافة البند بنجاح."}


@router.post("/api/admin/eval/criteria/{criteria_id}/update")
async def admin_update_eval_criteria(
    criteria_id: int,
    title: str = Form(...),
    description: str = Form(""),
    max_score: int = Form(10),
    sort_order: int = Form(0),
    _admin: Dict[str, object] = Depends(require_permission("teams")),
):
    title = title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="عنوان البند مطلوب.")
    max_score = max(1, min(int(max_score or 10), 100))
    conn, is_pg = get_db()
    c = conn.cursor()
    q = (
        "UPDATE eval_criteria SET title = %s, description = %s, max_score = %s, sort_order = %s WHERE id = %s" if is_pg
        else "UPDATE eval_criteria SET title = ?, description = ?, max_score = ?, sort_order = ? WHERE id = ?"
    )
    c.execute(q, (title, description.strip(), max_score, sort_order, criteria_id))
    conn.commit()
    conn.close()
    return {"message": "تم تحديث البند بنجاح."}


@router.post("/api/admin/eval/criteria/{criteria_id}/toggle")
async def admin_toggle_eval_criteria(
    criteria_id: int,
    _admin: Dict[str, object] = Depends(require_permission("teams")),
):
    conn, is_pg = get_db()
    c = conn.cursor()
    q = (
        "UPDATE eval_criteria SET is_active = 1 - is_active WHERE id = %s" if is_pg
        else "UPDATE eval_criteria SET is_active = 1 - is_active WHERE id = ?"
    )
    c.execute(q, (criteria_id,))
    conn.commit()
    conn.close()
    return {"message": "تم تغيير حالة البند."}


@router.get("/api/admin/eval/overview")
async def admin_eval_overview(_admin: Dict[str, object] = Depends(require_permission("teams"))):
    """أحدث التقييمات عبر كل الفرق — لمتابعة الإدارة."""
    conn, is_pg = get_db()
    c = conn.cursor()
    c.execute(_EVAL_SELECT + " ORDER BY ev.updated_at DESC, ev.id DESC LIMIT 100")
    result = [_evaluation_with_items(c, is_pg, r) for r in c.fetchall()]
    conn.close()
    return {"evaluations": result}


@router.get("/api/admin/violations/overview")
async def admin_violations_overview(_admin: Dict[str, object] = Depends(require_permission("teams"))):
    """أحدث المخالفات عبر كل الفرق — لمتابعة الإدارة."""
    conn, is_pg = get_db()
    c = conn.cursor()
    c.execute(
        """SELECT vr.id, vr.member_sap_id, u.name, t.name, ec.title, vr.occurrence_no,
                  vr.consequence_text, vr.points_deducted, vr.period_label, vr.note, vr.created_at
           FROM violation_records vr
           LEFT JOIN eval_criteria ec ON ec.id = vr.criteria_id
           LEFT JOIN users u ON u.sap_id = vr.member_sap_id
           LEFT JOIN teams t ON t.id = vr.team_id
           ORDER BY vr.created_at DESC, vr.id DESC LIMIT 100"""
    )
    rows = c.fetchall()
    conn.close()
    return {"violations": [
        {"id": r[0], "member_sap_id": r[1], "member_name": r[2] or r[1], "team_name": r[3] or "",
         "title": r[4] or "", "occurrence_no": r[5], "consequence": r[6] or "",
         "points_deducted": r[7] or 0, "period_label": r[8] or "", "note": r[9] or "",
         "created_at": str(r[10])}
        for r in rows
    ]}
