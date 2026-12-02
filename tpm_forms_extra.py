# -*- coding: utf-8 -*-
"""ملحقات نماذج إتقان: الأهداف الشهرية، تقارير التاجات والماكينات، قوالب الإكسل واستيراد البيانات السابقة، لوجو الطباعة.
يُسجَّل هذا الراوتر قبل راوتر النماذج الأساسي حتى لا تتعارض المسارات الثابتة مع {kind}/{id}."""
import io
import json
import re
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response

from shared import cairo_now, get_current_admin, get_current_super_admin, get_db
from tpm_forms_routes import (
    OPL_CLASSES, TAG_TYPES, SHIFTS, DELAY_REASONS, FACTORIES,
    _ensure_kind, _ph, _row_to_dict, _seed_machines, get_current_any, insert_record,
)

router = APIRouter()

# المسموح لهم بتسجيل تقرير متابعة الماكينات (الأدمن المركزي يحددهم؛ فاضية = الأدمن بس)
MF_RECORDERS_KEY = "mf_recorders"

def _mf_recorders(conn, is_pg) -> list:
    p = "%s" if is_pg else "?"
    try:
        c = conn.cursor()
        c.execute(f"SELECT value FROM site_settings WHERE key = {p}", (MF_RECORDERS_KEY,))
        row = c.fetchone()
        if row and row[0]:
            v = json.loads(row[0])
            if isinstance(v, list):
                return [str(x) for x in v]
    except Exception:
        pass
    return []

def _mf_can_record(recorders: list, user: Dict) -> bool:
    if user.get("type") in ("admin", "super_admin") or "full_access" in (user.get("permissions") or []):
        return True
    return bool(recorders) and str(user.get("sap_id", "")) in recorders

KIND_AR = {
    "opl": "OPL", "kaizen": "كايزن", "why_why": "لماذا-لماذا",
    "know_why": "اعرف لماذا", "tags": "التاجات",
}
TARGET_KINDS = ["opl", "kaizen", "kaizen_ok", "why_why", "know_why", "tags"]
TARGET_DEFAULTS = {"opl": 2, "kaizen": 1, "kaizen_ok": 1, "why_why": 1, "know_why": 2, "tags": 0}
TARGET_LABELS = {
    "opl": "OPL (كمعلم)",
    "kaizen": "اقتراحات كايزن المقدَّمة (مقبولة أو مرفوضة)",
    "kaizen_ok": "اقتراحات كايزن المقبولة",
    "why_why": "لماذا-لماذا (القائم بالإعداد)",
    "know_why": "اعرف لماذا (كمعلم)",
    "tags": "التاجات (فاتح التاج)",
}


# ------------------------------------------------------------------ أدوات
def _split_names(v) -> List[str]:
    if not v:
        return []
    if isinstance(v, list):
        out: List[str] = []
        for x in v:
            out += _split_names(x)
        return out
    parts = re.split(r"[،,;\n/]+", str(v))
    return [p.strip() for p in parts if p and p.strip()]


def _credited_names(kind: str, ex: Dict, creator: str = "") -> List[str]:
    """الأسماء التي يُحسب لها الإنجاز في هذا السجل (مرة واحدة لكل اسم).
    OPL / اعرف لماذا: كل معلم مذكور. كايزن: صاحب الفكرة فقط (أعضاء الفريق لا يُحسب لهم).
    لماذا-لماذا: القائم بالإعداد (= صاحب الحساب). التاج: فاتح التاج (صاحب الحساب) فقط، لا يوجد معلم للتاج."""
    names: List[str] = []
    if kind == "opl":
        for f in ex.get("teachers") or []:
            names += _split_names(f.get("teacher_list") or f.get("teacher"))
    elif kind == "know_why":
        for f in ex.get("lessons") or []:
            names += _split_names(f.get("from_list") or f.get("from"))
    elif kind == "kaizen":
        names += _split_names(ex.get("owner")) or ([creator] if creator else [])
    elif kind == "why_why":
        names += _split_names(ex.get("issuer")) or ([creator] if creator else [])
    elif kind == "tags":
        if ex.get("imported"):
            names += _split_names(ex.get("opened_by"))
        elif creator:
            names.append(creator)
    seen, out = set(), []
    for n in names:
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _month_of(row: Dict) -> str:
    d = str((row.get("extra") or {}).get("date") or "")[:7]
    if re.match(r"^\d{4}-\d{2}$", d):
        return d
    return str(row.get("created_at") or "")[:7]


def _get_targets(conn) -> Dict[str, int]:
    out = dict(TARGET_DEFAULTS)
    try:
        c = conn.cursor()
        c.execute("SELECT key, value FROM site_settings WHERE key LIKE 'tpm_target_%'")
        for k, v in c.fetchall():
            kk = k.replace("tpm_target_", "")
            if kk in out:
                try:
                    out[kk] = max(0, int(v))
                except Exception:
                    pass
    except Exception:
        pass
    return out


def _month_rows(conn, kind: str, month: str, include_rejected: bool = False) -> List[Dict]:
    c = conn.cursor()
    q = f"SELECT * FROM {kind}" + ("" if include_rejected else " WHERE status <> 'rejected'") + " ORDER BY id DESC LIMIT 5000"
    c.execute(q)
    rows = [_row_to_dict(c, r) for r in c.fetchall()]
    return [r for r in rows if _month_of(r) == month]


def _name_map(conn) -> Dict[str, str]:
    out: Dict[str, str] = {}
    c = conn.cursor()
    for tb in ("users", "admins"):
        try:
            c.execute(f"SELECT sap_id, name FROM {tb}")
            for s, n in c.fetchall():
                out.setdefault(s, n or "")
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    return out


def _month_counts(conn, month: str) -> Dict[str, Dict[str, int]]:
    """{اسم: {نوع_الهدف: عدد}} لشهر معيّن حسب قواعد الاحتساب."""
    names = _name_map(conn)
    counts: Dict[str, Dict[str, int]] = {}

    def bump(n, k):
        counts.setdefault(n, {}).setdefault(k, 0)
        counts[n][k] += 1

    for kind in ("opl", "know_why", "why_why"):
        for r in _month_rows(conn, kind, month):
            for n in _credited_names(kind, r.get("extra") or {}, "" if (r.get("extra") or {}).get("imported") else names.get(r.get("created_by"), "")):
                bump(n, kind)
    for r in _month_rows(conn, "kaizen", month, include_rejected=True):
        for n in _credited_names("kaizen", r.get("extra") or {}, "" if (r.get("extra") or {}).get("imported") else names.get(r.get("created_by"), "")):
            bump(n, "kaizen")
            if r.get("status") == "approved":
                bump(n, "kaizen_ok")
    for r in _month_rows(conn, "tags", month, include_rejected=True):
        for n in _credited_names("tags", r.get("extra") or {}, "" if (r.get("extra") or {}).get("imported") else names.get(r.get("created_by"), "")):
            bump(n, "tags")
    return counts


def _valid_month(m: str) -> str:
    if m and re.match(r"^\d{4}-\d{2}$", m):
        return m
    return cairo_now().strftime("%Y-%m")


def _my_name(conn, is_pg, sap: str) -> str:
    c = conn.cursor()
    c.execute(f"SELECT name FROM users WHERE sap_id = {_ph(is_pg)}", (sap,))
    r = c.fetchone()
    return (r[0] if r else "") or ""


# ------------------------------------------------------------------ الأهداف
@router.get("/api/tpm-forms/targets/me")
def my_targets(month: str = "", user: Dict = Depends(get_current_any)):
    month = _valid_month(month)
    conn, is_pg = get_db()
    try:
        name = _my_name(conn, is_pg, user.get("sap_id", "")) or _name_map(conn).get(user.get("sap_id", ""), "")
        targets = _get_targets(conn)
        cn = _month_counts(conn, month).get(name, {}) if name else {}
        items = [{"kind": k, "label": TARGET_LABELS[k], "target": targets[k], "count": cn.get(k, 0)} for k in TARGET_KINDS]
    finally:
        conn.close()
    return {"month": month, "name": name, "items": items}


@router.get("/api/tpm-forms/targets/report")
def targets_report(month: str = "", admin: Dict = Depends(get_current_admin)):
    month = _valid_month(month)
    conn, is_pg = get_db()
    try:
        targets = _get_targets(conn)
        c = conn.cursor()
        c.execute("SELECT sap_id, name, department FROM users ORDER BY name")
        people = [{"sap_id": r[0], "name": r[1], "department": r[2] or ""} for r in c.fetchall()]
        counts = _month_counts(conn, month)
        rows = []
        for p in people:
            cn = counts.get(p["name"], {})
            done = {k: cn.get(k, 0) for k in TARGET_KINDS}
            met = all(done[k] >= targets[k] for k in TARGET_KINDS if targets[k] > 0)
            total_t = sum(targets[k] for k in TARGET_KINDS)
            total_d = sum(min(done[k], targets[k]) for k in TARGET_KINDS)
            rows.append({**p, "counts": done, "met": met,
                         "pct": round(100 * total_d / total_t) if total_t else 100})
    finally:
        conn.close()
    return {"month": month, "targets": targets, "labels": TARGET_LABELS, "rows": rows}


@router.get("/api/tpm-forms/targets")
def get_targets(user: Dict = Depends(get_current_any)):
    conn, _ = get_db()
    try:
        return {"targets": _get_targets(conn), "labels": TARGET_LABELS}
    finally:
        conn.close()


@router.post("/api/tpm-forms/targets")
def save_targets(
    opl: int = Form(...), kaizen: int = Form(...), why_why: int = Form(...), know_why: int = Form(...),
    kaizen_ok: Optional[int] = Form(None), tags: Optional[int] = Form(None),
    admin: Dict = Depends(get_current_super_admin),
):
    vals = {"opl": opl, "kaizen": kaizen, "why_why": why_why, "know_why": know_why}
    if kaizen_ok is not None:
        vals["kaizen_ok"] = kaizen_ok
    if tags is not None:
        vals["tags"] = tags
    conn, is_pg = get_db()
    ph = _ph(is_pg)
    try:
        c = conn.cursor()
        for k, v in vals.items():
            v = max(0, min(100, int(v)))
            c.execute(f"DELETE FROM site_settings WHERE key = {ph}", (f"tpm_target_{k}",))
            c.execute(f"INSERT INTO site_settings (key, value) VALUES ({ph},{ph})", (f"tpm_target_{k}", str(v)))
        conn.commit()
    finally:
        conn.close()
    return {"status": "success"}


# ------------------------------------------------------------------ المعتمدون
@router.get("/api/tpm-forms/approvers")
def get_approvers_cfg(admin: Dict = Depends(get_current_admin)):
    from tpm_forms_routes import get_approvers
    conn, is_pg = get_db()
    try:
        cfg = get_approvers(conn)
        names = _name_map(conn)
        c = conn.cursor()
        c.execute("SELECT sap_id, name, department FROM users ORDER BY name")
        people = [{"sap_id": r[0], "name": r[1], "department": r[2] or ""} for r in c.fetchall()]
        have = {p["sap_id"] for p in people}
        c.execute("SELECT sap_id, name FROM admins ORDER BY name")
        people += [{"sap_id": r[0], "name": r[1], "department": "إدارة"} for r in c.fetchall() if r[0] not in have]
    finally:
        conn.close()
    return {"config": cfg, "people": people, "names": names}


@router.post("/api/tpm-forms/approvers")
def save_approvers(config: str = Form("{}"), admin: Dict = Depends(get_current_super_admin)):
    import json as _json
    from tpm_forms_routes import APPROVER_KINDS, KAIZEN_EFFECTS
    try:
        raw = _json.loads(config or "{}")
    except Exception:
        raise HTTPException(status_code=400, detail="إعداد غير صالح.")
    valid = set(APPROVER_KINDS) | {"kaizen:" + e for e in KAIZEN_EFFECTS}
    clean = {}
    for k, v in (raw or {}).items():
        if k in valid and isinstance(v, list):
            clean[k] = list(dict.fromkeys(str(x).strip() for x in v if str(x).strip()))
    conn, is_pg = get_db()
    ph = _ph(is_pg)
    try:
        c = conn.cursor()
        c.execute(f"DELETE FROM site_settings WHERE key = {ph}", ("tpm_approvers",))
        c.execute(f"INSERT INTO site_settings (key, value) VALUES ({ph},{ph})", ("tpm_approvers", _json.dumps(clean, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()
    return {"status": "success", "config": clean}


@router.get("/api/tpm-forms/proxy")
def get_proxy_cfg(admin: Dict = Depends(get_current_admin)):
    from tpm_forms_routes import get_proxy
    conn, is_pg = get_db()
    try:
        lst = get_proxy(conn)
        c = conn.cursor()
        c.execute("SELECT sap_id, name, department FROM users ORDER BY name")
        people = [{"sap_id": r[0], "name": r[1], "department": r[2] or ""} for r in c.fetchall()]
        have = {p["sap_id"] for p in people}
        c.execute("SELECT sap_id, name FROM admins ORDER BY name")
        people += [{"sap_id": r[0], "name": r[1], "department": "إدارة"} for r in c.fetchall() if r[0] not in have]
    finally:
        conn.close()
    return {"list": lst, "people": people}


@router.post("/api/tpm-forms/proxy")
def save_proxy_cfg(config: str = Form("[]"), admin: Dict = Depends(get_current_super_admin)):
    import json as _json
    try:
        raw = _json.loads(config or "[]")
    except Exception:
        raise HTTPException(status_code=400, detail="إعداد غير صالح.")
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="إعداد غير صالح.")
    clean = list(dict.fromkeys(str(x).strip() for x in raw if str(x).strip()))
    conn, is_pg = get_db()
    ph = _ph(is_pg)
    try:
        c = conn.cursor()
        c.execute(f"DELETE FROM site_settings WHERE key = {ph}", ("tpm_proxy",))
        c.execute(f"INSERT INTO site_settings (key, value) VALUES ({ph},{ph})", ("tpm_proxy", _json.dumps(clean, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()
    return {"status": "success", "list": clean}


@router.get("/api/tpm-forms/tag-matrix")
def tag_matrix(
    factory: str = "", machine: str = "", year: str = "", month: str = "", tag_type: str = "",
    user: Dict = Depends(get_current_any),
):
    """ماتريكس التاجات: ملخص (مفتوح/مغلق/إجمالي لكل نوع تاج) + جدول الظاهرة × الفاقد."""
    from tpm_lists import get_lists, norm
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT * FROM tags ORDER BY id DESC LIMIT 20000")
        rows = [_row_to_dict(c, r) for r in c.fetchall()]
        L = get_lists(conn)
    finally:
        conn.close()
    sel = []
    for r in rows:
        ex = r.get("extra") or {}
        d = _item_date(r)
        if factory and norm(L, "factories", ex.get("factory")) != factory:
            continue
        if machine and norm(L, "machines", (ex.get("machine_name") or ex.get("machine"))) != machine:
            continue
        if year and d[:4] != str(year):
            continue
        if month and d[5:7] != str(month).zfill(2):
            continue
        if tag_type and norm(L, "tag_types", ex.get("tag_type")) != tag_type:
            continue
        sel.append((r, ex))
    TT = lambda ex: norm(L, "tag_types", ex.get("tag_type"))
    PH = lambda ex: norm(L, "phenomena", ex.get("phenomenon_type"))
    LS = lambda ex: norm(L, "losses", ex.get("loss"))
    # العناصر المؤرشفة/المحذوفة اللي لسه عليها سجلات قديمة تظهر بعلامة (مؤرشف) عشان العدّ يفضل صحيح
    def _with_archived(cur, getter):
        extra = []
        for r, ex in sel:
            v = getter(ex)
            if v and v not in cur and v not in extra:
                extra.append(v)
        return list(cur) + extra
    types = _with_archived(L["tag_types"], TT)
    phen = _with_archived(L["phenomena"], PH)
    losses = _with_archived(L["loss_order"], LS)
    summary = {"open": {}, "closed": {}, "total": {}}
    for t in types:
        k = t if t in L["tag_types"] else t + " (خارج القائمة)"
        summary["open"][k] = sum(1 for r, ex in sel if TT(ex) == t and r.get("status") != "closed")
        summary["closed"][k] = sum(1 for r, ex in sel if TT(ex) == t and r.get("status") == "closed")
        summary["total"][k] = sum(1 for r, ex in sel if TT(ex) == t)
    types = [t if t in L["tag_types"] else t + " (خارج القائمة)" for t in types]
    mark = lambda lst, cur: [x if x in cur else x + " (خارج القائمة)" for x in lst]
    grid = []
    for ph_ in phen:
        grid.append({"phenomenon": ph_ if ph_ in L["phenomena"] else ph_ + " (خارج القائمة)", "counts": [
            sum(1 for r, ex in sel if PH(ex) == ph_ and LS(ex) == ls) for ls in losses]})
    totals = [sum(1 for r, ex in sel if LS(ex) == ls) for ls in losses]
    return {"count": len(sel), "types": types, "summary": summary, "losses": mark(losses, L["loss_order"]), "grid": grid, "totals": totals}


@router.get("/api/tpm-forms/analytics")
def tpm_analytics(month: str = "", admin: Dict = Depends(get_current_admin)):
    """ملخص إتقان للوحة التحليلات: النماذج حسب النوع، الأهداف، التاجات، متابعة الماكينات، صاحب النموذج."""
    month = _valid_month(month)
    conn, is_pg = get_db()
    try:
        kinds = []
        recorded_for_others = 0
        for kind in ("opl", "kaizen", "why_why", "know_why", "tags"):
            rows = _month_rows(conn, kind, month, include_rejected=True)
            st = {}
            for r in rows:
                st[r.get("status") or ""] = st.get(r.get("status") or "", 0) + 1
                if (r.get("extra") or {}).get("recorded_by"):
                    recorded_for_others += 1
            kinds.append({"kind": kind, "month": len(rows), "status": st})
        counts = _month_counts(conn, month)
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM machines")
        machines_n = c.fetchone()[0]
    finally:
        conn.close()
    tr = targets_report(month, admin)
    rows = tr["rows"]
    met = sum(1 for r in rows if r["met"])
    avg = round(sum(r["pct"] for r in rows) / len(rows)) if rows else 0
    top = sorted(((n, sum(v.values())) for n, v in counts.items()), key=lambda x: -x[1])[:5]
    y, m = month.split("-")
    try:
        mf = mf_summary(y, m, "", "", "", admin)
    except Exception:
        mf = {"reports": 0, "fields": []}
    fields = mf.get("fields") or []
    done_pct = round(sum(f["done_pct"] for f in fields) / len(fields), 1) if fields else 0
    tm = tag_matrix(factory="", machine="", year=y, month=str(int(m)), tag_type="", user=admin)
    return {
        "month": month, "kinds": kinds, "recorded_for_others": recorded_for_others,
        "targets": {"members": len(rows), "met": met, "avg_pct": avg},
        "top": [{"name": n, "count": k} for n, k in top],
        "machine_follow": {"reports": mf.get("reports", 0), "done_pct": done_pct, "machines": machines_n},
        "tags": {"types": tm["types"], "summary": tm["summary"], "count": tm["count"]},
    }


# ------------------------------------------------------------------ التقارير
def _hm_minutes(a: str, b: str) -> Optional[int]:
    try:
        h1, m1 = [int(x) for x in a.split(":")[:2]]
        h2, m2 = [int(x) for x in b.split(":")[:2]]
    except Exception:
        return None
    d = (h2 * 60 + m2) - (h1 * 60 + m1)
    if d < 0:
        d += 24 * 60
    return d


def _item_date(row: Dict) -> str:
    d = str((row.get("extra") or {}).get("date") or "")[:10]
    return d if re.match(r"^\d{4}-\d{2}-\d{2}$", d) else str(row.get("created_at") or "")[:10]


def _bump(d: Dict, k, n: int = 1):
    k = k or "غير محدد"
    d[k] = d.get(k, 0) + n


@router.get("/api/tpm-forms/reports/tags")
def report_tags(
    date_from: str = "", date_to: str = "", factory: str = "",
    user: Dict = Depends(get_current_any),
):
    today = cairo_now().strftime("%Y-%m-%d")
    date_from = date_from or cairo_now().strftime("%Y-%m-01")
    date_to = date_to or today
    conn, is_pg = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT * FROM tags ORDER BY id DESC LIMIT 5000")
        rows = [_row_to_dict(c, r) for r in c.fetchall()]
    finally:
        conn.close()
    sel = []
    for r in rows:
        d = _item_date(r)
        ex = r.get("extra") or {}
        if d < date_from or d > date_to:
            continue
        if factory and ex.get("factory") != factory:
            continue
        sel.append((d, r, ex))
    by_type: Dict[str, int] = {}
    by_machine: Dict[str, int] = {}
    by_shift: Dict[str, int] = {}
    by_delay: Dict[str, int] = {}
    by_day: Dict[str, int] = {}
    by_factory: Dict[str, int] = {}
    mins = []
    items = []
    for d, r, ex in sel:
        _bump(by_type, ex.get("tag_type"))
        mname = ((ex.get("factory") or "") + " - " + (ex.get("machine_name") or ex.get("machine") or "")).strip(" -")
        _bump(by_machine, mname)
        _bump(by_shift, ex.get("shift"))
        _bump(by_factory, ex.get("factory"))
        if ex.get("delay_reason"):
            _bump(by_delay, ex.get("delay_reason"))
        _bump(by_day, d)
        m = None
        if ex.get("open_time") and ex.get("close_time"):
            m = _hm_minutes(str(ex.get("open_time")), str(ex.get("close_time")))
        if m is not None:
            mins.append(m)
        items.append({
            "no": ex.get("model_no") or r.get("tag_no"), "date": d, "type": ex.get("tag_type"),
            "factory": ex.get("factory"), "machine": ex.get("machine_name") or ex.get("machine"),
            "shift": ex.get("shift"), "problem": r.get("title"), "action": ex.get("description"),
            "status": r.get("status"), "minutes": m, "delay": ex.get("delay_reason"),
            "executor": ex.get("executor"),
        })
    total = len(sel)
    closed = sum(1 for _d, r, _e in sel if r.get("status") == "closed")
    return {
        "date_from": date_from, "date_to": date_to, "factory": factory,
        "total": total, "open": total - closed, "closed": closed,
        "close_rate": round(100 * closed / total) if total else 0,
        "avg_minutes": round(sum(mins) / len(mins)) if mins else None,
        "total_minutes": sum(mins),
        "by_type": by_type, "by_machine": dict(sorted(by_machine.items(), key=lambda x: -x[1])[:10]),
        "by_shift": by_shift, "by_delay": by_delay, "by_factory": by_factory,
        "by_day": dict(sorted(by_day.items())),
        "items": items[:400],
    }


def _parse_ts(v) -> Optional[datetime]:
    try:
        return datetime.strptime(str(v)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


@router.get("/api/tpm-forms/reports/machines")
def report_machines(date_from: str = "", date_to: str = "", user: Dict = Depends(get_current_any)):
    today = cairo_now().strftime("%Y-%m-%d")
    date_from = date_from or today
    date_to = date_to or today
    try:
        t0 = datetime.strptime(date_from, "%Y-%m-%d")
        t1 = datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)
    except Exception:
        raise HTTPException(status_code=400, detail="تاريخ غير صالح.")
    now_naive = cairo_now().replace(tzinfo=None)
    if t1 > now_naive > t0:
        t1 = now_naive
    period_min = max(1, int((t1 - t0).total_seconds() // 60))
    conn, is_pg = get_db()
    try:
        require_page(conn, user, "tpm_machines")
        _seed_machines(conn, is_pg)
        c = conn.cursor()
        c.execute("SELECT id, name, area, status FROM machines ORDER BY area, name")
        machines = [{"id": r[0], "name": r[1], "area": r[2], "status": r[3]} for r in c.fetchall()]
        c.execute("SELECT machine_id, old_status, new_status, note, changed_by, changed_at FROM machine_status_log ORDER BY machine_id, id")
        logs: Dict[int, List] = {}
        for r in c.fetchall():
            logs.setdefault(r[0], []).append(r)
        c.execute("SELECT machine_id, status FROM tags")
        tags = c.fetchall()
        c.execute("SELECT machine_id FROM opl")
        opl_m = [r[0] for r in c.fetchall()]
        c.execute("SELECT machine_id FROM kaizen")
        kz_m = [r[0] for r in c.fetchall()]
    finally:
        conn.close()
    rows = []
    for m in machines:
        mid = m["id"]
        down, changes = 0, 0
        last_note, last_by = "", ""
        cur_start, cur_state = None, None
        for (_mid, _old, new, note, by, at) in logs.get(mid, []):
            ts = _parse_ts(at)
            if ts is None:
                continue
            if t0 <= ts < t1:
                changes += 1
                last_note, last_by = note or "", by or ""
            if cur_state not in (None, "running") and cur_start is not None:
                a, b = max(cur_start, t0), min(ts, t1)
                if b > a:
                    down += int((b - a).total_seconds() // 60)
            cur_start, cur_state = ts, new
        if cur_state not in (None, "running") and cur_start is not None:
            a = max(cur_start, t0)
            if t1 > a:
                down += int((t1 - a).total_seconds() // 60)
        down = min(down, period_min)
        mt = [t for t in tags if t[0] == mid]
        rows.append({
            **m, "status_changes": changes, "downtime_min": down,
            "availability": round(100 - 100 * down / period_min, 1),
            "tags_total": len(mt), "tags_open": sum(1 for t in mt if t[1] == "open"),
            "opl": sum(1 for x in opl_m if x == mid), "kaizen": sum(1 for x in kz_m if x == mid),
            "last_note": last_note, "last_by": last_by,
        })
    cnt = {"running": 0, "maintenance": 0, "stopped": 0}
    for r in rows:
        cnt[r["status"]] = cnt.get(r["status"], 0) + 1
    avail = round(sum(r["availability"] for r in rows) / len(rows), 1) if rows else 100
    n = len(rows) or 1
    followed = sum(1 for r in rows if r["status_changes"] or r["opl"] or r["kaizen"] or r["tags_total"])
    tt = sum(r["tags_total"] for r in rows)
    to = sum(r["tags_open"] for r in rows)
    pct = {
        "running": round(100 * cnt.get("running", 0) / n, 1),
        "maintenance": round(100 * cnt.get("maintenance", 0) / n, 1),
        "stopped": round(100 * cnt.get("stopped", 0) / n, 1),
        "followup": round(100 * followed / n, 1),
        "tags_closed": round(100 * (tt - to) / tt, 1) if tt else 100,
        "downtime": round(100 - avail, 1),
    }
    by_area = {}
    for r in rows:
        by_area.setdefault(r["area"], []).append(r["availability"])
    area_avail = {k: round(sum(v) / len(v), 1) for k, v in by_area.items()}
    return {"date_from": date_from, "date_to": date_to, "period_min": period_min,
            "counts": cnt, "avg_availability": avail, "pct": pct, "area_availability": area_avail,
            "followed": followed, "rows": rows}


# ------------------------------------------------------------------ قوالب إكسل واستيراد
COLS = {
    "opl": [
        ("date", "التاريخ (YYYY-MM-DD)"), ("title", "موضوع الدرس"), ("category", "التصنيف"), ("factory", "المصنع"),
        ("machine_name", "الماكينة"), ("team", "الفريق"), ("issuer", "القائم بالإعداد"), ("body", "الشرح"),
        ("teachers", "المعلمون (افصل بينهم بفاصلة)"), ("students", "الطلاب (افصل بينهم بفاصلة)"), ("eval", "التقييم 1-4"),
    ],
    "kaizen": [
        ("date", "التاريخ (YYYY-MM-DD)"), ("title", "موضوع التحسين"), ("owner", "صاحب الفكرة"), ("department", "الإدارة"),
        ("activity", "النشاط (E&T / WP / SHE / QM / CA / PA / KK / Audit)"), ("idea", "فكرة التحسين"),
        ("before_text", "المشكلة / الوضع الحالي"), ("after_text", "الفعل التصحيحي"),
        ("cost_before", "التكلفة قبل"), ("cost_impl", "تكلفة التنفيذ"), ("cost_after", "التكلفة بعد"), ("benefit", "الفايدة"),
        ("start_date", "تاريخ البدء"), ("end_date", "تاريخ الانتهاء"), ("effects", "التأثير (حروف مثل P,Q,C)"),
        ("why1", "لماذا 1"), ("why2", "لماذا 2"), ("why3", "لماذا 3"), ("why4", "لماذا 4"), ("why5", "لماذا 5"),
        ("root_cause", "السبب الجذري"), ("team_names", "فريق العمل (افصل بفاصلة)"),
    ],
    "why_why": [
        ("date", "التاريخ (YYYY-MM-DD)"), ("title", "الظاهرة"), ("team", "فريق العمل"), ("circle", "الحلقة"),
        ("issuer", "القائم بالإصدار"), ("job_title", "الوظيفة"), ("department", "الإدارة"),
        ("why1", "لماذا 1"), ("why2", "لماذا 2"), ("why3", "لماذا 3"), ("why4", "لماذا 4"), ("why5", "لماذا 5"),
        ("countermeasure", "نقاط التحسين"),
    ],
    "know_why": [
        ("date", "التاريخ (YYYY-MM-DD)"), ("title", "ما نوع هذا العيب؟"), ("purpose", "ما الذي يحدث إذا تركته؟"),
        ("how_to", "الإجراء المتخذ لعلاجه"), ("consequence", "لماذا تحدث المشكلة؟"), ("issuer", "القائم بالإصدار"),
        ("activity_head", "رئيس النشاط"), ("teachers", "من شرح (افصل بفاصلة)"), ("students", "لمن شرح (افصل بفاصلة)"),
        ("eval", "التقييم 1-4"),
    ],
    "tags": [
        ("date", "التاريخ (YYYY-MM-DD)"), ("tag_type", "نوع التاج"), ("shift", "الوردية"), ("factory", "المصنع"),
        ("machine_name", "الماكينة"), ("part_number", "رقم الجزء"), ("part_name", "اسم الجزء"), ("location", "الموقع"),
        ("title", "المشكلة"), ("description", "الإجراء التصحيحي"), ("operator", "المشغل"), ("inspector", "المفتش"),
        ("executor", "المنفذ"), ("open_time", "وقت الفتح HH:MM"), ("close_time", "وقت الغلق HH:MM"),
        ("duration", "المدة"), ("delay_reason", "سبب التأخير"), ("status", "الحالة (مفتوح / مغلق)"),
        ("opened_by", "فاتح التاج"),
    ],
}
EXAMPLES = {
    "opl": ["2026-12-01", "ضبط حساس القص", "معرفة", "فوم 1", "ماكينة 3", "الصيانة الذاتية", "أحمد", "شرح الدرس", "أحمد، محمد", "علي، سامي", "3"],
    "kaizen": ["2026-12-01", "تقليل زمن التغيير", "أحمد", "الصيانة", "KK", "تركيب دليل ضبط سريع", "زمن التغيير 45 دقيقة", "تركيب دليل", "5000", "300", "2000", "توفير 20 دقيقة", "2026-11-20", "2026-11-28", "P,Q", "الضبط يدوي", "لا يوجد دليل", "لم يُصنع", "لم يُطلب", "لا يوجد مكان", "عدم وجود دليل", "أحمد، محمد"],
    "why_why": ["2026-12-01", "توقف الماكينة", "الصيانة الذاتية", "A", "أحمد", "فني", "الصيانة", "السبب 1", "السبب 2", "السبب 3", "السبب 4", "السبب 5", "نقطة تحسين"],
    "know_why": ["2026-12-01", "عيب في اللحام", "جودة أقل", "ضبط الحرارة", "حرارة غير مضبوطة", "أحمد", "محمد", "أحمد", "علي، سامي", "3"],
    "tags": ["2026-12-01", "صيانة", "شبلانجة", "فوم 2", "ماكينة 5", "", "", "المحرك", "صوت غير طبيعي", "تغيير رولمان", "علي", "محمد", "سامي", "08:00", "09:30", "90 دقيقة", "", "مغلق", "محمد"],
}


@router.get("/api/tpm-forms/{kind}/template.xlsx")
def kind_template(kind: str, user: Dict = Depends(get_current_any)):
    _ensure_kind(kind)
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = KIND_AR[kind]
    ws.sheet_view.rightToLeft = True
    thin = Side(style="thin", color="999999")
    for i, (_k, label) in enumerate(COLS[kind], 1):
        cell = ws.cell(row=1, column=i, value=label)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1E40AF")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
        ws.column_dimensions[get_column_letter(i)].width = 22
        ex = ws.cell(row=2, column=i, value=EXAMPLES[kind][i - 1] if i - 1 < len(EXAMPLES[kind]) else "")
        ex.font = Font(color="888888", italic=True)
        ex.alignment = Alignment(wrap_text=True, vertical="top")
    ws.row_dimensions[1].height = 42
    ws.freeze_panes = "A2"
    note = wb.create_sheet("تعليمات")
    note.sheet_view.rightToLeft = True
    from tpm_lists import get_lists as _gl
    _c, _ = get_db()
    try:
        _TL = _gl(_c)
    finally:
        _c.close()
    lines = [
        "اكتب بياناتك ابتداءً من الصف 2 (الصف 2 مثال، امسحه أو اكتب فوقه).",
        "لا تغيّر عناوين الأعمدة في الصف الأول.",
        "التاريخ بصيغة 2026-12-01.",
        "عند وجود أكثر من اسم في خانة واحدة افصل بينهم بفاصلة.",
        "ارفع الملف من نفس الصفحة بزر «رفع بيانات سابقة»، وكل صف يصبح سجلًا معتمدًا.",
        "التصنيفات المسموحة: " + "، ".join(_TL["opl_classes"]),
        "أنواع التاجات: " + "، ".join(_TL["tag_types"]),
        "الورديات: " + "، ".join(_TL["shifts"]),
        "المصانع: " + "، ".join(_TL["factories"]),
        "أسباب التأخير: " + "، ".join(_TL["delay_reasons"]),
    ]
    for i, line in enumerate(lines, 1):
        note.cell(row=i, column=1, value=line)
    note.column_dimensions["A"].width = 100
    buf = io.BytesIO()
    wb.save(buf)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=tpm_{kind}_template.xlsx"},
    )


def _cell_str(v) -> str:
    if v is None:
        return ""
    if hasattr(v, "strftime"):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


@router.post("/api/tpm-forms/{kind}/import")
async def import_kind(kind: str, file: UploadFile = File(...), admin: Dict = Depends(get_current_admin)):
    tbl = _ensure_kind(kind)
    content = await file.read()
    if not content or len(content) > 8 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="الملف فارغ أو أكبر من 8 ميجا.")
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    except Exception:
        raise HTTPException(status_code=400, detail="الملف ليس Excel (xlsx) صالحًا.")
    rows = list(wb.worksheets[0].iter_rows(values_only=True))
    if len(rows) < 2:
        raise HTTPException(status_code=400, detail="لا توجد صفوف بيانات.")
    label_to_key = {label.strip(): key for key, label in COLS[tbl]}
    colmap: Dict[int, str] = {}
    for i, h in enumerate(rows[0]):
        h = _cell_str(h)
        if h in label_to_key:
            colmap[i] = label_to_key[h]
    if not colmap:
        raise HTTPException(status_code=400, detail="عناوين الأعمدة غير مطابقة للقالب. حمّل القالب من نفس الصفحة.")
    conn, is_pg = get_db()
    imported, skipped = 0, []
    try:
        _seed_machines(conn, is_pg)
        c = conn.cursor()
        c.execute("SELECT id, name, area FROM machines")
        mlist = c.fetchall()
        sap = admin.get("sap_id", "")
        today = cairo_now().strftime("%Y-%m-%d")
        for ridx, row in enumerate(rows[1:], start=2):
            rec = {colmap[i]: _cell_str(row[i]) for i in colmap if i < len(row)}
            if not any(rec.values()):
                continue
            title = rec.pop("title", "")
            if not title:
                skipped.append(ridx)
                continue
            data = dict(rec)
            data["imported"] = True
            if not data.get("date"):
                data["date"] = today
            mn, fa = data.get("machine_name", ""), data.get("factory", "")
            for (mid, name, area) in mlist:
                if name == mn and (not fa or area == fa):
                    data["machine_id"] = mid
                    break
            is_closed = False
            if tbl == "opl":
                t, s = _split_names(data.pop("teachers", "")), _split_names(data.pop("students", ""))
                data["teachers"] = [{"date": data["date"], "teacher": "، ".join(t), "student": "، ".join(s),
                                     "teacher_list": t, "student_list": s, "eval": data.pop("eval", "")}]
            elif tbl == "know_why":
                t, s = _split_names(data.pop("teachers", "")), _split_names(data.pop("students", ""))
                data["lessons"] = [{"date": data["date"], "from": "، ".join(t), "to": "، ".join(s),
                                    "from_list": t, "to_list": s, "eval": data.pop("eval", "")}]
            elif tbl == "kaizen":
                data["whys"] = [data.pop(f"why{i}", "") for i in range(1, 6)]
                data["effects"] = [x.strip().upper() for x in re.split(r"[،,;\s]+", data.pop("effects", "")) if x.strip()]
                data["team_members"] = [{"name": n, "job": ""} for n in _split_names(data.pop("team_names", ""))]
            elif tbl == "why_why":
                data["whys"] = [data.pop(f"why{i}", "") for i in range(1, 6)]
            elif tbl == "tags":
                is_closed = data.pop("status", "") in ("مغلق", "closed")
            data["imported"] = True
            insert_record(conn, is_pg, tbl, title, data, sap,
                          status=None if tbl == "tags" else "approved",
                          closed=is_closed)
            if tbl == "tags" and is_closed:
                c.execute(f"UPDATE tags SET status = 'closed' WHERE id = (SELECT MAX(id) FROM tags)")
            imported += 1
        conn.commit()
    finally:
        conn.close()
    return {"status": "success", "imported": imported, "skipped_rows": skipped}


# ------------------------------------------------------------------ لوجو الطباعة
LOGO_SLOTS = {1: "print_logo_1", 2: "print_logo_2"}


def _ensure_assets(c, is_pg):
    blob = "BYTEA" if is_pg else "BLOB"
    c.execute(f"""CREATE TABLE IF NOT EXISTS site_assets (
        name TEXT PRIMARY KEY, url TEXT DEFAULT '', public_id TEXT DEFAULT '',
        mime TEXT DEFAULT '', data {blob}, updated_at TEXT DEFAULT ''
    )""")


def logo_state() -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        conn, _ = get_db()
        try:
            c = conn.cursor()
            c.execute("SELECT name, updated_at FROM site_assets WHERE name LIKE 'print_logo_%'")
            for n, u in c.fetchall():
                out[n] = str(u or "1")
        finally:
            conn.close()
    except Exception:
        pass
    return out


@router.get("/api/tpm-forms/print-logo/{slot}")
def get_print_logo(slot: int):
    name = LOGO_SLOTS.get(slot)
    if not name:
        raise HTTPException(status_code=404, detail="Not found")
    conn, is_pg = get_db()
    r = None
    try:
        c = conn.cursor()
        c.execute(f"SELECT mime, data FROM site_assets WHERE name = {_ph(is_pg)}", (name,))
        r = c.fetchone()
    except Exception:
        r = None
    finally:
        conn.close()
    if not r or not r[1]:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=bytes(r[1]), media_type=r[0] or "image/png",
                    headers={"Cache-Control": "public, max-age=300"})


@router.post("/api/tpm-forms/print-logo/{slot}")
async def set_print_logo(slot: int, file: UploadFile = File(...), admin: Dict = Depends(get_current_super_admin)):
    name = LOGO_SLOTS.get(slot)
    if not name:
        raise HTTPException(status_code=404, detail="خانة غير معروفة.")
    data = await file.read()
    if not data or len(data) > 2 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="الصورة فارغة أو أكبر من 2 ميجا.")
    mime = file.content_type or "image/png"
    if not mime.startswith("image/"):
        raise HTTPException(status_code=400, detail="ارفع صورة (PNG أو JPG).")
    conn, is_pg = get_db()
    ph = _ph(is_pg)
    try:
        c = conn.cursor()
        _ensure_assets(c, is_pg)
        c.execute(f"DELETE FROM site_assets WHERE name = {ph}", (name,))
        blob = data
        if is_pg:
            import psycopg2
            blob = psycopg2.Binary(data)
        c.execute(
            f"INSERT INTO site_assets (name, url, public_id, mime, data, updated_at) VALUES ({ph},'','',{ph},{ph},{ph})",
            (name, mime, blob, str(int(cairo_now().timestamp()))),
        )
        conn.commit()
    finally:
        conn.close()
    return {"status": "success"}


@router.delete("/api/tpm-forms/print-logo/{slot}")
def delete_print_logo(slot: int, admin: Dict = Depends(get_current_super_admin)):
    name = LOGO_SLOTS.get(slot)
    if not name:
        raise HTTPException(status_code=404, detail="خانة غير معروفة.")
    conn, is_pg = get_db()
    try:
        conn.cursor().execute(f"DELETE FROM site_assets WHERE name = {_ph(is_pg)}", (name,))
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()
    return {"status": "success"}


# ------------------------------------------------------------------ صلاحية الصفحات (قائمة سماح لكل صفحة)
from tpm_forms_routes import get_page_access, get_page_edit, edit_ok, require_edit, page_ok, require_page, _is_super  # noqa: E402


@router.get("/api/tpm-forms/page-access/me")
def page_access_me(user: Dict = Depends(get_current_any)):
    conn, is_pg = get_db()
    try:
        cfg = get_page_access(conn)
        sap = user.get("sap_id", "")
        sup = _is_super(user)
        ed = get_page_edit(conn)
        return {"restricted": {k: (sup or sap in v) for k, v in cfg.items()},
                "edit_restricted": {k: (sup or sap in v) for k, v in ed.items()}}
    finally:
        conn.close()


@router.get("/api/tpm-forms/page-access")
def page_access_get(admin: Dict = Depends(get_current_admin)):
    conn, is_pg = get_db()
    try:
        cfg = get_page_access(conn)
        c = conn.cursor()
        c.execute("SELECT sap_id, name FROM users")
        names = {r[0]: r[1] for r in c.fetchall()}
        ed = get_page_edit(conn)
        return {"config": {k: [{"sap_id": s, "name": names.get(s, s)} for s in v] for k, v in cfg.items()},
                "edit_config": {k: [{"sap_id": s, "name": names.get(s, s)} for s in v] for k, v in ed.items()}}
    finally:
        conn.close()


def _clean_acl(raw: str) -> Dict[str, list]:
    try:
        d = json.loads(raw)
        assert isinstance(d, dict)
    except Exception:
        raise HTTPException(status_code=400, detail="صيغة غير صالحة.")
    clean = {}
    for k, v in d.items():
        if isinstance(v, list):
            ids = [str(x.get("sap_id") if isinstance(x, dict) else x).strip() for x in v]
            ids = [i for i in dict.fromkeys(ids) if i]
            if ids:
                clean[str(k)[:60]] = ids
    return clean


@router.post("/api/tpm-forms/page-access")
def page_access_save(config: str = Form("{}"), edit_config: str = Form(""), admin: Dict = Depends(get_current_super_admin)):
    clean = _clean_acl(config)
    clean_edit = _clean_acl(edit_config) if edit_config else None
    conn, is_pg = get_db()
    try:
        p = _ph(is_pg)
        c = conn.cursor()
        sql = f"INSERT INTO site_settings (key, value) VALUES ({p}, {p}) ON CONFLICT (key) DO UPDATE SET value = {p}"
        j = json.dumps(clean, ensure_ascii=False)
        c.execute(sql, ("page_access", j, j))
        if clean_edit is not None:
            j2 = json.dumps(clean_edit, ensure_ascii=False)
            c.execute(sql, ("page_edit", j2, j2))
        conn.commit()
    finally:
        conn.close()
    return {"status": "success", "config": clean, "edit_config": clean_edit}


# ------------------------------------------------------------------ تقرير متابعة حالة الماكينات (مطابق لملف المستخدم)
MF_FACTORIES = {
    "فوم 1": [f"ماكينة {i}" for i in range(1, 9)],
    "فوم 2": [f"ماكينة {i}" for i in range(1, 10)],
    "التحضير": ["ماكينة تحضير 1", "ماكينة تحضير 2"],
}
MF_REPORT_TYPES = ["يومي", "أسبوعي", "شهري", "ربع سنوي", "نصف سنوي", "سنوي"]
MF_SHIFTS = ["شبلانجة", "كفر شكر", "طوخ"]
MF_CHECKS = ["lube_log", "clean_log", "sup_sign", "maint_sign", "clean_done", "lube_done"]
MF_CHECK_AR = {
    "lube_log": "التسجيل بتقرير الفحص والتشحيم", "clean_log": "التسجيل بتقرير التنظيف والتربيط",
    "sup_sign": "إمضاء المشرف", "maint_sign": "إمضاء متابعة الصيانة",
    "clean_done": "القيام بأعمال التنظيف والتربيط", "lube_done": "القيام بأعمال الفحص والتشحيم",
}


@router.get("/api/tpm-forms/machine-follow/recorders")
def mf_recorders_get(admin: Dict = Depends(get_current_super_admin)):
    conn, is_pg = get_db()
    try:
        rec = _mf_recorders(conn, is_pg)
        c = conn.cursor()
        c.execute("SELECT sap_id, name, role FROM users ORDER BY name")
        people = [{"sap_id": r[0], "name": r[1], "job": r[2] or ""} for r in c.fetchall()]
    finally:
        conn.close()
    return {"recorders": rec, "people": people}


@router.post("/api/tpm-forms/machine-follow/recorders")
def mf_recorders_set(payload: str = Form("[]"), admin: Dict = Depends(get_current_super_admin)):
    try:
        v = json.loads(payload or "[]")
        if not isinstance(v, list):
            raise ValueError
        rec = [str(x).strip() for x in v if str(x).strip()][:200]
    except Exception:
        raise HTTPException(status_code=400, detail="بيانات غير صالحة.")
    conn, is_pg = get_db()
    ph = "%s" if is_pg else "?"
    try:
        c = conn.cursor()
        c.execute(f"DELETE FROM site_settings WHERE key = {ph}", (MF_RECORDERS_KEY,))
        c.execute(f"INSERT INTO site_settings (key, value) VALUES ({ph},{ph})",
                  (MF_RECORDERS_KEY, json.dumps(rec, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()
    return {"status": "success", "recorders": rec}


@router.get("/api/tpm-forms/machine-follow/meta")
def mf_meta(user: Dict = Depends(get_current_any)):
    conn, is_pg = get_db()
    try:
        require_page(conn, user, "tpm_machines")
        c = conn.cursor()
        c.execute("SELECT sap_id, name, role FROM users ORDER BY name")
        people = [{"sap_id": r[0], "name": r[1], "job": r[2] or ""} for r in c.fetchall()]
        from tpm_lists import get_lists, machines_by_factory
        _L = get_lists(conn)
        _mf_f = machines_by_factory(conn, _L)
        c.execute("SELECT COUNT(*), MAX(report_date) FROM machine_follow")
        n, last = c.fetchone()
        c.execute("SELECT COALESCE(MAX(id),0)+1 FROM machine_follow")
        nxt = c.fetchone()[0]
        rec = _mf_recorders(conn, is_pg)
    finally:
        conn.close()
    sup = [p for p in people if p["job"].strip() in ("مشرف إنتاج", "مشرف انتاج", "مشرف تحضير")] or people
    return {"factories": _mf_f, "types": _L["report_types"], "shifts": _L["shifts"], "checks": MF_CHECK_AR,
            "supervisors": sup, "people": people, "next_no": str(nxt), "count": n, "last_date": last or "",
            "can_record": _mf_can_record(rec, user)}


@router.post("/api/tpm-forms/machine-follow")
def mf_save(payload: str = Form(...), report_id: int = Form(0), user: Dict = Depends(get_current_any)):
    try:
        d = json.loads(payload)
    except Exception:
        raise HTTPException(status_code=400, detail="بيانات غير صالحة.")
    rows = []
    for r in d.get("rows") or []:
        if not (str(r.get("machine", "")).strip() and str(r.get("sap", "")).strip() and str(r.get("name", "")).strip()):
            continue
        rr = {"machine": str(r["machine"]).strip(), "sap": str(r["sap"]).strip(), "name": str(r["name"]).strip(),
              "notes": str(r.get("notes", ""))[:500]}
        for k in MF_CHECKS:
            rr[k] = "تم" if r.get(k) in (True, "تم", 1, "1", "true") else "لم يتم"
        rows.append(rr)
    if not rows:
        raise HTTPException(status_code=400, detail="لا يوجد صف مكتمل (الماكينة + رقم الساب + الاسم).")
    conn, is_pg = get_db()
    try:
        from tpm_lists import get_lists
        _L = get_lists(conn)
        _ok = lambda key, v: v in _L[key] or v in (_L["archived"].get(key) or [])
        if not (_ok("report_types", d.get("report_type")) and _ok("factories", d.get("factory")) and _ok("shifts", d.get("shift"))):
            raise HTTPException(status_code=400, detail="نوع التقرير والمصنع والوردية مطلوبة.")
        require_page(conn, user, "tpm_machines")
        require_edit(conn, user, "tpm_machines")
        if not _mf_can_record(_mf_recorders(conn, is_pg), user):
            raise HTTPException(status_code=403, detail="تسجيل تقرير الماكينات مخصص لأفراد بعينهم بتحددهم الإدارة.")
        p = "%s" if is_pg else "?"
        c = conn.cursor()
        if report_id:
            c.execute(f"SELECT id FROM machine_follow WHERE id = {p}", (report_id,))
            if not c.fetchone():
                raise HTTPException(status_code=404, detail="التقرير غير موجود.")
            c.execute(f"UPDATE machine_follow SET report_date={p}, report_type={p}, factory={p}, shift={p}, supervisor={p}, rows_json={p} WHERE id={p}",
                      (str(d.get("date") or "")[:10], d["report_type"], d["factory"], d["shift"], str(d.get("supervisor", ""))[:120],
                       json.dumps(rows, ensure_ascii=False), report_id))
            conn.commit()
            return {"status": "success", "id": report_id, "report_no": str(report_id), "rows": len(rows), "updated": True}
        date = str(d.get("date") or cairo_now().strftime("%Y-%m-%d"))[:10]
        cols = "(report_date, report_type, factory, shift, supervisor, rows_json, created_by)"
        vals = (date, d["report_type"], d["factory"], d["shift"], str(d.get("supervisor", ""))[:120],
                json.dumps(rows, ensure_ascii=False), user.get("sap_id", ""))
        ins = f"INSERT INTO machine_follow {cols} VALUES ({','.join([p]*7)})"
        if is_pg:
            c.execute(ins + " RETURNING id", vals)
            rid = c.fetchone()[0]
        else:
            c.execute(ins, vals)
            rid = c.lastrowid
        c.execute(f"UPDATE machine_follow SET report_no = {p} WHERE id = {p}", (str(rid), rid))
        conn.commit()
    finally:
        conn.close()
    return {"status": "success", "id": rid, "report_no": str(rid), "rows": len(rows)}


def _mf_rec(r):
    return {"id": r[0], "report_no": r[1] or str(r[0]), "date": r[2], "type": r[3], "factory": r[4], "shift": r[5],
            "supervisor": r[6], "rows": json.loads(r[7] or "[]"), "created_by": r[8]}


@router.get("/api/tpm-forms/machine-follow/search")
def mf_search(no: str = "", user: Dict = Depends(get_current_any)):
    conn, is_pg = get_db()
    try:
        require_page(conn, user, "tpm_machines")
        p = "%s" if is_pg else "?"
        c = conn.cursor()
        c.execute(f"SELECT id, report_no, report_date, report_type, factory, shift, supervisor, rows_json, created_by FROM machine_follow WHERE report_no = {p}", (no.strip(),))
        r = c.fetchone()
    finally:
        conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="لا يوجد تقرير بهذا الرقم.")
    return _mf_rec(r)


@router.get("/api/tpm-forms/machine-follow/summary")
def mf_summary(year: str = "", month: str = "", supervisor: str = "", shift: str = "", factory: str = "",
               user: Dict = Depends(get_current_any)):
    conn, is_pg = get_db()
    try:
        require_page(conn, user, "tpm_machines")
        c = conn.cursor()
        c.execute("SELECT id, report_no, report_date, report_type, factory, shift, supervisor, rows_json, created_by FROM machine_follow ORDER BY id")
        recs = [_mf_rec(r) for r in c.fetchall()]
    finally:
        conn.close()
    def ok(r):
        d = str(r["date"])
        return ((not year or d[:4] == year) and (not month or d[5:7] == month.zfill(2))
                and (not supervisor or r["supervisor"] == supervisor) and (not shift or r["shift"] == shift)
                and (not factory or r["factory"] == factory))
    recs = [r for r in recs if ok(r)]
    tech, sups, fields = {}, {}, {k: [0, 0] for k in MF_CHECKS}
    for r in recs:
        for row in r["rows"]:
            t = tech.setdefault(row["name"], [0, 0])
            done = row.get("lube_done") == "تم" or row.get("clean_done") == "تم"
            t[0 if done else 1] += 1
            s = sups.setdefault(r["supervisor"] or "-", [0, 0])
            s[0 if row.get("sup_sign") == "تم" else 1] += 1
            for k in MF_CHECKS:
                fields[k][0 if row.get(k) == "تم" else 1] += 1
    def pack(d, lab=lambda x: x):
        out = []
        for k, (a, b) in d.items():
            tot = a + b
            out.append({"name": lab(k), "done": a, "not_done": b, "done_pct": round(100 * a / tot, 1) if tot else 0,
                        "not_done_pct": round(100 * b / tot, 1) if tot else 0})
        return out
    return {"reports": len(recs), "technicians": pack(tech), "supervisors": pack(sups),
            "fields": pack(fields, lambda k: MF_CHECK_AR[k])}
