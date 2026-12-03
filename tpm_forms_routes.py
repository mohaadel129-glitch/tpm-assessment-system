# -*- coding: utf-8 -*-
"""نماذج إتقان التشغيلية: OPL / كايزن / لماذا-لماذا / اعرف لماذا / تاجات / ماكينات.
مبنية على تطبيق الديسكتوب الخاص بالمستخدم (OKKWD.py) وقوالب الطباعة Drafts.xlsx."""
import json
from typing import Dict, Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile

from shared import cairo_now, decode_token, get_current_admin, get_current_user, get_db


async def get_current_any(authorization: Optional[str] = Header(None)) -> Dict[str, object]:
    """أي جلسة صالحة: فرد أو أدمن."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="يلزم تسجيل الدخول أولاً.")
    payload = decode_token(authorization.split(" ", 1)[1])
    if payload.get("type") not in ("user", "admin", "super_admin"):
        raise HTTPException(status_code=401, detail="جلسة غير صالحة.")
    return payload


def _is_admin(user: Dict) -> bool:
    return user.get("type") in ("admin", "super_admin")

router = APIRouter()



# ------------------------------------------------------------------ صلاحية فتح الصفحات لأشخاص محددين
def get_page_access(conn) -> Dict[str, list]:
    """{مفتاح_الصفحة: [sap..]}: لو القائمة غير فاضية، الصفحة تظهر لهؤلاء وللأدمن المركزي فقط."""
    try:
        c = conn.cursor()
        c.execute("SELECT value FROM site_settings WHERE key = 'page_access'")
        r = c.fetchone()
        if r and r[0]:
            d = json.loads(r[0])
            if isinstance(d, dict):
                return {k: [str(x) for x in v] for k, v in d.items() if isinstance(v, list) and v}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    return {}


def page_ok(conn, user: Dict, key: str) -> bool:
    if _is_super(user):
        return True
    lst = get_page_access(conn).get(key)
    return (not lst) or user.get("sap_id", "") in lst


def get_page_edit(conn) -> Dict[str, list]:
    """{مفتاح_الصفحة: [sap..]}: لو القائمة غير فاضية، التعديل/الإضافة للمذكورين وللأدمن المركزي فقط، والباقي قراءة فقط."""
    try:
        c = conn.cursor()
        c.execute("SELECT value FROM site_settings WHERE key = 'page_edit'")
        r = c.fetchone()
        if r and r[0]:
            d = json.loads(r[0])
            if isinstance(d, dict):
                return {k: [str(x) for x in v] for k, v in d.items() if isinstance(v, list) and v}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    return {}


def edit_ok(conn, user: Dict, key: str) -> bool:
    if _is_super(user):
        return True
    lst = get_page_edit(conn).get(key)
    return (not lst) or user.get("sap_id", "") in lst


def require_edit(conn, user: Dict, key: str):
    if not edit_ok(conn, user, key):
        raise HTTPException(status_code=403, detail="هذه الصفحة للقراءة فقط لحسابك.")


def require_page(conn, user: Dict, key: str):
    if not page_ok(conn, user, key):
        raise HTTPException(status_code=403, detail="هذه الصفحة غير متاحة لحسابك.")


# ------------------------------------------------------------------ المعتمدون
APPROVER_KINDS = ["opl", "kaizen", "why_why", "know_why", "pdca", "tags"]
KAIZEN_EFFECTS = ["P", "Q", "C", "D", "S", "M"]


def get_proxy(conn) -> list:
    """مَن يحق لهم تسجيل نماذج إتقان نيابةً عن غيرهم (يحدّدهم الأدمن)."""
    try:
        c = conn.cursor()
        c.execute("SELECT value FROM site_settings WHERE key = 'tpm_proxy'")
        r = c.fetchone()
        v = json.loads(r[0]) if r and r[0] else []
        return [str(x) for x in v] if isinstance(v, list) else []
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return []


def can_proxy(conn, user: Dict) -> bool:
    return user.get("type") == "super_admin" or user.get("sap_id", "") in get_proxy(conn)


def _account_name(conn, is_pg, sap: str) -> str:
    c = conn.cursor()
    ph = _ph(is_pg)
    for tb in ("users", "admins"):
        try:
            c.execute(f"SELECT name FROM {tb} WHERE sap_id = {ph}", (sap,))
            r = c.fetchone()
            if r and r[0]:
                return r[0]
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    return ""


def get_approvers(conn) -> Dict[str, list]:
    """إعداد المعتمدين: {opl: [sap..], kaizen: [...], 'kaizen:D': [...], ...} (من site_settings)."""
    try:
        c = conn.cursor()
        c.execute("SELECT value FROM site_settings WHERE key = 'tpm_approvers'")
        r = c.fetchone()
        if r and r[0]:
            d = json.loads(r[0])
            if isinstance(d, dict):
                return {k: [str(x) for x in v] for k, v in d.items() if isinstance(v, list)}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    return {}


def _is_super(user: Dict) -> bool:
    return user.get("type") == "super_admin" or "full_access" in (user.get("permissions") or [])


def approvers_for(cfg: Dict[str, list], kind: str, item: Optional[Dict] = None) -> list:
    """قائمة المعتمدين المحددين لهذا السجل (فاضية = غير مقيّد، أي أدمن يعتمد)."""
    out = list(cfg.get(kind, []))
    if kind == "kaizen" and item:
        for e in (item.get("extra") or {}).get("effects") or []:
            out += cfg.get("kaizen:" + e, [])
    return list(dict.fromkeys(out))


def kind_has_approver(cfg: Dict[str, list], kind: str, sap: str) -> bool:
    if sap in cfg.get(kind, []):
        return True
    return kind == "kaizen" and any(sap in cfg.get("kaizen:" + e, []) for e in KAIZEN_EFFECTS)


def can_review(conn, user: Dict, kind: str, item: Dict) -> bool:
    if _is_super(user):
        return True
    cfg = get_approvers(conn)
    assigned = approvers_for(cfg, kind, item)
    sap = user.get("sap_id", "")
    if assigned:
        return sap in assigned
    # لا يوجد معتمد محدد لهذا النوع: أي حساب إدارة (السلوك السابق)
    return _is_admin(user)


def _logo_state():
    try:
        from tpm_forms_extra import logo_state
        st = logo_state()
        return {"1": st.get("print_logo_1", ""), "2": st.get("print_logo_2", "")}
    except Exception:
        return {"1": "", "2": ""}


@router.get("/api/tpm-forms/site-branding")
def site_branding():
    """اسم المنصة والمصنع لرؤوس النماذج المطبوعة (عام، بلا بيانات حساسة)."""
    try:
        import site_config
        vals = site_config.get_all()
    except Exception:
        vals = {}
    return {
        "platform": vals.get("platform_name", "إتقان"),
        "suffix": vals.get("platform_suffix", "TPM Hub"),
        "factory": vals.get("factory_name", ""),
        "company": vals.get("company_name", ""),
        "logos": _logo_state(),
    }

FACTORIES = ["فوم 1", "فوم 2", "التحضير"]
FACTORY_MACHINES = {
    "فوم 1": [f"ماكينة {i}" for i in range(1, 9)],
    "فوم 2": [f"ماكينة {i}" for i in range(1, 10)],
    "التحضير": ["ماكينة تحضير 1", "ماكينة تحضير 2"],
}
TEAMS = ["الصيانة الذاتية", "الصيانة المخططة", "التدريب والتعليم", "التحسين المستمر", "السلامة والصحة المهنية"]
TAG_TYPES = ["إنتاج", "صيانة", "5S", "سلامة وصحة مهنية"]
SHIFTS = ["شبلانجة", "كفر شكر", "طوخ"]
OPL_CLASSES = ["تحسين", "معرفة", "مشكلة"]
KAIZEN_STATUSES = ["منفذ", "تحت الدراسة", "مرفوض", "قيد التنفيذ"]
REPORT_TYPES = ["يومي", "أسبوعي", "شهري", "ربع سنوي", "نصف سنوي", "سنوي"]
PHENOMENA = ["العيوب الطفيفة", "مصادر التلوث", "مصادر تالف الجودة", "الأماكن الغير آمنة",
             "الأماكن صعب الوصول إليها", "العناصر الغير ضرورية", "عدم تحقق الشروط الأساسية"]
LOSS_GROUPS = {
    "فاقد يعوق كفاءة المعدة": ["توقف المعدة", "انخفاض سرعة المعدة"],
    "فاقد يعوق كفاءة البشر": ["وقت انتظار العامل", "أخطاء تشغيل"],
    "فاقد يعوق استخدام موارد الإنتاج": ["هدر المواد", "استهلاك زائد"],
    "فاقد يعوق زمن تحميل المعدات": ["تأخير التحميل", "إعداد غير فعال"],
}
LOSS_ORDER = ["إعداد غير فعال", "تأخير التحميل", "استهلاك زائد", "هدر المواد",
              "أخطاء تشغيل", "وقت انتظار العامل", "انخفاض سرعة المعدة", "توقف المعدة"]
DELAY_REASONS = ["انتظار قطع غيار", "انتظار التصنيع الخارجي", "انتظار الفنيين", "قيد التنفيذ", "جاهزة للاستخدام"]

KINDS = {
    "opl": "opl",
    "kaizen": "kaizen",
    "why_why": "why_why",
    "know_why": "know_why",
    "pdca": "pdca",
    "tags": "tags",
}
PREFIX = {"opl": "OPL", "kaizen": "KZ", "why_why": "WW", "know_why": "KW", "pdca": "PD", "tags": "TG"}


def _ph(is_pg: bool) -> str:
    return "%s" if is_pg else "?"


def _ensure_kind(kind: str) -> str:
    if kind not in KINDS:
        raise HTTPException(status_code=404, detail="نوع النموذج غير معروف.")
    return KINDS[kind]


def _seed_machines(conn, is_pg: bool) -> None:
    """تعبئة الماكينات القياسية أول مرة (حسب تطبيق المستخدم)."""
    c = conn.cursor()
    ph = _ph(is_pg)
    c.execute("SELECT COUNT(*) FROM machines")
    if (c.fetchone()[0] or 0) > 0:
        return
    for factory, names in FACTORY_MACHINES.items():
        for i, name in enumerate(names, 1):
            code = f"{factory}-{i}"
            c.execute(
                f"INSERT INTO machines (code, name, area, status) VALUES ({ph}, {ph}, {ph}, 'running')",
                (code, name, factory),
            )
    conn.commit()


def _next_model_no(conn, is_pg: bool, kind: str) -> str:
    c = conn.cursor()
    c.execute(f"SELECT COUNT(*) FROM {kind}")
    n = (c.fetchone()[0] or 0) + 1
    return f"{PREFIX[kind]}-{n:04d}"


def _row_to_dict(c, row) -> Dict:
    cols = [d[0] for d in c.description]
    d = dict(zip(cols, row))
    for k in ("created_at", "reviewed_at", "closed_at"):
        if d.get(k) is not None:
            d[k] = str(d[k])
    try:
        d["extra"] = json.loads(d.get("extra_json") or "{}")
    except Exception:
        d["extra"] = {}
    d.pop("extra_json", None)
    return d


@router.get("/api/tpm-forms/meta")
def tpm_meta(user: Dict = Depends(get_current_any)):
    conn, is_pg = get_db()
    try:
        _seed_machines(conn, is_pg)
        c = conn.cursor()
        c.execute("SELECT id, code, name, area, status FROM machines ORDER BY area, name")
        machines = [
            {"id": r[0], "code": r[1], "name": r[2], "area": r[3], "status": r[4]}
            for r in c.fetchall()
        ]
        # أسماء المستخدمين للإكمال التلقائي (المعلم/الطالب/القائم بالإعداد)
        c.execute("SELECT sap_id, name, department, role FROM users ORDER BY name")
        people = [
            {"sap_id": r[0], "name": r[1], "department": r[2], "role": r[3]}
            for r in c.fetchall()
        ]
        _cp = can_proxy(conn, user)
        from tpm_lists import get_lists, machines_by_factory, machine_active
        L = get_lists(conn)
        fm = machines_by_factory(conn, L)
        c.execute("SELECT id, extra_json FROM machines")
        _inactive = {r[0] for r in c.fetchall() if not machine_active(r[1])}
        machines = [m for m in machines if m["id"] not in _inactive]
    finally:
        conn.close()
    return {
        "factories": L["factories"],
        "factory_machines": fm,
        "teams": L["teams"],
        "tag_types": L["tag_types"],
        "shifts": L["shifts"],
        "opl_classes": L["opl_classes"],
        "kaizen_statuses": L["kaizen_statuses"],
        "report_types": L["report_types"],
        "delay_reasons": L["delay_reasons"],
        "phenomena": L["phenomena"],
        "loss_groups": L["loss_groups"],
        "archived": L["archived"],
        "can_proxy": _cp,
        "machines": machines,
        "people": people,
    }


def insert_record(conn, is_pg, tbl, title, data, sap, status=None, closed=False):
    """يُدخل سجلًا واحدًا (يستخدمه الحفظ العادي واستيراد الإكسل) ويرجع رقم النموذج."""
    ph = _ph(is_pg)
    model_no = _next_model_no(conn, is_pg, tbl)
    data["model_no"] = model_no
    extra = json.dumps(data, ensure_ascii=False)
    c = conn.cursor()

    if tbl == "opl":
        c.execute(
            f"""INSERT INTO opl (title, body, category, machine_id, status, created_by, extra_json)
                VALUES ({ph},{ph},{ph},{ph},'pending_review',{ph},{ph})""",
            (title, data.get("body", ""), data.get("category", ""),
             data.get("machine_id") or None, sap, extra),
        )
    elif tbl == "kaizen":
        c.execute(
            f"""INSERT INTO kaizen (title, before_text, after_text, benefit, machine_id, status, created_by, extra_json)
                VALUES ({ph},{ph},{ph},{ph},{ph},'pending_review',{ph},{ph})""",
            (title, data.get("before_text", ""), data.get("after_text", ""),
             data.get("benefit", ""), data.get("machine_id") or None, sap, extra),
        )
    elif tbl == "why_why":
        whys = (data.get("whys") or [""] * 5)[:5] + [""] * 5
        c.execute(
            f"""INSERT INTO why_why (title, why1, why2, why3, why4, why5, root_cause, countermeasure, machine_id, status, created_by, extra_json)
                VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},'pending_review',{ph},{ph})""",
            (title, whys[0], whys[1], whys[2], whys[3], whys[4],
             data.get("root_cause", ""), data.get("countermeasure", ""),
             data.get("machine_id") or None, sap, extra),
        )
    elif tbl == "know_why":
        c.execute(
            f"""INSERT INTO know_why (title, purpose, consequence, how_to, frequency, machine_id, status, created_by, extra_json)
                VALUES ({ph},{ph},{ph},{ph},{ph},{ph},'pending_review',{ph},{ph})""",
            (title, data.get("purpose", ""), data.get("consequence", ""),
             data.get("how_to", ""), data.get("frequency", ""),
             data.get("machine_id") or None, sap, extra),
        )
    elif tbl == "pdca":
        c.execute(
            f"""INSERT INTO pdca (title, goal, plan_text, do_text, check_text, act_text, machine_id, status, created_by, extra_json)
                VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},'pending_review',{ph},{ph})""",
            (title, data.get("goal", ""), data.get("plan_text", ""), data.get("do_text", ""),
             data.get("check_text", ""), data.get("act_text", ""),
             data.get("machine_id") or None, sap, extra),
        )
    elif tbl == "tags":
        c.execute(
            f"""INSERT INTO tags (tag_no, title, description, tag_type, location, machine_id, status, created_by, extra_json)
                VALUES ({ph},{ph},{ph},{ph},{ph},{ph},'open',{ph},{ph})""",
            (model_no, title, data.get("description", ""), data.get("tag_type", ""),
             data.get("location", ""), data.get("machine_id") or None, sap, extra),
        )
    if tbl == "tags" and data.get("machine_id"):
        # تسجيل تاج على ماكينة = الماكينة «متوقفة» (حتى لو كانت في الصيانة) لحد ما حد يعدّلها لشغالة
        try:
            mid = int(data.get("machine_id"))
            c.execute(f"SELECT status FROM machines WHERE id = {ph}", (mid,))
            r = c.fetchone()
            if r and r[0] != "stopped":
                c.execute(f"UPDATE machines SET status = 'stopped' WHERE id = {ph}", (mid,))
                c.execute(
                    f"""INSERT INTO machine_status_log (machine_id, old_status, new_status, note, changed_by, changed_at)
                        VALUES ({ph},{ph},'stopped',{ph},{ph},{ph})""",
                    (mid, r[0], f"توقفت تلقائيًا بسبب تسجيل تاج رقم {model_no}", sap, cairo_now()),
                )
        except (TypeError, ValueError):
            pass
    if status or closed:
        c.execute(f"SELECT id FROM {tbl} ORDER BY id DESC LIMIT 1")
        new_id = c.fetchone()[0]
        if status:
            c.execute(f"UPDATE {tbl} SET status = {ph} WHERE id = {ph}", (status, new_id))
        if closed and tbl == "tags":
            c.execute(f"UPDATE tags SET closed_at = {ph} WHERE id = {ph}", (cairo_now(), new_id))
    return model_no


@router.post("/api/tpm-forms/{kind}")
async def create_form(
    kind: str,
    title: str = Form(""),
    payload: str = Form("{}"),
    image1: Optional[UploadFile] = File(None),
    image2: Optional[UploadFile] = File(None),
    user: Dict = Depends(get_current_any),
):
    tbl = _ensure_kind(kind)
    _g, _ = get_db()
    try:
        require_page(_g, user, "tpm_" + tbl)
        require_edit(_g, user, "tpm_" + tbl)
    finally:
        _g.close()
    try:
        data = json.loads(payload or "{}")
    except Exception:
        raise HTTPException(status_code=400, detail="بيانات غير صالحة.")
    title = (title or data.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="اكتب عنوان النموذج.")

    # رفع الصور (OPL / كايزن) إلى Cloudinary
    urls = []
    for f in (image1, image2):
        if f is None:
            continue
        content = await f.read()
        if not content:
            continue
        if len(content) > 8 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="حجم الصورة أكبر من 8 ميجا.")
        try:
            import cloudinary.uploader
            res = cloudinary.uploader.upload(
                content, folder=f"tpm_forms/{tbl}", resource_type="image"
            )
            urls.append({"url": res.get("secure_url"), "public_id": res.get("public_id")})
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"فشل رفع الصورة: {e}")
    if urls:
        data["images"] = urls

    conn, is_pg = get_db()
    ph = _ph(is_pg)
    try:
        _seed_machines(conn, is_pg)
        # القائم بالإعداد / صاحب الفكرة = صاحب الحساب المسجَّل دخوله دائمًا
        owner_sap = user.get("sap_id", "")
        behalf = str(data.pop("on_behalf_of", "") or "").strip()
        data.pop("recorded_by", None)
        data.pop("recorded_by_sap", None)
        if behalf and behalf != owner_sap:
            if not can_proxy(conn, user):
                raise HTTPException(status_code=403, detail="غير مسموح لك بالتسجيل نيابةً عن غيرك.")
            tname = _account_name(conn, is_pg, behalf)
            if not tname:
                raise HTTPException(status_code=400, detail="الشخص المختار غير موجود.")
            data["recorded_by"] = _account_name(conn, is_pg, owner_sap) or owner_sap
            data["recorded_by_sap"] = owner_sap
            owner_sap = behalf
        me_name = _account_name(conn, is_pg, owner_sap)
        if me_name:
            if tbl == "kaizen":
                data["owner"] = me_name
            else:
                data["issuer"] = me_name
            data["prepared_by_sap"] = owner_sap
        insert_record(conn, is_pg, tbl, title, data, owner_sap)
        conn.commit()
        c = conn.cursor()
        c.execute(f"SELECT * FROM {tbl} ORDER BY id DESC LIMIT 1")
        row = c.fetchone()
        out = _row_to_dict(c, row)
    finally:
        conn.close()
    return {"status": "success", "item": out}


@router.get("/api/tpm-forms/{kind}")
def list_forms(
    kind: str,
    status: str = "",
    user: Dict = Depends(get_current_any),
):
    tbl = _ensure_kind(kind)
    conn, is_pg = get_db()
    ph = _ph(is_pg)
    try:
        require_page(conn, user, "tpm_" + tbl)
        c = conn.cursor()
        is_admin = _is_admin(user) or kind_has_approver(get_approvers(conn), kind, user.get("sap_id", ""))
        where, params = [], []
        if not is_admin:
            where.append(f"created_by = {ph}")
            params.append(user.get("sap_id", ""))
        if status:
            where.append(f"status = {ph}")
            params.append(status)
        sql = f"SELECT * FROM {tbl}"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT 300"
        c.execute(sql, params)
        rows = [_row_to_dict(c, r) for r in c.fetchall()]
    finally:
        conn.close()
    return {"items": rows}


@router.get("/api/tpm-forms/{kind}/{item_id}")
def get_form(kind: str, item_id: int, user: Dict = Depends(get_current_any)):
    tbl = _ensure_kind(kind)
    conn, is_pg = get_db()
    ph = _ph(is_pg)
    try:
        c = conn.cursor()
        c.execute(f"SELECT * FROM {tbl} WHERE id = {ph}", (item_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="النموذج غير موجود.")
        require_page(conn, user, "tpm_" + tbl)
        item = _row_to_dict(c, row)
        if (not _is_admin(user) and item.get("created_by") != user.get("sap_id")
                and not kind_has_approver(get_approvers(conn), kind, user.get("sap_id", ""))):
            raise HTTPException(status_code=403, detail="غير مسموح.")
        item["can_review"] = bool(item.get("status") == "pending_review" and can_review(conn, user, kind, item))
        item["reviewed_by_name"] = _account_name(conn, is_pg, item.get("reviewed_by") or "") if item.get("reviewed_by") else ""
        item["created_by_name"] = _account_name(conn, is_pg, item.get("created_by") or "")
        item["approvers"] = [
            {"sap_id": s, "name": _account_name(conn, is_pg, s)} for s in approvers_for(get_approvers(conn), kind, item)
        ]
    finally:
        conn.close()
    return {"item": item}


@router.post("/api/tpm-forms/{kind}/{item_id}/review")
def review_form(
    kind: str,
    item_id: int,
    action: str = Form(...),
    note: str = Form(""),
    kaizen_status: str = Form(""),
    admin: Dict = Depends(get_current_any),
):
    tbl = _ensure_kind(kind)
    if action not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="إجراء غير معروف.")
    new_status = "approved" if action == "approve" else "rejected"
    conn, is_pg = get_db()
    ph = _ph(is_pg)
    try:
        c = conn.cursor()
        c.execute(f"SELECT * FROM {tbl} WHERE id = {ph}", (item_id,))
        _row = c.fetchone()
        if not _row:
            raise HTTPException(status_code=404, detail="النموذج غير موجود.")
        _item = _row_to_dict(c, _row)
        if not can_review(conn, admin, tbl, _item):
            raise HTTPException(status_code=403, detail="الاعتماد لهذا النوع مخصص لمعتمدين محددين.")
        extra_update = ""
        params: list = [new_status, note.strip(), admin.get("sap_id", ""), cairo_now()]
        ks = kaizen_status.strip()
        if tbl == "kaizen" and ks:
            from tpm_lists import get_lists
            if ks not in get_lists(conn)["kaizen_statuses"]:
                raise HTTPException(status_code=400, detail="حالة الكايزن غير معروفة.")
            try:
                extra = json.loads(_item.get("extra_json") or "{}")
            except Exception:
                extra = {}
            extra["kaizen_status"] = ks
            extra_update = f", extra_json = {ph}"
            params.append(json.dumps(extra, ensure_ascii=False))
        params.append(item_id)
        c.execute(
            f"""UPDATE {tbl} SET status = {ph}, review_note = {ph},
                  reviewed_by = {ph}, reviewed_at = {ph}{extra_update} WHERE id = {ph}""",
            tuple(params),
        )
        conn.commit()
        # إشعار لصاحب النموذج بالقبول/الرفض (لا يؤثر فشله على الاعتماد)
        try:
            owner = _item.get("created_by") or ""
            if owner and owner != admin.get("sap_id", ""):
                from shared import create_notification
                label = {"opl": "OPL", "kaizen": "اقتراح كايزن", "why_why": "Why-Why",
                         "know_why": "Know-Why", "pdca": "PDCA", "tags": "تاج"}.get(tbl, "نموذج")
                ttl = _item.get("title") or ""
                if new_status == "approved":
                    n_title = f"✅ تم قبول {label}"
                    n_body = f"«{ttl}» اتقبل واتعتمد."
                else:
                    n_title = f"❌ تم رفض {label}"
                    n_body = f"«{ttl}» اترفض." + (f" السبب: {note.strip()}" if note.strip() else "")
                create_notification(c, is_pg, owner, n_title, n_body, "tpm-forms", f"review:{tbl}:{item_id}:{new_status}")
                conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        conn.close()
    return {"status": "success", "new_status": new_status}


@router.post("/api/tpm-forms/tags/{item_id}/close")
def close_tag(item_id: int, note: str = Form(""), user: Dict = Depends(get_current_any)):
    conn, is_pg = get_db()
    ph = _ph(is_pg)
    try:
        c = conn.cursor()
        c.execute("SELECT created_by FROM tags WHERE id = " + ph, (item_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="التاج غير موجود.")
        if not _is_admin(user) and row[0] != user.get("sap_id"):
            raise HTTPException(status_code=403, detail="غير مسموح.")
        c.execute(
            f"UPDATE tags SET status = 'closed', closed_at = {ph} WHERE id = {ph}",
            (cairo_now(), item_id),
        )
        conn.commit()
    finally:
        conn.close()
    return {"status": "success"}


@router.post("/api/tpm-machines/{machine_id}/status")
def set_machine_status(
    machine_id: int,
    new_status: str = Form(...),
    note: str = Form(""),
    user: Dict = Depends(get_current_any),
):
    conn, is_pg = get_db()
    ph = _ph(is_pg)
    try:
        require_page(conn, user, "tpm_machines")
        c = conn.cursor()
        c.execute("SELECT status FROM machines WHERE id = " + ph, (machine_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="الماكينة غير موجودة.")
        old = row[0]
        c.execute(
            f"UPDATE machines SET status = {ph} WHERE id = {ph}",
            (new_status, machine_id),
        )
        c.execute(
            f"""INSERT INTO machine_status_log (machine_id, old_status, new_status, note, changed_by, changed_at)
                VALUES ({ph},{ph},{ph},{ph},{ph},{ph})""",
            (machine_id, old, new_status, note.strip(), user.get("sap_id", ""), cairo_now()),
        )
        conn.commit()
    finally:
        conn.close()
    return {"status": "success"}


@router.post("/api/tpm-machines/{machine_id}/parts")
def add_machine_part(
    machine_id: int,
    name: str = Form(...),
    code: str = Form(""),
    notes: str = Form(""),
    admin: Dict = Depends(get_current_admin),
):
    conn, is_pg = get_db()
    ph = _ph(is_pg)
    try:
        c = conn.cursor()
        c.execute(
            f"INSERT INTO machine_parts (machine_id, code, name, notes) VALUES ({ph},{ph},{ph},{ph})",
            (machine_id, code.strip(), name.strip(), notes.strip()),
        )
        conn.commit()
    finally:
        conn.close()
    return {"status": "success"}


@router.get("/api/tpm-machines/{machine_id}/parts")
def list_machine_parts(machine_id: int, user: Dict = Depends(get_current_any)):
    conn, is_pg = get_db()
    ph = _ph(is_pg)
    try:
        c = conn.cursor()
        c.execute(
            f"SELECT id, code, name, notes FROM machine_parts WHERE machine_id = {ph} ORDER BY id",
            (machine_id,),
        )
        parts = [{"id": r[0], "code": r[1], "name": r[2], "notes": r[3]} for r in c.fetchall()]
    finally:
        conn.close()
    return {"parts": parts}
