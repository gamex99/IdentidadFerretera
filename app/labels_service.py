"""
Generador de etiquetas con código de barras (A4 y rollo térmico 58/80 mm)
usando python-barcode + Pillow + fpdf2.
"""
import io
from typing import Any, Dict, List

import barcode
from barcode.writer import ImageWriter
from fpdf import FPDF

from app.money import fmt_ars
from app.pdf_service import _safe


def _barcode_png_bytes(code_value: str) -> io.BytesIO:
    clean = "".join(ch for ch in (code_value or "000001") if ch.isalnum() or ch in "-_.")
    if not clean:
        clean = "000001"
    cls = barcode.get_barcode_class("code128")
    writer = ImageWriter()
    buf = io.BytesIO()
    bc = cls(clean, writer=writer)
    bc.write(buf, options={
        "module_width": 0.25,
        "module_height": 10.0,
        "font_size": 7,
        "text_distance": 2.5,
        "quiet_zone": 2.0,
    })
    buf.seek(0)
    return buf


def generate_labels_pdf(
    items: List[Dict[str, Any]],
    formato: str = "a4",
    lista: int = 1,
) -> bytes:
    """
    items: list of {producto dict, copias: int}
    formato: 'a4' (3x7 grid), '80mm', or '58mm'
    """
    expanded: List[Dict[str, Any]] = []
    for entry in items:
        prod = entry["producto"]
        copias = max(1, min(int(entry.get("copias", 1)), 100))
        for _ in range(copias):
            expanded.append(prod)
    if not expanded:
        expanded = []

    price_key = f"precio_l{lista}" if lista in (1, 2, 3) else "precio_l1"

    if formato in ("58mm", "80mm"):
        width = 58 if formato == "58mm" else 80
        height = 36
        pdf = FPDF(orientation="P", unit="mm", format=(width, height))
        pdf.set_auto_page_break(auto=False)
        for prod in expanded:
            pdf.add_page()
            pdf.set_xy(3, 2)
            pdf.set_font("Helvetica", "B", 8)
            pdf.multi_cell(width - 6, 3.6, _safe(prod["nombre"])[:42], align="C")
            pdf.set_xy(3, 10)
            pdf.set_font("Helvetica", "B", 11)
            pdf.cell(width - 6, 5.5, _safe(fmt_ars(prod.get(price_key, prod.get("precio_l1", 0)))), align="C")
            bc_val = prod.get("codigo_barras") or prod.get("codigo") or str(prod["id"])
            img = _barcode_png_bytes(bc_val)
            pdf.image(img, x=4, y=16.5, w=width - 8, h=15)
            pdf.set_xy(3, 32)
            pdf.set_font("Helvetica", "", 6.5)
            pdf.cell(width - 6, 3, _safe(f"SKU: {prod['codigo']}  {prod.get('ubicacion_codigo') or ''}"), align="C")
        return bytes(pdf.output())

    # Default A4 3x7 labels (63 x 38 mm)
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=False)
    cols = 3
    rows = 7
    cell_w = 63.0
    cell_h = 38.0
    margin_x = 10.5
    margin_y = 14.0

    for idx, prod in enumerate(expanded):
        pos = idx % (cols * rows)
        if pos == 0:
            pdf.add_page()
        r = pos // cols
        c = pos % cols
        x = margin_x + c * cell_w
        y = margin_y + r * cell_h

        pdf.set_draw_color(203, 213, 225)
        pdf.rect(x, y, cell_w - 2, cell_h - 2)
        pdf.set_xy(x + 2, y + 1.5)
        pdf.set_font("Helvetica", "B", 7.5)
        pdf.multi_cell(cell_w - 6, 3.3, _safe(prod["nombre"])[:40], align="C")

        pdf.set_xy(x + 2, y + 9.5)
        pdf.set_font("Helvetica", "B", 11)
        pdf.cell(cell_w - 6, 5, _safe(fmt_ars(prod.get(price_key, prod.get("precio_l1", 0)))), align="C")

        bc_val = prod.get("codigo_barras") or prod.get("codigo") or str(prod["id"])
        img = _barcode_png_bytes(bc_val)
        pdf.image(img, x=x + 5, y=y + 15.5, w=cell_w - 12, h=15.5)

        pdf.set_xy(x + 2, y + 32)
        pdf.set_font("Helvetica", "", 6.5)
        pdf.cell(cell_w - 6, 3, _safe(f"{prod['codigo']}  |  Ubic: {prod.get('ubicacion_codigo') or '-'}"), align="C")

    return bytes(pdf.output())
