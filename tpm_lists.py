# -*- coding: utf-8 -*-
"""قوائم الاختيارات القابلة للتعديل (للأدمن المركزي): تُخزَّن كتجاوزات فوق القوائم الافتراضية.
- لا يُحذف أي سجل قديم: العنصر المحذوف يُؤرشَف، والمُعاد تسميته يُحفظ في خريطة renames فتبقى عدّاداته صحيحة.
- الماكينات: إضافة/تعديل/إيقاف من جدول machines نفسه (الإيقاف = active:false في extra_json، لا حذف)."""
import json
from typing import Dict, List

from fastapi import APIRouter, Depends, Form, HTTPException

from shared import get_current_super_admin, get_db

router = APIRouter()
SETTING_KEY = "tpm_lists"

# المفتاح -> (العنوان، الوصف أين تظهر)
LIST_DEFS = {
    "factories": ("المصانع", "قائمة المصنع في كل النماذج والتقارير"),
    "tag_types": ("أنواع التاجات", "نوع التاج + أعمدة الملخص في تاج ماتريكس"),
    "phenomena": ("الظواهر (تاج ماتريكس)", "صفوف جدول الظاهرة × الفاقد"),
    "shifts": ("الورديات (النماذج والتقارير)", "وردية التاج وتقرير متابعة الماكينات"),
    "delay_reasons": ("أسباب التأخير", "نموذج التاج"),
    "opl_classes": ("تصنيفات OPL", "نموذج OPL"),
    "kaizen_statuses": ("حالات الكايزن", "حالة الاقتراح في نموذج الكايزن"),
    "teams": ("الفرق", "قائمة الفريق في نماذج إتقان"),
    "report_types": ("أنواع تقرير متابعة الماكينات", "تقرير متابعة حالة الماكينات"),
}


def _defaults() -> Dict:
    import tpm_forms_routes as R
    return {
        "factories": list(R.FACTORIES), "tag_types": list(R.TAG_TYPES), "phenomena": list(R.PHENOMENA),
        "shifts": list(R.SHIFTS), "delay_reasons": list(R.DELAY_REASONS), "opl_classes": list(R.OPL_CLASSES), "kaizen_statuses": list(R.KAIZEN_STATUSES),
        "teams": list(R.TEAMS), "report_types": list(R.REPORT_TYPES),
        "groups": [{"name": k, "losses": list(v)} for k, v in R.LOSS_GROUPS.items()],
        "loss_order": list(R.LOSS_ORDER),
    }


def load_config(conn) -> Dict:
    ph = "%s" if _is_pg(conn) else "?"
    try:
        c = conn.cursor()
        c.execute(f"SELECT value FROM site_settings WHERE key = {ph}", (SETTING_KEY,))
        row = c.fetchone()
        if row and row[0]:
            d = json.loads(row[0])
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {}


def _is_pg(conn) -> bool:
    return conn.__class__.__module__.startswith("psycopg")


def machine_active(extra_json) -> bool:
    try:
        return json.loads(extra_json or "{}").get("active", True) is not False
    except Exception:
        return True


def get_lists(conn) -> Dict:
    """القوائم الفعّالة: الافتراضي + تجاوزات الأدمن. يرجع أيضًا renames/archived لاستخدامها في العدّ."""
    d = _defaults()
    cfg = load_config(conn)
    out = {k: list((cfg.get("lists") or {}).get(k) or d[k]) for k in LIST_DEFS}
    groups = cfg.get("groups") or d["groups"]
    out["groups"] = groups
    out["loss_groups"] = {g["name"]: list(g["losses"]) for g in groups}
    flat = [l for g in groups for l in g["losses"]]
    order = [l for l in (cfg.get("loss_order") or d["loss_order"]) if l in flat]
    order += [l for l in flat if l not in order]
    out["loss_order"] = order
    out["renames"] = cfg.get("renames") or {}
    out["archived"] = cfg.get("archived") or {}
    return out


def norm(lists: Dict, key: str, val):
    """يحوّل القيمة المخزنة في سجل قديم إلى اسمها الحالي (بعد إعادة التسمية)."""
    m = (lists.get("renames") or {}).get(key) or {}
    v = val
    for _ in range(6):
        if v in m and m[v] != v:
            v = m[v]
        else:
            break
    return v


def machines_by_factory(conn, lists: Dict) -> Dict[str, List[str]]:
    c = conn.cursor()
    c.execute("SELECT name, area, extra_json FROM machines ORDER BY area, name")
    res = {f: [] for f in lists["factories"]}
    for name, area, ex in c.fetchall():
        if machine_active(ex):
            res.setdefault(area, []).append(name)
    return {f: v for f, v in res.items() if f in lists["factories"] or v}


# ------------------------------------------------------------------ API
def _clean_name(x) -> str:
    s = " ".join(str(x or "").split())
    if len(s) > 80:
        raise HTTPException(status_code=400, detail="الاسم طويل (الحد 80 حرف).")
    return s


def _items(arr, label):
    """arr: [{name, orig}] -> list of (name, orig) بعد التنظيف والتحقق من عدم التكرار."""
    res, seen = [], set()
    for it in arr or []:
        if isinstance(it, str):
            it = {"name": it, "orig": it}
        n = _clean_name(it.get("name"))
        if not n:
            continue
        if n in seen:
            raise HTTPException(status_code=400, detail=f"الاسم «{n}» مكرر في {label}.")
        seen.add(n)
        o = _clean_name(it.get("orig")) or ""
        res.append((n, o))
    if len(res) > 80:
        raise HTTPException(status_code=400, detail=f"{label}: الحد الأقصى 80 عنصر.")
    return res


def _apply(cfg_renames, cfg_arch, key, prev_names, new_pairs):
    """يحدّث renames/archived لمفتاح واحد ويرجع قائمة الأسماء الجديدة."""
    ren = dict(cfg_renames.get(key) or {})
    arch = list(cfg_arch.get(key) or [])
    new_names = [n for n, _ in new_pairs]
    moved_from = set()
    for n, o in new_pairs:
        if o and o != n:
            ren[o] = n
            moved_from.add(o)
            for k2, v2 in list(ren.items()):
                if v2 == o:
                    ren[k2] = n
    for n in new_names:  # اسم حالي لا يجوز أن يكون مفتاح إعادة تسمية
        ren.pop(n, None)
    for old in prev_names:
        if old not in new_names and old not in moved_from and old not in arch:
            arch.append(old)
    arch = [a for a in arch if a not in new_names]
    cfg_renames[key] = ren
    cfg_arch[key] = arch
    return new_names


@router.get("/api/tpm-lists")
def get_lists_admin(admin: Dict = Depends(get_current_super_admin)):
    conn, is_pg = get_db()
    try:
        from tpm_forms_routes import _seed_machines
        _seed_machines(conn, is_pg)
        L = get_lists(conn)
        c = conn.cursor()
        c.execute("SELECT id, code, name, area, extra_json FROM machines ORDER BY area, name")
        machines = [{"id": r[0], "code": r[1], "name": r[2], "area": r[3], "active": machine_active(r[4])} for r in c.fetchall()]
    finally:
        conn.close()
    lists = [{"key": k, "title": LIST_DEFS[k][0], "hint": LIST_DEFS[k][1], "items": L[k],
              "archived": L["archived"].get(k, [])} for k in LIST_DEFS]
    return {"lists": lists, "groups": L["groups"], "archived_losses": L["archived"].get("losses", []),
            "archived_groups": L["archived"].get("groups", []), "machines": machines}


@router.post("/api/tpm-lists")
def save_lists_admin(config: str = Form("{}"), admin: Dict = Depends(get_current_super_admin)):
    try:
        raw = json.loads(config or "{}")
    except Exception:
        raise HTTPException(status_code=400, detail="إعداد غير صالح.")
    conn, is_pg = get_db()
    ph = "%s" if is_pg else "?"
    try:
        prev = get_lists(conn)
        cfg = load_config(conn)
        ren, arch = dict(cfg.get("renames") or {}), dict(cfg.get("archived") or {})
        lists = dict(cfg.get("lists") or {})
        for key in LIST_DEFS:
            if key not in (raw.get("lists") or {}):
                continue
            pairs = _items(raw["lists"][key], LIST_DEFS[key][0])
            if not pairs:
                raise HTTPException(status_code=400, detail=f"«{LIST_DEFS[key][0]}» لازم تحتوي عنصر واحد على الأقل.")
            if key == "factories":
                # إعادة تسمية مصنع تُحدّث مصنع الماكينات المرتبطة
                c = conn.cursor()
                for n, o in pairs:
                    if o and o != n:
                        c.execute(f"UPDATE machines SET area = {ph} WHERE area = {ph}", (n, o))
            lists[key] = _apply(ren, arch, key, prev[key], pairs)
        out = {"lists": lists, "renames": ren, "archived": arch}
        # مجموعات الفواقد والفواقد
        if "groups" in raw:
            gpairs = _items([{"name": g.get("name"), "orig": g.get("orig")} for g in raw["groups"]], "مجموعات الفواقد")
            if not gpairs:
                raise HTTPException(status_code=400, detail="لازم مجموعة فاقد واحدة على الأقل.")
            all_l, lpairs, groups = set(), [], []
            for g, (gn, _go) in zip(raw["groups"], gpairs):
                lp = _items(g.get("losses"), "الفواقد")
                for n, o in lp:
                    if n in all_l:
                        raise HTTPException(status_code=400, detail=f"الفاقد «{n}» مكرر بين المجموعات.")
                    all_l.add(n)
                lpairs += lp
                groups.append({"name": gn, "losses": [n for n, _ in lp]})
            prev_losses = [l for g in prev["groups"] for l in g["losses"]]
            _apply(ren, arch, "groups", [g["name"] for g in prev["groups"]], gpairs)
            _apply(ren, arch, "losses", prev_losses, lpairs)
            # ترتيب أعمدة الماتريكس: القديم محفوظ (بعد إعادة التسمية) ثم الجديد
            nm = {o: n for n, o in lpairs if o}
            order = [nm.get(l, l) for l in prev["loss_order"]]
            order = [l for l in order if l in all_l]
            order += [n for n, _ in lpairs if n not in order]
            out["groups"], out["loss_order"] = groups, order
        else:
            if cfg.get("groups"):
                out["groups"] = cfg["groups"]
                out["loss_order"] = cfg.get("loss_order")
        c = conn.cursor()
        c.execute(f"DELETE FROM site_settings WHERE key = {ph}", (SETTING_KEY,))
        c.execute(f"INSERT INTO site_settings (key, value) VALUES ({ph},{ph})", (SETTING_KEY, json.dumps(out, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()
    return {"status": "success"}


@router.post("/api/tpm-lists/machines")
def save_machines_admin(config: str = Form("[]"), admin: Dict = Depends(get_current_super_admin)):
    """machines: [{id?, name, area, active}] — إضافة/إعادة تسمية/نقل/إيقاف. لا حذف أبدًا."""
    try:
        rows = json.loads(config or "[]")
        assert isinstance(rows, list)
    except Exception:
        raise HTTPException(status_code=400, detail="إعداد غير صالح.")
    conn, is_pg = get_db()
    ph = "%s" if is_pg else "?"
    try:
        c = conn.cursor()
        L = get_lists(conn)
        cfg = load_config(conn)
        ren = dict(cfg.get("renames") or {})
        mren = dict(ren.get("machines") or {})
        valid_f = set(L["factories"])
        seen = set()
        for r in rows:
            name, area = _clean_name(r.get("name")), _clean_name(r.get("area"))
            if not name or area not in valid_f:
                raise HTTPException(status_code=400, detail="لكل ماكينة اسم ومصنع من قائمة المصانع.")
            key = (area, name)
            if key in seen and r.get("active", True):
                raise HTTPException(status_code=400, detail=f"الماكينة «{name}» مكررة في {area}.")
            if r.get("active", True):
                seen.add(key)
            active = r.get("active", True) is not False
            mid = r.get("id")
            if mid:
                c.execute(f"SELECT name, extra_json FROM machines WHERE id = {ph}", (mid,))
                old = c.fetchone()
                if not old:
                    continue
                try:
                    ex = json.loads(old[1] or "{}")
                except Exception:
                    ex = {}
                ex["active"] = active
                if old[0] != name:
                    mren[old[0]] = name
                    for k2, v2 in list(mren.items()):
                        if v2 == old[0]:
                            mren[k2] = name
                c.execute(f"UPDATE machines SET name = {ph}, area = {ph}, extra_json = {ph} WHERE id = {ph}",
                          (name, area, json.dumps(ex, ensure_ascii=False), mid))
            else:
                c.execute("SELECT COALESCE(MAX(id),0)+1 FROM machines")
                nxt = c.fetchone()[0]
                c.execute(f"INSERT INTO machines (code, name, area, status, extra_json) VALUES ({ph},{ph},{ph},'running',{ph})",
                          (f"{area}-N{nxt}", name, area, json.dumps({"active": True})))
        ren["machines"] = mren
        cfg["renames"] = ren
        c.execute(f"DELETE FROM site_settings WHERE key = {ph}", (SETTING_KEY,))
        c.execute(f"INSERT INTO site_settings (key, value) VALUES ({ph},{ph})", (SETTING_KEY, json.dumps(cfg, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()
    return {"status": "success"}
