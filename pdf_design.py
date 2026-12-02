"""تصميم موحّد لتقارير PDF (RTL عربي): هيدر ملوّن، بطاقات أرقام، جداول مخططة، تذييل بترقيم الصفحات.
يستخدمه تقرير التقييم والتقرير الإداري الشهري. اللوجو: لوجو الشركة + لوجو المنصة على اليسار."""
from typing import Iterable, List, Optional, Sequence

import arabic_reshaper
from bidi.algorithm import get_display
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.utils import ImageReader

import site_config
from shared import BASE_DIR

FONT = "AmiriDesign"
NAVY = "#0b2545"
BLUE = "#2563eb"
SKY = "#dbeafe"
AMBER = "#f59e0b"
INK = "#0f172a"
MUTED = "#64748b"
LINE = "#e2e8f0"
ZEBRA = "#f8fafc"
GREEN = "#16a34a"
RED = "#dc2626"
_registered = False


def ar(text) -> str:
    return get_display(arabic_reshaper.reshape(str(text)))


def register_font():
    global _registered
    if not _registered:
        pdfmetrics.registerFont(TTFont(FONT, str(BASE_DIR / "fonts" / "Amiri-Regular.ttf")))
        _registered = True


_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]


def period_ar(p) -> str:
    try:
        y, m = str(p).split("-")[:2]
        return f"{_MONTHS[int(m) - 1]} {y}"
    except Exception:
        return str(p)


def score_color(pct: Optional[float]) -> str:
    if pct is None:
        return MUTED
    if pct >= 85:
        return GREEN
    if pct >= 60:
        return "#d97706"
    return RED


def _img(*names):
    try:
        from app import _find_asset_image
        p = _find_asset_image(*names)
        if not p:
            return None
        try:  # قصّ الفراغ حول اللوجو عشان يبان أكبر وأوضح
            from PIL import Image, ImageChops
            im = Image.open(str(p)).convert("RGBA")
            bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
            comp = Image.alpha_composite(bg, im).convert("RGB")
            diff = ImageChops.difference(comp, Image.new("RGB", im.size, (255, 255, 255)))
            box = diff.point(lambda v: 255 if v > 12 else 0).getbbox()
            if box:
                pad = 4
                box = (max(0, box[0] - pad), max(0, box[1] - pad), min(im.width, box[2] + pad), min(im.height, box[3] + pad))
                return ImageReader(comp.crop(box))
        except Exception:
            pass
        return ImageReader(str(p))
    except Exception:
        return None


class Doc:
    def __init__(self, canvas, title: str, subtitle: str = "", tag: str = "", spread: bool = False):
        register_font()
        self.c = canvas
        self.title, self.subtitle, self.tag = title, subtitle, tag
        self.spread = spread
        self.band = 3.5 * cm if spread else 3.6 * cm
        self.W, self.H = A4
        self.mx = 1.6 * cm
        self.page = 0
        self.y = 0
        self.new_page(first=True)

    # ---------- صفحة ----------
    def _header_spread(self):
        """هيدر موزّع: لوجو يمين، لوجو شمال، ولوجو في النص فوق، والعنوان تحتهم في النص."""
        c, W, H = self.c, self.W, self.H
        band = self.band
        c.saveState()
        c.setFillColor(colors.HexColor("#f1f5fb"))
        c.rect(0, H - band, W, band, fill=1, stroke=0)
        c.setFillColor(colors.HexColor(NAVY))
        c.rect(0, H - band - 0.1 * cm, W, 0.1 * cm, fill=1, stroke=0)
        c.setFillColor(colors.HexColor(AMBER))
        c.rect(0, H - band - 0.1 * cm, W * 0.28, 0.1 * cm, fill=1, stroke=0)
        c.restoreState()
        elaraby = _img("logo 1", "logo1", "Logo 1", "Logo1")
        benha = _img("logo 2", "logo2", "Logo 2", "Logo2")
        plat = _img("site-icon-512", "site-icon-192")
        lh = 1.25 * cm
        ytop = H - 0.3 * cm - lh
        def put(im, x, w, anchor):
            if im:
                try:
                    c.drawImage(im, x, ytop, width=w, height=lh, preserveAspectRatio=True, anchor=anchor, mask="auto")
                except Exception:
                    pass
        put(elaraby, W - self.mx - 3.2 * cm, 3.2 * cm, "e")   # يمين
        put(benha, self.mx, 2.2 * cm, "w")                      # شمال
        put(plat, W / 2 - 0.65 * cm, 1.3 * cm, "c")             # نص فوق
        c.saveState()
        c.setFillColor(colors.HexColor(NAVY))
        c.setFont(FONT, 18)
        c.drawCentredString(W / 2, H - 2.2 * cm, ar(self.title))
        line = " — ".join(x for x in (self.subtitle, self.tag) if x)
        if line:
            c.setFillColor(colors.HexColor(BLUE))
            c.setFont(FONT, 10.5)
            c.drawCentredString(W / 2, H - 3.05 * cm, ar(line))
        c.restoreState()

    def _header(self):
        if self.spread:
            return self._header_spread()
        c, W, H = self.c, self.W, self.H
        band = 3.6 * cm
        c.saveState()
        c.setFillColor(colors.HexColor("#f1f5fb"))
        c.rect(0, H - band, W, band, fill=1, stroke=0)
        c.setFillColor(colors.HexColor("#dbeafe"))
        c.circle(W - 0.6 * cm, H + 0.2 * cm, 2.4 * cm, fill=1, stroke=0)
        c.setFillColor(colors.HexColor(NAVY))
        c.rect(0, H - band - 0.1 * cm, W, 0.1 * cm, fill=1, stroke=0)
        c.setFillColor(colors.HexColor(AMBER))
        c.rect(0, H - band - 0.1 * cm, W * 0.28, 0.1 * cm, fill=1, stroke=0)
        c.restoreState()
        # شريط اللوجوهات على خلفية بيضاء (يسار): ELARABY ثم Benha EPS وجنبه لوجو المنصة
        plate_h = 2.3 * cm
        px, py = self.mx, H - band / 2 - plate_h / 2
        elaraby = _img("logo 1", "logo1", "Logo 1", "Logo1")
        benha = _img("logo 2", "logo2", "Logo 2", "Logo2")
        plat = _img("site-icon-512", "site-icon-192")
        slot = 1.9 * cm
        seq = [(elaraby, 3.0 * cm), (benha, 1.9 * cm), (plat, 1.9 * cm)]
        seq = [(im, w) for im, w in seq if im]
        plate_w = sum(w for _, w in seq) + 0.35 * cm * (len(seq) + 1)
        c.saveState()
        c.setFillColor(colors.white)
        c.setStrokeColor(colors.HexColor("#cbd5e1"))
        c.setLineWidth(0.8)
        c.roundRect(px, py, plate_w, plate_h, 0.35 * cm, fill=1, stroke=1)
        c.restoreState()
        x = px + 0.35 * cm
        for im, w in seq:
            try:
                c.drawImage(im, x, py + (plate_h - slot) / 2, width=w, height=slot,
                            preserveAspectRatio=True, anchor="c", mask="auto")
            except Exception:
                pass
            x += w + 0.35 * cm
        # العنوان (يمين)
        c.setFillColor(colors.HexColor(NAVY))
        c.setFont(FONT, 23)
        c.drawRightString(W - self.mx, H - 1.7 * cm, ar(self.title))
        c.setFillColor(colors.HexColor(MUTED))
        c.setFont(FONT, 11)
        if self.subtitle:
            c.drawRightString(W - self.mx, H - 2.4 * cm, ar(self.subtitle))
        if self.tag:
            c.setFillColor(colors.HexColor(BLUE))
            c.setFont(FONT, 12)
            c.drawRightString(W - self.mx, H - 3.05 * cm, ar(self.tag))

    def _footer(self):
        c, W = self.c, self.W
        c.saveState()
        c.setStrokeColor(colors.HexColor(LINE))
        c.setLineWidth(0.6)
        c.line(self.mx, 1.5 * cm, W - self.mx, 1.5 * cm)
        c.setFillColor(colors.HexColor(MUTED))
        c.setFont(FONT, 9)
        c.drawRightString(W - self.mx, 0.95 * cm, ar(f"صادر من منصة {site_config.platform_full()} — {site_config.get('factory_name')}"))
        c.drawString(self.mx, 0.95 * cm, str(self.page))
        c.restoreState()

    def new_page(self, first=False):
        if not first:
            self._footer()
            self.c.showPage()
        self.page += 1
        self._header()
        self.y = self.H - self.band - (0.5 if self.spread else 1.0) * cm

    def need(self, h):
        if self.y - h < 2.0 * cm:
            self.new_page()

    def finish(self):
        self._footer()
        self.c.save()

    # ---------- عناصر ----------
    def section(self, text, accent=BLUE):
        self.need((2.6 if self.spread else 2.6) * cm)
        self.y -= (0.55 if self.spread else 0.35) * cm
        c = self.c
        c.saveState()
        c.setFillColor(colors.HexColor(accent))
        c.roundRect(self.W - self.mx - 0.22 * cm, self.y - 0.15 * cm, 0.22 * cm, 0.8 * cm, 0.08 * cm, fill=1, stroke=0)
        c.setFillColor(colors.HexColor(INK))
        c.setFont(FONT, 15)
        c.drawRightString(self.W - self.mx - 0.45 * cm, self.y, ar(text))
        c.restoreState()
        self.y -= (0.95 if self.spread else 1.1) * cm

    def wrap(self, text, size, maxw) -> List[str]:
        words, lines, cur = str(text).split(), [], ""
        for w in words:
            t = (cur + " " + w).strip()
            if pdfmetrics.stringWidth(ar(t), FONT, size) <= maxw or not cur:
                cur = t
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        return lines or [""]

    def info_card(self, pairs: Sequence[tuple], cols=2):
        """بطاقة بيانات: pairs = [(label, value), ...] تتوزع على cols أعمدة من اليمين."""
        c = self.c
        rows = (len(pairs) + cols - 1) // cols
        h = rows * 0.95 * cm + 0.5 * cm
        self.need(h + 0.3 * cm)
        x0, w = self.mx, self.W - 2 * self.mx
        c.saveState()
        c.setFillColor(colors.HexColor(ZEBRA))
        c.setStrokeColor(colors.HexColor(LINE))
        c.roundRect(x0, self.y - h, w, h, 0.3 * cm, fill=1, stroke=1)
        colw = w / cols
        for i, (lab, val) in enumerate(pairs):
            r, k = divmod(i, cols)
            xr = x0 + w - k * colw - 0.4 * cm
            yy = self.y - 0.75 * cm - r * 0.95 * cm
            c.setFillColor(colors.HexColor(MUTED))
            c.setFont(FONT, 9.5)
            c.drawRightString(xr, yy + 0.32 * cm, ar(lab))
            c.setFillColor(colors.HexColor(INK))
            c.setFont(FONT, 12.5)
            c.drawRightString(xr, yy - 0.12 * cm, ar(val if val not in (None, "") else "—"))
        c.restoreState()
        self.y -= h + 0.55 * cm

    def kpis(self, items: Sequence[tuple]):
        """بطاقات أرقام: items = [(label, value_text, color_hex), ...] من اليمين لليسار."""
        c = self.c
        n = len(items)
        gap = 0.4 * cm
        w = (self.W - 2 * self.mx - gap * (n - 1)) / n
        h = (1.7 if self.spread else 2.3) * cm
        self.need(h + 0.3 * cm)
        c.saveState()
        for i, (lab, val, col) in enumerate(items):
            x = self.W - self.mx - (i + 1) * w - i * gap
            c.setFillColor(colors.white)
            c.setStrokeColor(colors.HexColor(LINE))
            c.setLineWidth(0.8)
            c.roundRect(x, self.y - h, w, h, 0.35 * cm, fill=1, stroke=1)
            c.setFillColor(colors.HexColor(col))
            c.roundRect(x, self.y - h, w, 0.18 * cm, 0.09 * cm, fill=1, stroke=0)
            c.setFont(FONT, 20 if self.spread else 24)
            c.drawCentredString(x + w / 2, self.y - (0.95 if self.spread else 1.2) * cm, ar(val))
            c.setFillColor(colors.HexColor(MUTED))
            c.setFont(FONT, 10)
            c.drawCentredString(x + w / 2, self.y - (1.4 if self.spread else 1.85) * cm, ar(lab))
        c.restoreState()
        self.y -= h + (0.3 if self.spread else 0.6) * cm

    def table(self, headers: Sequence[str], widths: Sequence[float], rows: Iterable[Sequence], aligns=None,
              bar_col: Optional[int] = None, colors_col: Optional[dict] = None, empty_text="لا توجد بيانات."):
        """جدول RTL: العمود الأول في الأقصى يمينًا. widths نسب (تُطبَّع على عرض الصفحة).
        bar_col: فهرس عمود قيمته نسبة 0-100 تُرسم كشريط تقدّم ملوّن."""
        c = self.c
        total = self.W - 2 * self.mx
        s = float(sum(widths))
        ws = [total * w / s for w in widths]
        aligns = aligns or ["r"] + ["c"] * (len(headers) - 1)
        rows = list(rows)

        def draw_header():
            self.need(1.5 * cm)
            c.saveState()
            c.setFillColor(colors.HexColor(NAVY))
            c.roundRect(self.mx, self.y - 0.85 * cm, total, 0.85 * cm, 0.2 * cm, fill=1, stroke=0)
            c.setFillColor(colors.white)
            c.setFont(FONT, 10.5)
            x = self.W - self.mx
            for h, w, al in zip(headers, ws, aligns):
                self._cell(h, x, w, self.y - 0.58 * cm, al, 10.5)
                x -= w
            c.restoreState()
            self.y -= 0.95 * cm

        if not rows:
            self.need(1.2 * cm)
            c.saveState()
            c.setFillColor(colors.HexColor(MUTED))
            c.setFont(FONT, 11)
            c.drawRightString(self.W - self.mx - 0.2 * cm, self.y - 0.3 * cm, ar(empty_text))
            c.restoreState()
            self.y -= 1.0 * cm
            return
        draw_header()
        for ri, row in enumerate(rows):
            # ارتفاع الصف حسب أطول خلية نصية ملفوفة
            lines_per = []
            for ci, val in enumerate(row):
                if ci == bar_col or aligns[ci] != "r":
                    lines_per.append([str(val)])
                else:
                    lines_per.append(self.wrap(val, 11, ws[ci] - 0.5 * cm))
            nl = max(len(l) for l in lines_per)
            rh = max((0.72 if self.spread else 0.85) * cm, nl * 0.55 * cm + 0.3 * cm)
            if self.y - rh < 2.0 * cm:
                self.new_page()
                draw_header()
            c.saveState()
            if ri % 2 == 0:
                c.setFillColor(colors.HexColor(ZEBRA))
                c.rect(self.mx, self.y - rh, total, rh, fill=1, stroke=0)
            c.setStrokeColor(colors.HexColor(LINE))
            c.setLineWidth(0.4)
            c.line(self.mx, self.y - rh, self.mx + total, self.y - rh)
            x = self.W - self.mx
            for ci, (val, w, al) in enumerate(zip(row, ws, aligns)):
                col = INK
                if colors_col and ci in colors_col:
                    col = colors_col[ci](val) if callable(colors_col[ci]) else colors_col[ci]
                if ci == bar_col:
                    try:
                        pct = max(0.0, min(100.0, float(str(val).replace('%', ''))))
                        txt = f"{pct:g}%"
                    except Exception:
                        pct, txt = None, str(val)
                    bw = w - 1.6 * cm
                    c.setFillColor(colors.HexColor("#e5e7eb"))
                    c.roundRect(x - w + 0.3 * cm, self.y - rh / 2 - 0.12 * cm, bw, 0.24 * cm, 0.12 * cm, fill=1, stroke=0)
                    if pct is not None:
                        c.setFillColor(colors.HexColor(score_color(pct)))
                        c.roundRect(x - w + 0.3 * cm, self.y - rh / 2 - 0.12 * cm, max(0.2 * cm, bw * pct / 100), 0.24 * cm, 0.12 * cm, fill=1, stroke=0)
                    c.setFillColor(colors.HexColor(INK))
                    c.setFont(FONT, 10)
                    c.drawString(x - w + 0.3 * cm + bw + 0.15 * cm, self.y - rh / 2 - 0.1 * cm, ar(txt))
                else:
                    c.setFillColor(colors.HexColor(col))
                    c.setFont(FONT, 11)
                    for li, ln in enumerate(lines_per[ci]):
                        self._cell(ln, x, w, self.y - 0.55 * cm - li * 0.55 * cm - (rh - 0.85 * cm - (nl - 1) * 0.55 * cm) / 2 + 0.0, al, 11)
                x -= w
            c.restoreState()
            self.y -= rh
        self.y -= (0.3 if self.spread else 0.5) * cm

    def _cell(self, text, xr, w, y, al, size):
        c = self.c
        t = ar(text)
        c.setFont(FONT, size)
        if al == "r":
            c.drawRightString(xr - 0.25 * cm, y, t)
        elif al == "l":
            c.drawString(xr - w + 0.25 * cm, y, t)
        else:
            c.drawCentredString(xr - w / 2, y, t)

    def note_box(self, title, text, color=AMBER):
        c = self.c
        inner = self.W - 2 * self.mx - 1.0 * cm
        lines = self.wrap(text, 11, inner)
        h = 0.9 * cm + len(lines) * 0.55 * cm
        self.need(h + 0.3 * cm)
        c.saveState()
        c.setFillColor(colors.HexColor("#fffbeb" if color == AMBER else "#eff6ff"))
        c.setStrokeColor(colors.HexColor(color))
        c.setLineWidth(0.8)
        c.roundRect(self.mx, self.y - h, self.W - 2 * self.mx, h, 0.3 * cm, fill=1, stroke=1)
        c.setFillColor(colors.HexColor(color))
        c.setFont(FONT, 10.5)
        c.drawRightString(self.W - self.mx - 0.4 * cm, self.y - 0.55 * cm, ar(title))
        c.setFillColor(colors.HexColor(INK))
        c.setFont(FONT, 11)
        for i, ln in enumerate(lines):
            c.drawRightString(self.W - self.mx - 0.4 * cm, self.y - 1.15 * cm - i * 0.55 * cm, ar(ln))
        c.restoreState()
        self.y -= h + (0.3 if self.spread else 0.5) * cm
