"""
Generación de PDFs comerciales (A4 estilo ARCA Comprobantes en Línea + 80 mm térmico)
usando fpdf2 + qrcode.
Incluye:
- Factura / NC / ND / Presupuesto / Remito X en A4 oficial ARCA (ORIGINAL + DUPLICADO opcional)
- Ticket 80 mm térmico (con Ley 27.743 IVA Contenido en Factura B)
- Recibo de Cobranza, Orden de Pago, Cierre Z
- Acta de Toma de Inventario Físico (A4)
"""
import base64
import io
import json
from pathlib import Path
from typing import Any, Dict, List

import qrcode
from fpdf import FPDF

from app.config import UPLOADS_DIR
from app.money import D, fmt_ars, fmt_qty, q2


def _safe(text: Any) -> str:
    if text is None:
        return ""
    s = str(text)
    replacements = {
        "\u2014": "-",
        "\u2013": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2022": "*",
        "\u2026": "...",
        "\u00a0": " ",
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    return s.encode("latin-1", "replace").decode("latin-1")


def _make_qr_bytes(payload_str: str) -> io.BytesIO:
    qr = qrcode.QRCode(version=1, box_size=4, border=1)
    qr.add_data(payload_str)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def _doc_title(tipo: str) -> str:
    m = {
        "A": "FACTURA",
        "B": "FACTURA",
        "C": "FACTURA",
        "X": "COMPROBANTE INTERNO",
        "PRESUP": "PRESUPUESTO",
        "REMITO": "REMITO",
        "NC": "NOTA DE CREDITO",
        "ND": "NOTA DE DEBITO",
    }
    return m.get((tipo or "X").upper(), f"COMPROBANTE {tipo}")


def _doc_letter_and_cod(tipo: str, cliente_cond_iva: str = "CF") -> tuple:
    t = (tipo or "X").upper()
    if t == "A":
        return "A", "COD. 001"
    if t == "B":
        return "B", "COD. 006"
    if t == "C":
        return "C", "COD. 011"
    if t == "NC":
        return ("A", "COD. 003") if cliente_cond_iva == "RI" else ("B", "COD. 008")
    if t == "ND":
        return ("A", "COD. 002") if cliente_cond_iva == "RI" else ("B", "COD. 007")
    if t == "PRESUP":
        return "P", "NO FISCAL"
    if t == "REMITO":
        return "R", "COD. 091"
    return "X", "INTERNO"


def _cond_iva_label(code: str) -> str:
    m = {
        "RI": "IVA Responsable Inscripto",
        "CF": "Consumidor Final",
        "MT": "Responsable Monotributo",
        "EX": "IVA Sujeto Exento",
        "NR": "Sujeto No Categorizado",
    }
    return m.get((code or "CF").upper(), code or "Consumidor Final")


def _cond_venta_label(pagos: List[Dict[str, Any]], tipo: str) -> str:
    if tipo == "PRESUP":
        return "Presupuesto"
    if tipo == "REMITO":
        return "Remito de Entrega"
    if not pagos:
        return "Contado"
    medios = sorted({(p.get("medio") or "").upper() for p in pagos})
    if len(medios) == 1:
        m = medios[0]
        if m == "CTA_CTE":
            return "Cuenta Corriente"
        if m == "EFECTIVO":
            return "Contado / Efectivo"
        return m.replace("_", " ").title()
    return "Mixto (" + ", ".join(m.replace("_", " ") for m in medios[:3]) + ")"


def _concepto_arca_label(concepto: Any) -> str:
    c = int(concepto or 1)
    if c == 2:
        return "Servicios"
    if c == 3:
        return "Productos y Servicios"
    return "Productos"


def _resolve_logo_path(cfg: Dict[str, str]) -> Path:
    logo_url = cfg.get("logo_url", "")
    if logo_url and "/uploads/" in logo_url:
        fname = logo_url.split("/uploads/")[-1].strip("/")
        if not fname or "/" in fname or "\\" in fname or ".." in fname:
            return Path("")
        ext = Path(fname).suffix.lower()
        if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
            return Path("")
        try:
            p = (UPLOADS_DIR / fname).resolve()
            if p.parent == UPLOADS_DIR.resolve() and p.exists() and p.is_file():
                return p
        except Exception:
            return Path("")
    return Path("")


def _build_arca_qr_url(venta: Dict[str, Any], cfg: Dict[str, str], cod_arca: str) -> str:
    """Construye URL oficial de QR ARCA/AFIP (RG 4892) cuando hay CAE, o JSON interno."""
    cuit_digits = "".join(ch for ch in str(cfg.get("cuit") or "") if ch.isdigit())
    rec_digits = "".join(ch for ch in str(venta.get("cliente_cuit") or "") if ch.isdigit())
    if len(rec_digits) == 11:
        tipo_doc, nro_doc = 80, int(rec_digits)
    elif len(rec_digits) in (7, 8) and int(rec_digits) > 0:
        tipo_doc, nro_doc = 96, int(rec_digits)
    else:
        tipo_doc, nro_doc = 99, 0
    cae_digits = "".join(ch for ch in str(venta.get("cae") or "") if ch.isdigit())
    qr_obj = {
        "ver": 1,
        "fecha": str(venta.get("fecha") or "")[:10],
        "cuit": int(cuit_digits) if len(cuit_digits) == 11 else 0,
        "ptoVta": int(venta.get("pto_vta") or 1),
        "tipoCmp": int(cod_arca) if str(cod_arca).isdigit() else 0,
        "nroCmp": int(venta.get("nro_cbte") or 1),
        "importe": float(q2(venta.get("total"))),
        "moneda": "PES",
        "ctz": 1,
        "tipoDocRec": tipo_doc,
        "nroDocRec": nro_doc,
        "tipoCodAut": "E",
        "codAut": int(cae_digits) if cae_digits else 0,
    }
    raw_json = json.dumps(qr_obj, separators=(",", ":"))
    if cae_digits:
        b64 = base64.b64encode(raw_json.encode("utf-8")).decode("ascii")
        return f"https://www.afip.gob.ar/fe/qr/?p={b64}"
    return raw_json


def _is_homologacion_doc(venta: Dict[str, Any], cfg: Dict[str, str]) -> bool:
    est = str(venta.get("arca_estado") or "").lower()
    modo = str(cfg.get("arca_modo") or "").lower()
    return est.startswith("homologacion") or (modo == "homologacion" and venta.get("tipo") in ("A", "B", "C", "NC", "ND"))


def generate_venta_pdf_80mm(
    venta: Dict[str, Any],
    items: List[Dict[str, Any]],
    pagos: List[Dict[str, Any]],
    cfg: Dict[str, str],
) -> bytes:
    extra_h = sum(max(0, (len(str(it.get("descripcion") or "")) // 34) * 3.5) for it in items)
    est_h = 132 + len(items) * 11 + extra_h + len(pagos) * 5 + (18 if venta["tipo"] == "B" else 0) + 34
    pdf = FPDF(orientation="P", unit="mm", format=(80, max(165, est_h)))
    pdf.set_auto_page_break(auto=True, margin=4)
    pdf.set_margins(4, 4, 4)
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 11)
    pdf.multi_cell(72, 5, _safe(cfg.get("nombre_fantasia") or cfg.get("razon_social") or "Ferretería"), align="C")
    pdf.set_font("Helvetica", "", 7.5)
    pdf.multi_cell(72, 3.8, _safe(cfg.get("razon_social", "")), align="C")
    pdf.cell(72, 3.5, _safe(f"CUIT: {cfg.get('cuit', '')} - {_cond_iva_label(cfg.get('condicion_iva_emisor', 'RI'))}"), ln=1, align="C")
    if cfg.get("domicilio_comercial"):
        pdf.multi_cell(72, 3.5, _safe(cfg.get("domicilio_comercial")), align="C")
    if cfg.get("telefono"):
        pdf.cell(72, 3.5, _safe(f"Tel: {cfg.get('telefono')}"), ln=1, align="C")

    pdf.ln(1)
    pdf.line(4, pdf.get_y(), 76, pdf.get_y())
    pdf.ln(1.5)

    letter, cod_arca = _doc_letter_and_cod(venta["tipo"], venta.get("cliente_cond_iva", "CF"))
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(72, 5, _safe(f"{_doc_title(venta['tipo'])} {letter} ({cod_arca})"), ln=1, align="C")
    if venta["tipo"] in ("REMITO", "X", "PRESUP"):
        pdf.set_font("Helvetica", "B", 7.5)
        pdf.cell(72, 4, _safe("DOCUMENTO NO VALIDO COMO FACTURA"), ln=1, align="C")
    elif _is_homologacion_doc(venta, cfg):
        pdf.set_font("Helvetica", "B", 7)
        pdf.multi_cell(72, 3.5, _safe("AMBIENTE DE HOMOLOGACION - SIN VALIDEZ FISCAL"), align="C")
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(72, 4.5, _safe(f"Nro: {venta['numero_completo']}"), ln=1, align="C")
    pdf.set_font("Helvetica", "", 7.5)
    pdf.cell(72, 3.8, _safe(f"Fecha: {venta['fecha']}"), ln=1, align="C")
    if int(venta.get("concepto_arca") or 1) in (2, 3):
        pdf.cell(72, 3.5, _safe(f"Concepto: {_concepto_arca_label(venta.get('concepto_arca'))}"), ln=1, align="C")

    pdf.ln(1)
    pdf.line(4, pdf.get_y(), 76, pdf.get_y())
    pdf.ln(1)

    pdf.set_font("Helvetica", "B", 7.5)
    pdf.multi_cell(72, 3.8, _safe(f"Cliente: {venta['cliente_nombre']}"))
    pdf.set_font("Helvetica", "", 7.5)
    pdf.cell(72, 3.5, _safe(f"CUIT/DNI: {venta.get('cliente_cuit') or '-'}  |  IVA: {venta.get('cliente_cond_iva', 'CF')}"), ln=1)
    if venta.get("vendedor_nombre"):
        pdf.cell(72, 3.5, _safe(f"Vendedor: {venta['vendedor_nombre']}"), ln=1)

    pdf.ln(1)
    pdf.line(4, pdf.get_y(), 76, pdf.get_y())
    pdf.ln(1)

    pdf.set_font("Helvetica", "B", 7)
    pdf.cell(38, 4, "Descripcion", border=0)
    pdf.cell(14, 4, "Cant", align="R")
    pdf.cell(20, 4, "Subtotal", align="R", ln=1)
    pdf.set_font("Helvetica", "", 7)
    for it in items:
        desc = _safe(it["descripcion"])
        pdf.multi_cell(72, 3.5, desc)
        qty_s = f"{fmt_qty(it['cantidad'])} {it.get('unidad','U')} x {fmt_ars(it['precio_unitario'])}"
        if D(it.get("desc_pct", 0)) > 0:
            qty_s += f" (-{q2(it['desc_pct'])}%)"
        pdf.cell(48, 3.5, _safe(qty_s))
        pdf.cell(24, 3.5, _safe(fmt_ars(it["subtotal_total"])), align="R", ln=1)

    pdf.ln(1)
    pdf.line(4, pdf.get_y(), 76, pdf.get_y())
    pdf.ln(1.5)

    pdf.set_font("Helvetica", "", 7.5)
    if D(venta.get("desc_global_monto", 0)) > 0:
        pdf.cell(44, 4, _safe(f"Descuento ({venta.get('desc_global_pct')}%):"))
        pdf.cell(28, 4, _safe(f"-{fmt_ars(venta['desc_global_monto'])}"), align="R", ln=1)
    if D(venta.get("recargo_financiero", 0)) > 0:
        pdf.cell(44, 4, "Recargo financiero:")
        pdf.cell(28, 4, _safe(fmt_ars(venta["recargo_financiero"])), align="R", ln=1)
    if venta["tipo"] == "A":
        pdf.cell(44, 4, "Neto Gravado:")
        pdf.cell(28, 4, _safe(fmt_ars(venta["neto"])), align="R", ln=1)
        pdf.cell(44, 4, "IVA:")
        pdf.cell(28, 4, _safe(fmt_ars(venta["iva"])), align="R", ln=1)
    if D(venta.get("percepcion_iibb", 0)) > 0:
        pdf.cell(44, 4, "Percepcion IIBB:")
        pdf.cell(28, 4, _safe(fmt_ars(venta["percepcion_iibb"])), align="R", ln=1)

    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(34, 6, "TOTAL:")
    pdf.cell(38, 6, _safe(fmt_ars(venta["total"])), align="R", ln=1)

    if venta["tipo"] == "B" and D(venta.get("iva_contenido", 0)) > 0:
        pdf.ln(1)
        pdf.set_font("Helvetica", "B", 6.8)
        pdf.multi_cell(72, 3.3, _safe("Regimen de Transparencia Fiscal al Consumidor (Ley 27.743)"))
        pdf.set_font("Helvetica", "", 7)
        pdf.cell(46, 3.5, "IVA Contenido:")
        pdf.cell(26, 3.5, _safe(fmt_ars(venta["iva_contenido"])), align="R", ln=1)

    if pagos:
        pdf.ln(1)
        pdf.set_font("Helvetica", "B", 7.5)
        pdf.cell(72, 3.8, "Medios de Pago:", ln=1)
        pdf.set_font("Helvetica", "", 7)
        for p in pagos:
            tot_p = q2(D(p["monto"]) + D(p.get("recargo_monto", 0)))
            pdf.cell(44, 3.5, _safe(f"- {p['medio'].upper()}"))
            pdf.cell(28, 3.5, _safe(fmt_ars(tot_p)), align="R", ln=1)

    pdf.ln(1.5)
    pdf.set_font("Helvetica", "B", 6.8)
    if _is_homologacion_doc(venta, cfg):
        pdf.multi_cell(72, 3.4, _safe("AMBIENTE DE HOMOLOGACION - SIN VALIDEZ FISCAL"), align="C")
    pdf.set_font("Helvetica", "", 6.8)
    if venta.get("cae"):
        pdf.cell(72, 3.5, _safe(f"CAE: {venta['cae']}  |  Vto: {venta.get('cae_vto', '')}"), ln=1, align="C")
    else:
        pdf.cell(72, 3.5, _safe(f"Modo fiscal: {venta.get('arca_estado', 'interno').upper()}"), ln=1, align="C")

    qr_data = _build_arca_qr_url(venta, cfg, cod_arca)
    pdf.ln(1.5)
    pdf.image(_make_qr_bytes(qr_data), x=28, w=24)
    pdf.ln(2)

    if cfg.get("pie_comprobante"):
        pdf.set_font("Helvetica", "I", 6.8)
        pdf.multi_cell(72, 3.2, _safe(cfg["pie_comprobante"]), align="C")

    return bytes(pdf.output())


def _render_arca_a4_copy(
    pdf: FPDF,
    copia_label: str,
    venta: Dict[str, Any],
    items: List[Dict[str, Any]],
    pagos: List[Dict[str, Any]],
    cfg: Dict[str, str],
) -> None:
    pdf.add_page()
    pdf.set_draw_color(20, 24, 31)
    pdf.set_text_color(15, 23, 42)
    pdf.set_line_width(0.28)

    # 1. Banda superior: ORIGINAL / DUPLICADO
    pdf.set_xy(10, 10)
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(190, 7.5, _safe(copia_label), border=1, align="C", ln=1)

    # 2. Encabezado dividido en 2 columnas + recuadro central Letra/Cod ARCA
    hdr_y = 17.5
    hdr_h = 41.0
    pdf.rect(10, hdr_y, 190, hdr_h)

    letter, cod_arca = _doc_letter_and_cod(venta["tipo"], venta.get("cliente_cond_iva", "CF"))
    # Central letter box (width 18, height 17)
    box_w = 18.0
    box_h = 17.5
    box_x = 105.0 - box_w / 2.0
    pdf.set_fill_color(248, 250, 252)
    pdf.rect(box_x, hdr_y, box_w, box_h, style="DF")
    pdf.set_xy(box_x, hdr_y + 1.5)
    pdf.set_font("Helvetica", "B", 20)
    pdf.cell(box_w, 10, _safe(letter), align="C", ln=1)
    pdf.set_x(box_x)
    pdf.set_font("Helvetica", "B", 6.5)
    pdf.cell(box_w, 4.5, _safe(cod_arca), align="C")
    # Vertical center line below letter box
    pdf.line(105.0, hdr_y + box_h, 105.0, hdr_y + hdr_h)

    # Left column: Emisor
    logo_path = _resolve_logo_path(cfg)
    left_txt_x = 13.0
    if str(logo_path) and logo_path.exists():
        try:
            pdf.image(str(logo_path), x=13, y=hdr_y + 2.5, h=14)
            left_txt_x = 32.0
        except Exception:
            pass
    pdf.set_xy(left_txt_x, hdr_y + 3)
    pdf.set_font("Helvetica", "B", 12)
    pdf.multi_cell(94 - left_txt_x, 5.2, _safe(cfg.get("nombre_fantasia") or cfg.get("razon_social") or "Ferretería"))

    pdf.set_xy(13, hdr_y + 20)
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(22, 4.5, "Razon Social:")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(68, 4.5, _safe(cfg.get("razon_social", ""))[:44], ln=1)

    pdf.set_x(13)
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(30, 4.5, "Domicilio Comercial:")
    pdf.set_font("Helvetica", "", 8)
    dom_full = f"{cfg.get('domicilio_comercial', '')} - {cfg.get('localidad', '')}".strip(" -")
    pdf.cell(60, 4.5, _safe(dom_full)[:38], ln=1)

    pdf.set_x(13)
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(34, 4.5, "Condicion frente al IVA:")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(56, 4.5, _safe(_cond_iva_label(cfg.get("condicion_iva_emisor", "RI"))), ln=1)

    if cfg.get("telefono"):
        pdf.set_x(13)
        pdf.set_font("Helvetica", "", 7.5)
        pdf.cell(88, 4, _safe(f"Tel: {cfg.get('telefono')}  |  {cfg.get('email', '')}"), ln=1)

    # Right column: Comprobante
    rx = 117.0
    pdf.set_xy(rx, hdr_y + 3)
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(80, 6.5, _safe(_doc_title(venta["tipo"])), ln=1)

    pto_vta_str = f"{int(venta.get('pto_vta') or 1):05d}"
    nro_str = f"{int(venta.get('nro_cbte') or 0):08d}"
    pdf.set_xy(rx, hdr_y + 11.5)
    pdf.set_font("Helvetica", "B", 8.5)
    pdf.cell(27, 4.5, "Punto de Venta:")
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(16, 4.5, pto_vta_str)
    pdf.set_font("Helvetica", "B", 8.5)
    pdf.cell(18, 4.5, "Comp. Nro:")
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(20, 4.5, nro_str, ln=1)

    pdf.set_x(rx)
    pdf.set_font("Helvetica", "B", 8.5)
    pdf.cell(29, 4.5, "Fecha de Emision:")
    pdf.set_font("Helvetica", "", 8.5)
    f_raw = str(venta.get("fecha", ""))[:10]
    f_fmt = f"{f_raw[8:10]}/{f_raw[5:7]}/{f_raw[0:4]}" if len(f_raw) == 10 else f_raw
    pdf.cell(50, 4.5, _safe(f_fmt), ln=1)

    pdf.set_xy(rx, hdr_y + 23)
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(14, 4.3, "CUIT:")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(64, 4.3, _safe(cfg.get("cuit", "")), ln=1)
    pdf.set_x(rx)
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(26, 4.3, "Ingresos Brutos:")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(52, 4.3, _safe(cfg.get("ingresos_brutos", "-")), ln=1)
    pdf.set_x(rx)
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(40, 4.3, "Fecha de Inicio de Actividades:")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(38, 4.3, _safe(cfg.get("inicio_actividades", "-")), ln=1)

    cur_y = hdr_y + hdr_h
    if venta["tipo"] in ("REMITO", "X", "PRESUP"):
        pdf.set_xy(10, cur_y + 1)
        pdf.set_fill_color(254, 243, 199)
        pdf.set_font("Helvetica", "B", 8.5)
        pdf.cell(190, 5.5, "DOCUMENTO NO VALIDO COMO FACTURA", border=1, align="C", fill=True, ln=1)
        cur_y += 7.5
    elif _is_homologacion_doc(venta, cfg):
        pdf.set_xy(10, cur_y + 1)
        pdf.set_fill_color(254, 243, 199)
        pdf.set_font("Helvetica", "B", 8.5)
        pdf.cell(190, 5.5, "AMBIENTE DE HOMOLOGACION - SIN VALIDEZ FISCAL", border=1, align="C", fill=True, ln=1)
        cur_y += 7.5
    else:
        cur_y += 1.5

    # 3. Bloque de Receptor (recuadro completo estilo ARCA)
    rec_h = 22.0
    pdf.rect(10, cur_y, 190, rec_h)
    pdf.set_xy(13, cur_y + 2)
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(18, 4.5, "CUIT / DNI:")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(42, 4.5, _safe(venta.get("cliente_cuit") or "-"))
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(44, 4.5, "Apellido y Nombre / Razon Social:")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(80, 4.5, _safe(venta["cliente_nombre"])[:42], ln=1)

    pdf.set_x(13)
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(35, 4.5, "Condicion frente al IVA:")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(55, 4.5, _safe(_cond_iva_label(venta.get("cliente_cond_iva", "CF"))))
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(18, 4.5, "Domicilio:")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(76, 4.5, _safe(venta.get("cliente_domicilio") or venta.get("transporte") or "-")[:40], ln=1)

    pdf.set_x(13)
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(30, 4.5, "Condicion de venta:")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(60, 4.5, _safe(_cond_venta_label(pagos, venta["tipo"])))
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(22, 4.5, "Vencimiento:")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(72, 4.5, _safe(venta.get("fecha_vto") or "-"), ln=1)

    pdf.set_x(13)
    pdf.set_font("Helvetica", "B", 7.8)
    pdf.cell(18, 4.3, "Concepto:")
    pdf.set_font("Helvetica", "", 7.8)
    pdf.cell(44, 4.3, _safe(_concepto_arca_label(venta.get("concepto_arca"))))
    pdf.set_font("Helvetica", "B", 7.8)
    pdf.cell(17, 4.3, "Vendedor:")
    pdf.set_font("Helvetica", "", 7.8)
    pdf.cell(35, 4.3, _safe(venta.get("vendedor_nombre") or "-")[:20])
    pdf.set_font("Helvetica", "B", 7.8)
    pdf.cell(19, 4.3, "Transporte:")
    pdf.set_font("Helvetica", "", 7.8)
    pdf.cell(51, 4.3, _safe(venta.get("transporte") or "-")[:28], ln=1)

    pdf.set_y(cur_y + rec_h + 2.5)

    # 4. Grilla de Items estilo ARCA (con salto de linea limpio para descripciones editadas largas)
    pdf.set_fill_color(226, 232, 240)
    pdf.set_font("Helvetica", "B", 7.8)
    cols = [
        ("Codigo", 22, "L"),
        ("Producto / Servicio", 72, "L"),
        ("Cantidad", 17, "R"),
        ("U. Med.", 13, "C"),
        ("Precio Unit.", 23, "R"),
        ("% Bonif", 13, "R"),
        ("IVA", 10, "R"),
        ("Subtotal", 20, "R"),
    ]
    for title, w, align in cols:
        pdf.cell(w, 6.5, title, border=1, align=align, fill=True)
    pdf.ln()

    pdf.set_font("Helvetica", "", 7.8)
    line_h = 4.6
    for it in items:
        desc_safe = _safe(it["descripcion"])
        # Wrap description cleanly inside 72mm column using split_only
        wrapped_lines = pdf.multi_cell(72, line_h, desc_safe, split_only=True) or [desc_safe[:42]]
        row_h = max(5.6, len(wrapped_lines) * line_h + 1.0)
        if pdf.get_y() + row_h > 250:
            pdf.line(10, pdf.get_y(), 200, pdf.get_y())
            pdf.add_page()
        y0 = pdf.get_y()
        x0 = 10.0

        # Draw cell borders cleanly for the full row height
        widths = [22, 72, 17, 13, 23, 13, 10, 20]
        cx = x0
        for w in widths:
            pdf.rect(cx, y0, w, row_h)
            cx += w

        pdf.set_xy(x0 + 0.5, y0 + 0.6)
        pdf.cell(21, line_h, _safe(it.get("codigo", ""))[:13], align="L")

        pdf.set_xy(x0 + 22.5, y0 + 0.6)
        pdf.multi_cell(71, line_h, desc_safe, align="L")

        pdf.set_xy(x0 + 94, y0 + 0.6)
        pdf.cell(17, line_h, _safe(fmt_qty(it["cantidad"])), align="R")
        pdf.cell(13, line_h, _safe(it.get("unidad", "U")), align="C")
        pdf.cell(23, line_h, _safe(fmt_ars(it["precio_unitario"])), align="R")
        pdf.cell(13, line_h, _safe(f"{q2(it.get('desc_pct', 0))}%"), align="R")
        pdf.cell(10, line_h, _safe(f"{q2(it.get('iva_alicuota', 21))}"), align="R")
        pdf.cell(20, line_h, _safe(fmt_ars(it["subtotal_total"])), align="R")
        pdf.set_y(y0 + row_h)

    # Fill vertical lines cleanly down to totals box if short list
    cur_grid_y = pdf.get_y()
    target_tot_y = max(cur_grid_y + 4, 200.0)
    if target_tot_y <= 212.0:
        pdf.line(10, cur_grid_y, 200, cur_grid_y)
        pdf.set_y(target_tot_y)
    else:
        pdf.line(10, cur_grid_y, 200, cur_grid_y)
        pdf.ln(3)

    # 5. Bloque de Totales + Ley 27.743 IVA Contenido
    ty = pdf.get_y()
    if ty > 235:
        pdf.add_page()
        ty = 20
    pdf.rect(10, ty, 190, 34)

    # Left side inside totals box: Ley 27.743 + Medios de pago
    pdf.set_xy(13, ty + 2.5)
    if venta["tipo"] == "B" and D(venta.get("iva_contenido", 0)) > 0:
        pdf.set_font("Helvetica", "B", 7.5)
        pdf.cell(104, 4, "Regimen de Transparencia Fiscal al Consumidor (Ley 27.743)", ln=1)
        pdf.set_x(13)
        pdf.set_font("Helvetica", "", 7.5)
        pdf.cell(104, 4, _safe(f"IVA Contenido: {fmt_ars(venta['iva_contenido'])}   |   Otros Imp. Nac. Ind.: $ 0,00"), ln=1)
        pdf.ln(1)

    if pagos:
        pdf.set_x(13)
        pdf.set_font("Helvetica", "B", 7.5)
        pdf.cell(104, 4, "Detalle de Pagos:", ln=1)
        pdf.set_font("Helvetica", "", 7.5)
        for p in pagos[:4]:
            tot_p = q2(D(p["monto"]) + D(p.get("recargo_monto", 0)))
            pdf.set_x(13)
            pdf.cell(104, 3.8, _safe(f"- {p['medio'].upper()}: {fmt_ars(tot_p)}"), ln=1)

    # Right side: ARCA totals breakdown
    pdf.set_xy(120, ty + 2.5)
    pdf.set_font("Helvetica", "", 8.2)
    rows_tot = [("Subtotal:", fmt_ars(venta["subtotal"]))]
    if D(venta.get("desc_global_monto", 0)) > 0:
        rows_tot.append((f"Bonif. Global ({venta.get('desc_global_pct')}%):", f"-{fmt_ars(venta['desc_global_monto'])}"))
    if D(venta.get("recargo_financiero", 0)) > 0:
        rows_tot.append(("Recargo Financiero:", fmt_ars(venta["recargo_financiero"])))
    if venta["tipo"] == "A":
        rows_tot.append(("Importe Neto Gravado:", fmt_ars(venta["neto"])))
        rows_tot.append(("IVA:", fmt_ars(venta["iva"])))
    if D(venta.get("percepcion_iibb", 0)) > 0:
        rows_tot.append(("Importe Otros Tributos (IIBB):", fmt_ars(venta["percepcion_iibb"])))

    for lbl, val in rows_tot:
        pdf.set_x(120)
        pdf.cell(48, 4.4, _safe(lbl), align="R")
        pdf.cell(29, 4.4, _safe(val), align="R", ln=1)

    pdf.set_xy(120, ty + 24.5)
    pdf.set_font("Helvetica", "B", 10.5)
    pdf.cell(48, 7, "Importe Total:", align="R")
    pdf.cell(29, 7, _safe(fmt_ars(venta["total"])), align="R")

    # 6. Pie ARCA: QR oficial + CAE + Fecha Vto CAE + leyenda Homologación si aplica
    fy = ty + 37
    qr_data = _build_arca_qr_url(venta, cfg, cod_arca)
    pdf.image(_make_qr_bytes(qr_data), x=12, y=fy, w=25)
    pdf.set_xy(40, fy + 2)
    pdf.set_font("Helvetica", "B", 9.5)
    is_homo = _is_homologacion_doc(venta, cfg)
    hdr_auth = "Comprobante Autorizado (HOMOLOGACION)" if (venta.get("cae") and is_homo) else ("Comprobante Autorizado" if venta.get("cae") else _safe(f"Modo: {venta.get('arca_estado','interno').upper()}"))
    pdf.cell(75, 5, hdr_auth)
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(40, 5, "CAE Nro:", align="R")
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(42, 5, _safe(venta.get("cae") or "SIN CAE (INTERNO)"), ln=1)

    pdf.set_x(40)
    pdf.set_font("Helvetica", "I", 7.2)
    pdf.cell(75, 4.5, _safe("AMBIENTE DE HOMOLOGACION - SIN VALIDEZ FISCAL" if is_homo else cfg.get("pie_comprobante", ""))[:58])
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(40, 4.5, "Fecha de Vto. de CAE:", align="R")
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(42, 4.5, _safe(venta.get("cae_vto") or "-"), ln=1)


def generate_venta_pdf_a4(
    venta: Dict[str, Any],
    items: List[Dict[str, Any]],
    pagos: List[Dict[str, Any]],
    cfg: Dict[str, str],
) -> bytes:
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.set_margins(10, 10, 10)
    _render_arca_a4_copy(pdf, "ORIGINAL", venta, items, pagos, cfg)
    if cfg.get("pdf_duplicado") == "1":
        _render_arca_a4_copy(pdf, "DUPLICADO", venta, items, pagos, cfg)
    return bytes(pdf.output())


def generate_recibo_pdf(
    recibo: Dict[str, Any],
    cliente: Dict[str, Any],
    imputaciones: List[Dict[str, Any]],
    medios: List[Dict[str, Any]],
    cfg: Dict[str, str],
) -> bytes:
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_margins(14, 14, 14)
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(110, 7, _safe(cfg.get("nombre_fantasia") or "IdentidadFerretera"))
    pdf.set_font("Helvetica", "B", 13)
    pdf.cell(72, 7, _safe(f"RECIBO {recibo['nro_recibo']}"), align="R", ln=1)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.cell(110, 5, _safe(f"{cfg.get('razon_social', '')} | CUIT: {cfg.get('cuit', '')}"))
    pdf.cell(72, 5, _safe(f"Fecha: {recibo['fecha']}"), align="R", ln=1)
    pdf.line(14, pdf.get_y() + 2, 196, pdf.get_y() + 2)
    pdf.ln(6)

    pdf.set_font("Helvetica", "B", 9.5)
    pdf.cell(182, 6, _safe(f"Recibimos de: {cliente['nombre']} (CUIT/DNI: {cliente.get('cuit_dni') or '-'})"), ln=1)
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(182, 5, _safe(f"La suma total de: {fmt_ars(recibo['total'])}  (Interes mora incluido: {fmt_ars(recibo.get('interes_mora', 0))})"), ln=1)
    if recibo.get("observacion"):
        pdf.multi_cell(182, 5, _safe(f"Observaciones: {recibo['observacion']}"))
    pdf.ln(4)

    if imputaciones:
        pdf.set_font("Helvetica", "B", 9)
        pdf.cell(182, 6, "Comprobantes Imputados:", ln=1)
        pdf.set_fill_color(15, 23, 42)
        pdf.set_text_color(255, 255, 255)
        pdf.cell(122, 6, "Comprobante", border=1, fill=True)
        pdf.cell(60, 6, "Importe Imputado", border=1, align="R", fill=True, ln=1)
        pdf.set_text_color(15, 23, 42)
        pdf.set_font("Helvetica", "", 8.5)
        for imp in imputaciones:
            pdf.cell(122, 6, _safe(imp.get("comprobante_ref") or f"Mov #{imp['cc_cliente_id']}"), border=1)
            pdf.cell(60, 6, _safe(fmt_ars(imp["monto_imputado"])), border=1, align="R", ln=1)
        pdf.ln(4)

    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(182, 6, "Medios de Pago:", ln=1)
    pdf.set_font("Helvetica", "", 8.5)
    for m in medios:
        pdf.cell(122, 5.5, _safe(f"- {m['medio'].upper()} {m.get('referencia') or ''}"), border="B")
        pdf.cell(60, 5.5, _safe(fmt_ars(m["monto"])), border="B", align="R", ln=1)

    pdf.ln(6)
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(182, 6, _safe(f"Saldo actual en Cuenta Corriente: {fmt_ars(cliente.get('saldo_cc', 0))}"), ln=1)
    return bytes(pdf.output())


def generate_op_pdf(
    op: Dict[str, Any],
    proveedor: Dict[str, Any],
    imputaciones: List[Dict[str, Any]],
    medios: List[Dict[str, Any]],
    cfg: Dict[str, str],
) -> bytes:
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_margins(14, 14, 14)
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(110, 7, _safe(cfg.get("nombre_fantasia") or "IdentidadFerretera"))
    pdf.set_font("Helvetica", "B", 13)
    pdf.cell(72, 7, _safe(f"ORDEN DE PAGO {op['nro_op']}"), align="R", ln=1)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.cell(110, 5, _safe(f"{cfg.get('razon_social', '')} | CUIT: {cfg.get('cuit', '')}"))
    pdf.cell(72, 5, _safe(f"Fecha: {op['fecha']}"), align="R", ln=1)
    pdf.line(14, pdf.get_y() + 2, 196, pdf.get_y() + 2)
    pdf.ln(6)

    pdf.set_font("Helvetica", "B", 9.5)
    pdf.cell(182, 6, _safe(f"Proveedor: {proveedor['razon_social']} (CUIT: {proveedor.get('cuit') or '-'})"), ln=1)
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(182, 5, _safe(f"Total Abonado: {fmt_ars(op['total'])}"), ln=1)
    pdf.ln(4)

    if imputaciones:
        pdf.set_font("Helvetica", "B", 9)
        pdf.cell(182, 6, "Comprobantes Cancelados:", ln=1)
        for imp in imputaciones:
            pdf.set_font("Helvetica", "", 8.5)
            pdf.cell(122, 5.5, _safe(f"- Compra {imp.get('nro_cbte') or imp['compra_id']}"), border="B")
            pdf.cell(60, 5.5, _safe(fmt_ars(imp["monto_imputado"])), border="B", align="R", ln=1)
        pdf.ln(4)

    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(182, 6, "Valores Entregados:", ln=1)
    pdf.set_font("Helvetica", "", 8.5)
    for m in medios:
        pdf.cell(122, 5.5, _safe(f"- {m['medio'].upper()} {m.get('referencia') or ''}"), border="B")
        pdf.cell(60, 5.5, _safe(fmt_ars(m["monto"])), border="B", align="R", ln=1)

    pdf.ln(8)
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.cell(182, 6, _safe(f"Saldo actual Cta. Cte. Proveedor: {fmt_ars(proveedor.get('saldo_cc', 0))}"), ln=1)
    return bytes(pdf.output())


def generate_cierre_z_pdf(turno: Dict[str, Any], movs: List[Dict[str, Any]], cfg: Dict[str, str]) -> bytes:
    est_h = 140 + len(movs) * 5
    pdf = FPDF(orientation="P", unit="mm", format=(80, max(150, est_h)))
    pdf.set_margins(4, 4, 4)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(72, 5, _safe(cfg.get("nombre_fantasia") or "IdentidadFerretera"), ln=1, align="C")
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(72, 5, _safe(f"CIERRE Z Nro {turno.get('nro_cierre_z') or turno['id']}"), ln=1, align="C")
    pdf.set_font("Helvetica", "", 7.5)
    pdf.cell(72, 4, _safe(f"Cajero: {turno['usuario_nombre']}"), ln=1, align="C")
    pdf.cell(72, 4, _safe(f"Apertura: {turno['fecha_apertura']}"), ln=1, align="C")
    pdf.cell(72, 4, _safe(f"Cierre:   {turno.get('fecha_cierre') or '-'}"), ln=1, align="C")
    pdf.line(4, pdf.get_y() + 1, 76, pdf.get_y() + 1)
    pdf.ln(3)

    rows = [
        ("Fondo Inicial:", turno["monto_inicial"]),
        ("Ventas Efectivo:", turno["total_ventas_efectivo"]),
        ("Ventas Otros Medios:", turno["total_ventas_otros"]),
        ("Cobranzas Efectivo:", turno["total_cobranzas_ef"]),
        ("Ingresos Caja:", turno["total_ingresos"]),
        ("Retiros Caja:", f"-{turno['total_retiros']}"),
        ("Saldo Teorico Ef.:", turno["saldo_teorico"]),
        ("Saldo Contado Ef.:", turno["saldo_contado"]),
        ("Diferencia:", turno["diferencia"]),
    ]
    for lbl, val in rows:
        is_bold = lbl in ("Saldo Teorico Ef.:", "Saldo Contado Ef.:", "Diferencia:")
        pdf.set_font("Helvetica", "B" if is_bold else "", 8)
        pdf.cell(42, 4.5, _safe(lbl))
        pdf.cell(30, 4.5, _safe(fmt_ars(val)), align="R", ln=1)

    if turno.get("observaciones"):
        pdf.ln(2)
        pdf.set_font("Helvetica", "I", 7)
        pdf.multi_cell(72, 3.5, _safe(f"Obs: {turno['observaciones']}"))

    return bytes(pdf.output())


def generate_inventario_pdf(
    sesion: Dict[str, Any],
    conteos: List[Dict[str, Any]],
    resumen: Dict[str, Any],
    cfg: Dict[str, str],
) -> bytes:
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=14)
    pdf.set_margins(12, 12, 12)
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 13)
    pdf.cell(120, 7, _safe(cfg.get("nombre_fantasia") or "IdentidadFerretera"))
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(66, 7, _safe(f"ACTA DE INVENTARIO #{sesion['id']}"), align="R", ln=1)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.cell(120, 5, _safe(f"Sesion: {sesion['nombre']}  |  Alcance: {sesion['alcance'].upper()}"))
    pdf.cell(66, 5, _safe(f"Estado: {sesion['estado'].upper()}"), align="R", ln=1)
    pdf.cell(120, 5, _safe(f"Creada: {sesion['creada_en']} ({sesion.get('creada_por_nombre','')})"))
    pdf.cell(66, 5, _safe(f"Cierre: {sesion.get('cerrada_en') or '-'}"), align="R", ln=1)
    pdf.line(12, pdf.get_y() + 1.5, 198, pdf.get_y() + 1.5)
    pdf.ln(4)

    # Summary strip
    pdf.set_fill_color(241, 245, 249)
    pdf.set_font("Helvetica", "B", 8.5)
    pdf.cell(46.5, 7, _safe(f"Contados: {resumen['contados']}"), border=1, align="C", fill=True)
    pdf.cell(46.5, 7, _safe(f"Sobrantes: {resumen['sobrantes']}"), border=1, align="C", fill=True)
    pdf.cell(46.5, 7, _safe(f"Faltantes: {resumen['faltantes']}"), border=1, align="C", fill=True)
    pdf.cell(46.5, 7, _safe(f"Impacto Neto: {fmt_ars(resumen['impacto_neto'])}"), border=1, align="C", fill=True, ln=1)
    pdf.ln(3)

    # Table
    pdf.set_fill_color(15, 23, 42)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 7.8)
    for title, w, align in [
        ("Codigo", 22, "L"), ("Producto", 66, "L"), ("Ubic", 14, "C"),
        ("Teorico", 19, "R"), ("Contado", 19, "R"), ("Dif.", 19, "R"), ("Impacto $", 27, "R")
    ]:
        pdf.cell(w, 6.5, title, border=1, align=align, fill=True)
    pdf.ln()

    pdf.set_text_color(15, 23, 42)
    pdf.set_font("Helvetica", "", 7.6)
    for c in conteos:
        pdf.cell(22, 5.5, _safe(c.get("codigo", ""))[:13], border=1)
        pdf.cell(66, 5.5, _safe(c.get("nombre", ""))[:38], border=1)
        pdf.cell(14, 5.5, _safe(c.get("ubicacion_codigo") or "-")[:8], border=1, align="C")
        pdf.cell(19, 5.5, _safe(fmt_qty(c["stock_teorico_snapshot"])), border=1, align="R")
        pdf.cell(19, 5.5, _safe(fmt_qty(c["cantidad_contada"])), border=1, align="R")
        pdf.cell(19, 5.5, _safe(fmt_qty(c["diferencia"])), border=1, align="R")
        pdf.cell(27, 5.5, _safe(fmt_ars(c["impacto_valorizado"])), border=1, align="R", ln=1)

    return bytes(pdf.output())
