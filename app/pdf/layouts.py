"""ReportLab layouts: generic report sections and the printable session score sheet."""
from __future__ import annotations

import io
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape, portrait
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

_styles = getSampleStyleSheet()
TITLE = _styles["Title"]
H2 = _styles["Heading3"]
NORMAL = _styles["Normal"]
SMALL = NORMAL.clone("small", fontSize=7, leading=8.5)
SMALL_BOLD = SMALL.clone("smallb", fontName="Helvetica-Bold")


def _p(v, style=SMALL) -> Paragraph:
    return Paragraph(escape("" if v is None else str(v)).replace("\n", "<br/>"), style)


def _table(columns, rows, avail_width, col_widths=None, row_height=None) -> Table:
    data = [[_p(c, SMALL_BOLD) for c in columns]] + [[_p(v) for v in r] for r in rows]
    if col_widths is None:
        n = max(len(columns), 1)
        col_widths = [avail_width / n] * n
    t = Table(data, colWidths=col_widths, repeatRows=1, rowHeights=[None] + [row_height] * len(rows) if row_height else None)
    t.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#DDE4EE")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2),
    ]))
    return t


def _footer(canvas, doc):
    canvas.saveState()
    canvas.setFont("Helvetica", 7)
    canvas.drawRightString(doc.pagesize[0] - 10 * mm, 6 * mm, f"Page {doc.page}")
    canvas.drawString(10 * mm, 6 * mm, getattr(doc, "footer_text", ""))
    canvas.restoreState()


def report_pdf(rep) -> bytes:
    """rep: app.excel.writer.Report."""
    buf = io.BytesIO()
    size = landscape(A4) if rep.landscape else portrait(A4)
    doc = SimpleDocTemplate(buf, pagesize=size, leftMargin=10 * mm, rightMargin=10 * mm, topMargin=10 * mm,
                            bottomMargin=12 * mm, title=rep.title)
    doc.footer_text = rep.title
    avail = size[0] - 20 * mm
    story = [Paragraph(escape(rep.title), TITLE)]
    for line in rep.subtitle_lines:
        story.append(Paragraph(escape(line), NORMAL))
    story.append(Spacer(1, 4 * mm))
    for s in rep.sections:
        if s.title:
            story.append(Paragraph(escape(s.title), H2))
        widths = None
        if s.widths and len(s.widths) == len(s.columns):
            total = sum(s.widths)
            widths = [avail * w / total for w in s.widths]
        story.append(_table(s.columns, s.rows or [["(no rows)"] + [""] * (len(s.columns) - 1)], avail, widths))
        story.append(Spacer(1, 4 * mm))
    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buf.getvalue()


def session_sheet_pdf(title_lines: list[str], columns: list[str], rows: list[list], widths: list[float],
                      footer: str) -> bytes:
    """Printable score sheet: one row per participant, blank result cells to write in."""
    buf = io.BytesIO()
    size = landscape(A4)
    doc = SimpleDocTemplate(buf, pagesize=size, leftMargin=8 * mm, rightMargin=8 * mm, topMargin=8 * mm,
                            bottomMargin=12 * mm, title=title_lines[0] if title_lines else "Score sheet")
    doc.footer_text = footer
    avail = size[0] - 16 * mm
    total = sum(widths)
    story = [Paragraph(escape(title_lines[0]), TITLE)] if title_lines else []
    for line in title_lines[1:]:
        story.append(Paragraph(escape(line), NORMAL))
    story.append(Spacer(1, 3 * mm))
    story.append(_table(columns, rows, avail, [avail * w / total for w in widths], row_height=9 * mm))
    story.append(Spacer(1, 6 * mm))
    story.append(Paragraph("Coach signature: ____________________ &nbsp;&nbsp;&nbsp; Entered by: ____________________"
                           " &nbsp;&nbsp;&nbsp; Date/time: ______________", NORMAL))
    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buf.getvalue()


__all__ = ["report_pdf", "session_sheet_pdf", "PageBreak"]
