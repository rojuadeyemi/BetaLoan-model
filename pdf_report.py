"""PDF eligibility report for the decision engines (ZedLine and Private Loans).
"""

from __future__ import annotations

import io
import json
import logging
import os
from datetime import datetime
from functools import lru_cache
from typing import Any, Iterable, Mapping, Optional
from xml.sax.saxutils import escape

logger = logging.getLogger(__name__)

try:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import (KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table,
                                    TableStyle)
except ImportError as exc:                                      # pragma: no cover
    raise ImportError("reportlab is required: pip install reportlab") from exc

# ═══════════════════════════════════════════════════════════════════════
# Field classification (drives formatting and grouping)
# ═══════════════════════════════════════════════════════════════════════
MONEY_FIELDS = frozenset({
    "offered_limit", "offered_amount", "interest_amount", "mgt_fee", "total_repayment",
    "credit_limit", "principal_offer", "installment", "salary", "monthly_income",
    "median_inflow", "average_inflow", "average_outflow", "median_net", "average_net",
    "net_floor", "worst_net", "best_net", "balance_floor", "monthly_repayment",
    "existing_monthly_repayment", "disposable_income", "inflow_median", "base_net",
    "betting_amount", "slope",
})
PERCENT_FIELDS = frozenset({
    "persistence", "zeroing_rate", "existing_dtir", "betting_ratio", "net_to_gross",
    "effective_cost_ratio", "repayment_net_ratio", "pricing",
})
MULTIPLE_FIELDS = frozenset({"average_dscr", "stress_dscr", "worst_dscr", "best_dscr"})
MASKED_FIELDS = frozenset({"salary"})
# Only meaningful when an offer was made (the engines zero them on a decline)
OFFER_DEPENDENT = frozenset({
    "average_dscr", "stress_dscr", "worst_dscr", "best_dscr", "repayment_net_ratio",
    "effective_cost_ratio", "pricing", "installment", "principal_offer", "max_tenor", "max_yield",
})
LABELS = {
    "cv_net": "Volatility (CV of net flow)",
    "slope": "Net-flow trend (per month)",
    "persistence": "Months with positive net flow",
    "zeroing_rate": "Month-ends below zeroing threshold",
    "balance_floor": "Balance floor (25th percentile)",
    "net_floor": "Net-flow floor (25th percentile)",
    "existing_dtir": "Existing debt-to-income",
    "existing_monthly_repayment": "Existing monthly repayment",
    "recency": "Recent salary received",
}
RECORD_FIELDS = ("stage", "model_version", "policy_mode", "evaluated_at")

# (label, field) - shown in this order when the result has the field
OFFER_ROWS = (
    ("Offered limit", "offered_limit"),
    ("Credit limit", "credit_limit"),
    ("Principal offer", "principal_offer"),
    ("Management fee", "mgt_fee"),
    ("Amount disbursed", "offered_amount"),
    ("Interest", "interest_amount"),
    ("Total repayment", "total_repayment"),
    ("Installment", "installment"),
    ("Pricing", "pricing"),
    ("Effective cost", "effective_cost_ratio"),
)
RISK_ROWS = (
    ("Risk score", "risk_score"),
    ("Risk band", "risk_band"),
    ("Bureau score", "credit_score"),
    ("Average DSCR", "average_dscr"),
    ("Stress DSCR", "stress_dscr"),
)
GROUPS = (
    ("Cash flow", ("average_inflow", "median_inflow", "average_outflow", "average_net", "median_net",
                   "net_floor", "worst_net", "best_net", "cv_net", "persistence", "slope",
                   "inflow_median", "base_net", "net_to_gross", "disposable_income", "salary",
                   "monthly_income")),
    ("Balances & obligations", ("balance_floor", "zeroing_rate", "monthly_repayment",
                                "existing_monthly_repayment", "existing_dtir", "total_loans",
                                "betting_amount", "betting_ratio")),
    ("Statement", ("recency")),
    ("Debt service", ("worst_dscr", "best_dscr", "repayment_net_ratio")),
)

GREEN, RED, AMBER = "#2e7d32", "#c62828", "#ef6c00"
STATUS_COLOURS = {
    "approve": GREEN, "approved": GREEN, "eligible": GREEN, "qualified": GREEN,
    "decline": RED, "declined": RED, "ineligible": RED, "not_qualified": RED,
}
SHADE, GRID, MUTED = colors.HexColor("#f3f4f6"), colors.HexColor("#d1d5db"), colors.HexColor("#6b7280")


# ═══════════════════════════════════════════════════════════════════════
# Fonts: the built-in Helvetica has no ₦ glyph, so register a TTF that does
# ═══════════════════════════════════════════════════════════════════════
_FONT_CANDIDATES = (                     # (regular, bold); first pair found with a ₦ glyph wins
    (os.environ.get("PDF_FONT_PATH", ""), os.environ.get("PDF_FONT_BOLD_PATH", "")),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    (r"C:\Windows\Fonts\segoeui.ttf", r"C:\Windows\Fonts\segoeuib.ttf"),
    (r"C:\Windows\Fonts\arial.ttf", r"C:\Windows\Fonts\arialbd.ttf"),
    ("/Library/Fonts/Arial Unicode.ttf", ""),
    ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", ""),
)


@lru_cache(maxsize=1)
def _fonts() -> tuple[str, str, str]:
    """(regular font, bold font, currency prefix). Registered once per process."""
    for regular, bold in _FONT_CANDIDATES:
        if not regular or not os.path.isfile(regular):
            continue
        try:
            face = TTFont("ReportSans", regular)
            if 0x20A6 not in face.face.charToGlyph:              # no naira sign
                continue
            pdfmetrics.registerFont(face)
            bold_name = "ReportSans"
            if bold and os.path.isfile(bold):
                pdfmetrics.registerFont(TTFont("ReportSans-Bold", bold))
                bold_name = "ReportSans-Bold"
            pdfmetrics.registerFontFamily("ReportSans", normal="ReportSans", bold=bold_name,
                                          italic="ReportSans", boldItalic=bold_name)
            logger.debug("PDF font: %s", regular)
            return "ReportSans", bold_name, "₦"
        except Exception as exc:                                # noqa: BLE001
            logger.debug("Font %s unusable: %s", regular, exc)
    logger.info("No TTF font with a naira sign found; using 'NGN' (set PDF_FONT_PATH to change)")
    return "Helvetica", "Helvetica-Bold", "NGN "


# ═══════════════════════════════════════════════════════════════════════
# Formatting
# ═══════════════════════════════════════════════════════════════════════
def _label(key: str, plain: bool = False) -> str:
    """Display label; ``plain`` skips the descriptive LABELS (used for score components)."""
    if key in LABELS and not plain:
        return LABELS[key]
    text = key.replace("_", " ").strip()
    for short in ("dscr", "dtir", "cv", "dpd", "cac", "crc"):
        text = " ".join(w.upper() if w == short else w for w in text.split())
    return text[:1].upper() + text[1:]

def fmt_value(key: str, value: Any, currency: str = "₦") -> str:
    """Human-readable value for a result field."""
    if value is None:
        return "—"
    if key in MASKED_FIELDS:
        return "****"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        if key in MONEY_FIELDS:
            sign = "-" if value < 0 else ""
            return f"{sign}{currency}{abs(value):,.2f}"
        if key in PERCENT_FIELDS:
            return f"{value:.1%}"
        if key in MULTIPLE_FIELDS:
            return f"{value:.2f}×"
        if key in ("credit_score"):
            return f"{value:.1f}"
        return f"{value:,}" if isinstance(value, int) else f"{value:,.2f}"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, default=str)
    return str(value)


# ═══════════════════════════════════════════════════════════════════════
# Building blocks
# ═══════════════════════════════════════════════════════════════════════
class _Builder:
    def __init__(self, currency: str, font: str, bold: str):
        self.currency = currency
        base = getSampleStyleSheet()
        self.title = ParagraphStyle("RTitle", parent=base["Title"], fontName=bold, fontSize=18,
                                    spaceAfter=2, alignment=0)
        self.h2 = ParagraphStyle("RH2", parent=base["Heading2"], fontName=bold, fontSize=12,
                                 spaceBefore=8, spaceAfter=4)
        self.body = ParagraphStyle("RBody", parent=base["Normal"], fontName=font, fontSize=9, leading=12)
        self.muted = ParagraphStyle("RMuted", parent=self.body, textColor=MUTED, fontSize=8)
        self.cell = ParagraphStyle("RCell", parent=self.body, fontSize=8.5, leading=11)
        self.cell_r = ParagraphStyle("RCellR", parent=self.cell, alignment=TA_RIGHT)
        self.bold = bold

    def p(self, text: str, style: Optional[ParagraphStyle] = None) -> Paragraph:
        """Paragraph from PLAIN text (escaped, so '&' or '<' in data can't break the PDF)."""
        return Paragraph(escape(str(text)), style or self.body)

    def table(self, rows: list[list[str]], widths: Iterable[float], header: Optional[list[str]] = None,
              right_cols: Iterable[int] = (), total_row: bool = False) -> Table:
        right_cols = set(right_cols)
        data = []
        if header:
            data.append([Paragraph(f"<b>{escape(h)}</b>", self.cell_r if i in right_cols else self.cell)
                         for i, h in enumerate(header)])
        for row in rows:
            data.append([self.p(v, self.cell_r if i in right_cols else self.cell) for i, v in enumerate(row)])

        style = [
            ("GRID", (0, 0), (-1, -1), 0.4, GRID),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]
        if header:
            style.append(("BACKGROUND", (0, 0), (-1, 0), SHADE))
        else:
            style.append(("BACKGROUND", (0, 0), (0, -1), SHADE))
        if total_row:
            style += [("BACKGROUND", (0, -1), (-1, -1), SHADE), ("LINEABOVE", (0, -1), (-1, -1), 0.8, MUTED)]
        t = Table(data, colWidths=list(widths), repeatRows=1 if header else 0, hAlign="LEFT")
        t.setStyle(TableStyle(style))
        return t

    def kv_rows(self, result: Mapping, keys: Iterable[tuple[str, str]]) -> list[list[str]]:
        return [[label, fmt_value(key, result[key], self.currency)]
                for label, key in keys if result.get(key) is not None]

    def section(self, title: str, *flowables) -> KeepTogether:
        """Heading kept on the same page as (the start of) its content."""
        return KeepTogether([Paragraph(escape(title), self.h2), *flowables])


def _status_banner(b: _Builder, status: str) -> Table:
    colour = STATUS_COLOURS.get(status.lower(), AMBER)
    text = escape(status.replace("_", " ").upper())
    banner = Table([[Paragraph(f'<font color="white"><b>DECISION: {text}</b></font>',
                               ParagraphStyle("Banner", parent=b.body, fontName=b.bold, fontSize=12, leading=15))]],
                   colWidths=[170 * mm], hAlign="LEFT")
    banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(colour)),
        ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
    ]))
    return banner


def _page_decor(title: str, generated: str, font: str):
    def draw(canvas, doc) -> None:
        canvas.saveState()
        canvas.setFont(font, 7.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(doc.leftMargin, 12 * mm, f"{title} · Confidential · Generated {generated}")
        canvas.drawRightString(A4[0] - doc.rightMargin, 12 * mm, f"Page {doc.page}")
        canvas.restoreState()
    return draw


# ═══════════════════════════════════════════════════════════════════════
# Entry point
# ═══════════════════════════════════════════════════════════════════════
def generate_report(
    result: dict,
    reasons: Optional[list] = None,
    applicant_info: Optional[dict] = None,
    *,
    title: str = "QuickLoan Eligibility Report",
    tenor_days: Optional[int] = 30,
    include_all_fields: bool = True,
) -> bytes:
    """Build the PDF and return its bytes.

    result            decision-engine output (either stage, either product)
    reasons           ineligibility reasons; defaults to result["ineligibility_reasons"]
    applicant_info    shown as "Applicant details"
    title             report title (also used in the PDF metadata and footer)
    tenor_days        shown in the offer summary for approved offers (None to hide)
    include_all_fields  add the remaining fields, grouped, after the summary
    """
    font, bold, currency = _fonts()
    b = _Builder(currency, font, bold)
    reasons = reasons if reasons is not None else result.get("ineligibility_reasons", []) or []
    status = str(result.get("status") or "unknown")
    approved = STATUS_COLOURS.get(status.lower()) == GREEN
    generated = datetime.now().strftime("%d %b %Y, %H:%M")
    full = (100 * mm, 70 * mm)
    shown: set[str] = {"status", "ineligibility_reasons", "score_breakdown", *RECORD_FIELDS}
    if not approved:
        shown |= OFFER_DEPENDENT                    # zeroed on a decline: hide, don't print 0.00x
    if result.get("customer_type") in (None, "", "unknown"):
        shown.add("customer_type")
    story: list = []

    # ── header + decision ─────────────────────────────────────────────
    story += [Paragraph(escape(title), b.title), b.p(f"Generated {generated}", b.muted), Spacer(1, 5 * mm),
              _status_banner(b, status), Spacer(1, 2 * mm)]

    if applicant_info:
        rows = [[_label(k), fmt_value(k, v, currency)] for k, v in applicant_info.items()]
        story.append(b.section("Applicant details", b.table(rows, full)))

    # ── offer + risk summary ──────────────────────────────────────────
    if approved:
        tenor_days = result.get("max_tenor", tenor_days)
        offer = b.kv_rows(result, OFFER_ROWS)
        if offer and tenor_days:
            offer.append(["Tenor", f"{tenor_days} days"])
        if offer:
            story.append(b.section("Offer summary", b.table(offer, full)))
    shown.update(k for _, k in OFFER_ROWS)

    risk = b.kv_rows(result, [(label, key) for label, key in RISK_ROWS if key not in shown])
    if risk:
        story.append(b.section("Risk summary", b.table(risk, full)))
    shown.update(k for _, k in RISK_ROWS)

    # ── score breakdown ───────────────────────────────────────────────
    breakdown = result.get("score_breakdown") or {}
    if breakdown:
        header = ["Component", "Points"]
        rows, total, total_max = [], 0.0, 0.0
        for key, pts in breakdown.items():
            pts = float(pts or 0)
            total += pts
            row = [_label(key, plain=True), f"{pts:.2f}"]
            rows.append(row)
        total_row = ["Total", f"{total:.2f}"]
        rows.append(total_row)
        widths = (100 * mm, 70 * mm)
        story.append(b.section("Risk score breakdown",
                               b.table(rows, widths, header=header, right_cols=range(1, 4), total_row=True)))

    # ── remaining fields, grouped ─────────────────────────────────────
    if include_all_fields:
        for heading, keys in GROUPS:
            rows = [[_label(k), fmt_value(k, result[k], currency)] for k in keys
                    if k in result and result[k] is not None and k not in shown]
            shown.update(keys)
            if rows:
                story.append(b.section(heading, b.table(rows, full)))
        rest = [[_label(k), fmt_value(k, v, currency)] for k, v in result.items()
                if k not in shown and v is not None]
        if rest:
            story.append(b.section("Other details", b.table(rest, full)))
            
    if reasons:
        items = [Paragraph(f"• <b>{escape(str(r.get('reason_code', '')))}</b> — "
                           f"{escape(str(r.get('reason_message', '')))}", b.body) for r in reasons]
        story.append(b.section("Ineligibility reasons", *items))

    # ── record footer ─────────────────────────────────────────────────
    record = "  ·  ".join(f"{_label(k)}: {result[k]}" for k in RECORD_FIELDS if result.get(k))
    if record:
        story += [Spacer(1, 6 * mm), b.p(record, b.muted)]

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm,
                            topMargin=18 * mm, bottomMargin=20 * mm,
                            title=title, author="ZedVance Decision Engine", subject=f"Decision: {status}")
    decor = _page_decor(title, generated, font)
    doc.build(story, onFirstPage=decor, onLaterPages=decor)
    pdf_bytes = buf.getvalue()
    logger.info("PDF report generated (%d bytes, status=%s)", len(pdf_bytes), status)
    return pdf_bytes
