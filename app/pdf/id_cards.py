"""Participant ID cards: A4, 2 x 4 cards per page, with a QR code (ReportLab's built-in QR widget)."""
from __future__ import annotations

import io

from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from app.core.config import get_settings

COLS, ROWS = 2, 4
MARGIN_X, MARGIN_Y = 12 * mm, 12 * mm


def _fit(c: canvas.Canvas, text: str, font: str, size: float, max_w: float) -> str:
    while text and c.stringWidth(text, font, size) > max_w:
        text = text[:-2] + "…" if len(text) > 2 else ""
    return text


def _qr(c: canvas.Canvas, value: str, x: float, y: float, size: float) -> None:
    w = QrCodeWidget(value)
    b = w.getBounds()
    bw, bh = b[2] - b[0], b[3] - b[1]
    d = Drawing(size, size, transform=[size / bw, 0, 0, size / bh, 0, 0])
    d.add(w)
    renderPDF.draw(d, c, x, y)


def render_id_cards(edition, rows) -> bytes:
    """rows: [(enrollment, participant, college, category)]"""
    base = get_settings().APP_BASE_URL.rstrip("/")
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setTitle(f"{edition.name} ID cards")
    page_w, page_h = A4
    card_w = (page_w - 2 * MARGIN_X) / COLS
    card_h = (page_h - 2 * MARGIN_Y) / ROWS
    if not rows:
        c.setFont("Helvetica", 12)
        c.drawString(MARGIN_X, page_h - MARGIN_Y - 12, "No participants match the selected filters.")
    for i, (e, part, college, cat) in enumerate(rows):
        slot = i % (COLS * ROWS)
        if i and slot == 0:
            c.showPage()
        col, row = slot % COLS, slot // COLS
        x = MARGIN_X + col * card_w
        y = page_h - MARGIN_Y - (row + 1) * card_h
        pad = 4 * mm
        c.setLineWidth(0.6)
        c.roundRect(x + 2, y + 2, card_w - 4, card_h - 4, 6)
        c.setFillColorRGB(0.11, 0.25, 0.55)
        c.rect(x + 2, y + card_h - 2 - 11 * mm, card_w - 4, 11 * mm, fill=1, stroke=0)
        c.setFillColorRGB(1, 1, 1)
        c.setFont("Helvetica-Bold", 11)
        c.drawString(x + pad, y + card_h - 9 * mm, _fit(c, edition.name.upper(), "Helvetica-Bold", 11, card_w - 2 * pad))
        c.setFillColorRGB(0, 0, 0)
        qr_size = card_h - 11 * mm - 2 * pad - 4
        text_w = card_w - qr_size - 3 * pad
        ty = y + card_h - 11 * mm - pad - 12
        c.setFont("Helvetica-Bold", 13)
        c.drawString(x + pad, ty, _fit(c, part.full_name, "Helvetica-Bold", 13, text_w))
        c.setFont("Helvetica", 9.5)
        for line in (f"Reg No: {e.registration_no}", cat.name, college.name):
            ty -= 14
            c.drawString(x + pad, ty, _fit(c, line, "Helvetica", 9.5, text_w))
        _qr(c, f"{base}/q/{e.qr_token}", x + card_w - qr_size - pad, y + pad, qr_size)
    c.showPage()
    c.save()
    return buf.getvalue()
