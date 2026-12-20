"""Shared executive-grade ReportLab PDF styling helpers for NetGuard reports."""
from __future__ import annotations

import datetime
import io
from xml.sax.saxutils import escape

from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics.shapes import Drawing, String
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

# NetGuard palette
NAVY = colors.HexColor("#0f172a")
SLATE_900 = colors.HexColor("#1e293b")
SLATE_600 = colors.HexColor("#475569")
SLATE_400 = colors.HexColor("#94a3b8")
SLATE_200 = colors.HexColor("#e2e8f0")
SLATE_100 = colors.HexColor("#f1f5f9")
SLATE_50 = colors.HexColor("#f8fafc")
BRAND_BLUE = colors.HexColor("#2563eb")
GREEN = colors.HexColor("#059669")
AMBER = colors.HexColor("#d97706")
RED = colors.HexColor("#dc2626")

PAGE_SIZE = landscape(letter)
CONTENT_WIDTH = PAGE_SIZE[0] - 1.0 * inch  # 0.5in left & right margins


class _NumberedCanvas(Canvas):
    """Adds subtle page footer with NetGuard branding and Page X of Y."""

    def __init__(self, *args, **kwargs):
        self._report_title = kwargs.pop("report_title", "NetGuard Report")
        self._generated_label = kwargs.pop("generated_label", "")
        super().__init__(*args, **kwargs)
        self._saved_page_states: list[dict] = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_footer(total)
            super().showPage()
        super().save()

    def _draw_footer(self, page_count: int):
        w, _ = PAGE_SIZE
        self.saveState()
        self.setStrokeColor(SLATE_200)
        self.setLineWidth(0.6)
        self.line(0.5 * inch, 0.48 * inch, w - 0.5 * inch, 0.48 * inch)
        self.setFont("Helvetica", 7.5)
        self.setFillColor(SLATE_400)
        self.drawString(0.5 * inch, 0.30 * inch, f"{self._report_title}  ·  Generated {self._generated_label}")
        self.drawRightString(w - 0.5 * inch, 0.30 * inch, f"Page {self._pageNumber} of {page_count}")
        self.restoreState()


def build_styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    return {
        "banner_kicker": ParagraphStyle(
            "BannerKicker", parent=base["Normal"], fontName="Helvetica-Bold",
            fontSize=8, leading=10, textColor=colors.HexColor("#93c5fd"), spaceAfter=3,
        ),
        "banner_title": ParagraphStyle(
            "BannerTitle", parent=base["Title"], fontName="Helvetica-Bold",
            fontSize=20, leading=24, textColor=colors.white, alignment=TA_LEFT, spaceAfter=3,
        ),
        "banner_sub": ParagraphStyle(
            "BannerSub", parent=base["Normal"], fontName="Helvetica",
            fontSize=9, leading=12, textColor=colors.HexColor("#cbd5e1"),
        ),
        "section": ParagraphStyle(
            "SectionHeading", parent=base["Heading2"], fontName="Helvetica-Bold",
            fontSize=11, leading=14, textColor=NAVY, spaceBefore=12, spaceAfter=6,
        ),
        "body": ParagraphStyle(
            "BodySmall", parent=base["Normal"], fontName="Helvetica",
            fontSize=8.5, leading=12, textColor=SLATE_600,
        ),
        "cell": ParagraphStyle(
            "CellText", parent=base["Normal"], fontName="Helvetica",
            fontSize=7.8, leading=10, textColor=SLATE_900,
        ),
        "cell_bold": ParagraphStyle(
            "CellBold", parent=base["Normal"], fontName="Helvetica-Bold",
            fontSize=7.8, leading=10, textColor=NAVY,
        ),
        "cell_header": ParagraphStyle(
            "CellHeader", parent=base["Normal"], fontName="Helvetica-Bold",
            fontSize=7.5, leading=9.5, textColor=colors.white,
        ),
        "kpi_label": ParagraphStyle(
            "KpiLabel", parent=base["Normal"], fontName="Helvetica-Bold",
            fontSize=7, leading=9, textColor=SLATE_600, alignment=TA_LEFT,
        ),
        "kpi_value": ParagraphStyle(
            "KpiValue", parent=base["Normal"], fontName="Helvetica-Bold",
            fontSize=16, leading=20, textColor=NAVY, alignment=TA_LEFT,
        ),
        "kpi_sub": ParagraphStyle(
            "KpiSub", parent=base["Normal"], fontName="Helvetica",
            fontSize=7, leading=9, textColor=SLATE_400, alignment=TA_LEFT,
        ),
        "center_muted": ParagraphStyle(
            "CenterMuted", parent=base["Normal"], fontName="Helvetica",
            fontSize=8, leading=11, textColor=SLATE_400, alignment=TA_CENTER,
        ),
    }


def make_banner(styles: dict[str, ParagraphStyle], *, kicker: str, title: str, subtitle: str, right_label: str) -> Table:
    left_cell = [
        Paragraph(escape(kicker.upper()), styles["banner_kicker"]),
        Paragraph(escape(title), styles["banner_title"]),
        Paragraph(escape(subtitle), styles["banner_sub"]),
    ]
    right_style = ParagraphStyle(
        "BannerRight", parent=styles["banner_sub"], alignment=TA_RIGHT,
        fontName="Helvetica-Bold", fontSize=8.5, textColor=colors.HexColor("#e2e8f0"),
    )
    tbl = Table([[left_cell, Paragraph(escape(right_label), right_style)]], colWidths=[CONTENT_WIDTH * 0.72, CONTENT_WIDTH * 0.28])
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), NAVY),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 16),
        ("RIGHTPADDING", (0, 0), (-1, -1), 16),
        ("TOPPADDING", (0, 0), (-1, -1), 14),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 14),
        ("LINEBELOW", (0, 0), (-1, -1), 3, BRAND_BLUE),
    ]))
    return tbl


def make_kpi_row(styles: dict[str, ParagraphStyle], cards: list[tuple[str, str, str, colors.Color]]) -> Table:
    """cards: list of (label, value, sublabel, accent_color)."""
    n = max(1, len(cards))
    col_w = CONTENT_WIDTH / n
    cells = []
    style_cmds = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BACKGROUND", (0, 0), (-1, -1), SLATE_50),
        ("BOX", (0, 0), (-1, -1), 0.5, SLATE_200),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, SLATE_200),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
    ]
    for idx, (label, value, sub, accent) in enumerate(cards):
        val_style = ParagraphStyle(f"KpiVal{idx}", parent=styles["kpi_value"], textColor=accent)
        cells.append([
            Paragraph(escape(label.upper()), styles["kpi_label"]),
            Spacer(1, 2),
            Paragraph(escape(value), val_style),
            Paragraph(escape(sub), styles["kpi_sub"]),
        ])
        style_cmds.append(("LINEABOVE", (idx, 0), (idx, 0), 2.5, accent))
    tbl = Table([cells], colWidths=[col_w] * n)
    tbl.setStyle(TableStyle(style_cmds))
    return tbl


def make_bar_chart(
    title: str,
    labels: list[str],
    values: list[float],
    *,
    y_max: float = 100.0,
    bar_color: colors.Color = BRAND_BLUE,
    height: float = 145,
) -> Drawing:
    """Renders a clean labeled vertical bar chart inside the PDF."""
    width = CONTENT_WIDTH
    d = Drawing(width, height)
    d.add(String(0, height - 12, title, fontName="Helvetica-Bold", fontSize=9, fillColor=NAVY))

    if not values:
        d.add(String(width / 2, height / 2, "No data in selected window", fontName="Helvetica", fontSize=8, fillColor=SLATE_400, textAnchor="middle"))
        return d

    bc = VerticalBarChart()
    bc.x = 36
    bc.y = 26
    bc.width = width - 52
    bc.height = height - 48
    bc.data = [values]
    bc.strokeColor = None
    bc.valueAxis.valueMin = 0
    bc.valueAxis.valueMax = y_max
    bc.valueAxis.valueStep = max(1, round(y_max / 4))
    bc.valueAxis.labels.fontName = "Helvetica"
    bc.valueAxis.labels.fontSize = 7
    bc.valueAxis.labels.fillColor = SLATE_600
    bc.valueAxis.strokeColor = SLATE_200
    bc.valueAxis.visibleGrid = True
    bc.valueAxis.gridStrokeColor = SLATE_200
    bc.valueAxis.gridStrokeWidth = 0.4
    bc.categoryAxis.categoryNames = [lbl[:16] for lbl in labels]
    bc.categoryAxis.labels.fontName = "Helvetica"
    bc.categoryAxis.labels.fontSize = 6.5
    bc.categoryAxis.labels.fillColor = SLATE_600
    bc.categoryAxis.strokeColor = SLATE_200
    if len(labels) > 8:
        bc.categoryAxis.labels.angle = 25
        bc.categoryAxis.labels.boxAnchor = "ne"
    bc.bars[0].fillColor = bar_color
    bc.bars[0].strokeColor = None
    bc.barWidth = min(28, max(6, (bc.width / max(1, len(labels))) * 0.55))
    d.add(bc)
    return d


def build_styled_table(
    styles: dict[str, ParagraphStyle],
    headers: list[str],
    rows: list[list[Paragraph | str]],
    col_widths: list[float] | None = None,
    extra_styles: list[tuple] | None = None,
) -> Table:
    data = [[Paragraph(escape(h), styles["cell_header"]) for h in headers]]
    for r in rows:
        data.append([c if isinstance(c, Paragraph) else Paragraph(escape(str(c)), styles["cell"]) for c in r])
    tbl = Table(data, colWidths=col_widths, repeatRows=1)
    cmds: list[tuple] = [
        ("BACKGROUND", (0, 0), (-1, 0), SLATE_900),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, SLATE_50]),
        ("LINEBELOW", (0, 0), (-1, 0), 1.2, BRAND_BLUE),
        ("LINEBELOW", (0, 1), (-1, -1), 0.35, SLATE_200),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]
    if extra_styles:
        cmds.extend(extra_styles)
    tbl.setStyle(TableStyle(cmds))
    return tbl


def build_pdf_bytes(
    story: list,
    *,
    report_title: str,
    generated_at: datetime.datetime,
) -> bytes:
    buf = io.BytesIO()
    gen_label = generated_at.strftime("%Y-%m-%d %H:%M UTC")
    doc = SimpleDocTemplate(
        buf,
        pagesize=PAGE_SIZE,
        leftMargin=0.5 * inch,
        rightMargin=0.5 * inch,
        topMargin=0.45 * inch,
        bottomMargin=0.65 * inch,
        title=report_title,
        author="NetGuard",
    )

    def _canvas_maker(*args, **kwargs):
        return _NumberedCanvas(*args, report_title=report_title, generated_label=gen_label, **kwargs)

    doc.build(story, canvasmaker=_canvas_maker)
    return buf.getvalue()
