"""
Motor liviano de adjuntos y extraccion de facturas de proveedores (Foto / PDF).
- Validacion estricta de magic bytes, MIME, extension y tamano (max 10 MB)
- Compresion/redimensionamiento de fotos con Pillow (max 1600px, JPEG q82)
- Opcion A: Vision API externa (OpenRouter / OpenAI / Gemini) si OCR_API_KEY esta configurada (0 MB RAM)
- Opcion B: Fallback 100% local y gratis: pypdf para PDFs con texto + tesseract-ocr-spa CLI (timeout 20s)
- Auto-match inteligente contra proveedores (CUIT) y productos (cod_prov, barras, codigo, similitud)
"""
import base64
import io
import json
import os
import re
import subprocess
import urllib.request
import uuid
from datetime import datetime
from decimal import Decimal
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from PIL import Image, ImageOps

Image.MAX_IMAGE_PIXELS = 25_000_000

from app.config import (
    ALLOWED_OCR_EXTS,
    ALLOWED_OCR_MIMES,
    COMPRAS_UPLOADS_DIR,
    MAX_OCR_UPLOAD_BYTES,
    OCR_API_KEY,
    OCR_MODEL,
    OCR_PROVIDER,
)
from app.money import D, ZERO, q2
from app.validators import CUIT_WEIGHTS, clean_text, validate_cuit_mod11


def detect_magic_mime(content: bytes) -> Optional[str]:
    if len(content) < 12:
        return None
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    return None


def validate_and_reencode_image(
    filename: str,
    content_type: str,
    content: bytes,
    max_bytes: int = 5 * 1024 * 1024,
    max_side: int = 1200,
) -> Tuple[bytes, str]:
    """Validates image magic bytes + Pillow decode and re-encodes cleanly (strips polyglot/EXIF)."""
    if not content:
        raise HTTPException(status_code=400, detail="El archivo de imagen está vacío.")
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail="La imagen supera el límite permitido.")
    ext = Path(filename or "").suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise HTTPException(status_code=400, detail="Formato no permitido (solo PNG, JPG o WEBP).")
    if (content_type or "").lower() not in {"image/png", "image/jpeg", "image/webp"}:
        raise HTTPException(status_code=400, detail="Tipo MIME de imagen no permitido.")
    magic = detect_magic_mime(content)
    if magic not in {"image/png", "image/jpeg", "image/webp"}:
        raise HTTPException(status_code=400, detail="El contenido real del archivo no es una imagen válida.")
    try:
        img = Image.open(io.BytesIO(content))
        img.verify()
        img = Image.open(io.BytesIO(content))
        img = ImageOps.exif_transpose(img)
        if max(img.size) > max_side:
            img.thumbnail((max_side, max_side), Image.LANCZOS)
        out = io.BytesIO()
        if magic == "image/png":
            if img.mode not in ("RGBA", "RGB", "LA", "L"):
                img = img.convert("RGBA")
            img.save(out, format="PNG", optimize=True)
            return out.getvalue(), ".png"
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        elif img.mode == "L":
            img = img.convert("RGB")
        img.save(out, format="JPEG", quality=85, optimize=True)
        return out.getvalue(), ".jpg"
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Imagen corrupta o no procesable.")


def save_and_compress_compra_upload(filename: str, content_type: str, content: bytes) -> Dict[str, Any]:
    if not content:
        raise HTTPException(status_code=400, detail="El archivo está vacío.")
    if len(content) > MAX_OCR_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="El archivo supera el límite máximo de 10 MB.")

    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_OCR_EXTS:
        raise HTTPException(status_code=400, detail="Extensión no permitida (use JPG, PNG, WEBP o PDF).")

    magic_mime = detect_magic_mime(content)
    if not magic_mime or magic_mime not in ALLOWED_OCR_MIMES:
        raise HTTPException(status_code=400, detail="El contenido real del archivo no coincide con una imagen o PDF válido.")

    COMPRAS_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(str(COMPRAS_UPLOADS_DIR), 0o700)

    final_bytes = content
    final_mime = magic_mime
    final_ext = ".pdf" if magic_mime == "application/pdf" else ".jpg"

    if magic_mime.startswith("image/"):
        try:
            img = Image.open(io.BytesIO(content))
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")
            max_side = 1600
            if max(img.size) > max_side:
                img.thumbnail((max_side, max_side), Image.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=82, optimize=True)
            final_bytes = out.getvalue()
            final_mime = "image/jpeg"
            final_ext = ".jpg"
        except Exception:
            raise HTTPException(status_code=400, detail="Imagen corrupta o no procesable.")

    file_uuid = f"{uuid.uuid4().hex}{final_ext}"
    dest = COMPRAS_UPLOADS_DIR / file_uuid
    dest.write_bytes(final_bytes)
    os.chmod(str(dest), 0o600)

    return {
        "archivo_uuid": file_uuid,
        "path": dest,
        "nombre_original": clean_text(Path(filename or "factura").name, max_len=140) or "factura",
        "mime_type": final_mime,
        "tamano_bytes": len(final_bytes),
    }


def _extract_pdf_text(path: Path) -> str:
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        chunks = []
        for page in reader.pages[:6]:
            txt = page.extract_text() or ""
            if txt:
                chunks.append(txt)
        return "\n".join(chunks).strip()
    except Exception:
        return ""


def _extract_tesseract_text(path: Path) -> str:
    try:
        proc = subprocess.run(
            ["tesseract", str(path), "stdout", "-l", "spa", "--psm", "6"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except Exception:
        pass
    return ""


def _call_vision_api(image_bytes: bytes, mime_type: str, provider: str, api_key: str, model: str = "") -> Optional[Dict[str, Any]]:
    prompt = (
        "Extrae los datos de esta factura o remito argentino y responde SOLO con JSON valido (sin markdown) con las claves: "
        "proveedor_cuit, proveedor_razon_social, tipo_cbte (FA/FB/FC/REM), pto_vta, nro_cbte, fecha (YYYY-MM-DD), "
        "neto, iva, percepcion_iibb, percepcion_iva, total, "
        "items: [{codigo, descripcion, cantidad, precio_unit, alicuota_iva, subtotal}]."
    )
    b64 = base64.b64encode(image_bytes).decode("ascii")
    try:
        if provider == "gemini":
            mdl = model or "gemini-2.0-flash"
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent"
            body = {
                "contents": [{
                    "parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": mime_type, "data": b64}},
                    ]
                }]
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                txt = data["candidates"][0]["content"]["parts"][0]["text"]
        else:
            # OpenAI / OpenRouter compatible
            url = "https://openrouter.ai/api/v1/chat/completions" if provider == "openrouter" else "https://api.openai.com/v1/chat/completions"
            mdl = model or ("google/gemini-2.0-flash-001" if provider == "openrouter" else "gpt-4o-mini")
            body = {
                "model": mdl,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
                    ],
                }],
                "temperature": 0,
            }
            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
            req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                txt = data["choices"][0]["message"]["content"]

        txt = txt.strip()
        m = re.search(r"\{[\s\S]*\}", txt)
        if m:
            return json.loads(m.group(0))
    except Exception:
        return None
    return None


def _is_valid_cuit_digits(digits: str) -> bool:
    if len(digits) != 11 or not digits.isdigit():
        return False
    if int(digits[:2]) not in (20, 23, 24, 25, 26, 27, 30, 33, 34):
        return False
    tot = sum(int(digits[i]) * CUIT_WEIGHTS[i] for i in range(10))
    rem = tot % 11
    exp = 0 if rem == 0 else (9 if rem == 1 else 11 - rem)
    return int(digits[10]) == exp


def _parse_ar_amount(raw: str) -> Decimal:
    s = re.sub(r"[^\d.,]", "", raw or "")
    if not s:
        return ZERO
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return q2(Decimal(s))
    except Exception:
        return ZERO


def parse_argentine_invoice_text(text: str, emisor_cuit: str = "") -> Dict[str, Any]:
    """Regex parser for Argentine invoices (FA/FB/FC/REM, CUIT Mod11, dates, totals, item lines)."""
    emisor_digits = re.sub(r"\D", "", emisor_cuit or "")
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    upper_text = (text or "").upper()

    # 1. CUIT (find valid Mod11 CUITs, prefer first one != our own emisor_cuit)
    prov_cuit = ""
    found_cuits = []
    for m in re.finditer(r"\b((?:20|23|24|25|26|27|30|33|34)[-\s]?\d{8}[-\s]?\d)\b", text or ""):
        dig = re.sub(r"\D", "", m.group(1))
        if _is_valid_cuit_digits(dig):
            fmt = f"{dig[:2]}-{dig[2:10]}-{dig[10]}"
            if fmt not in found_cuits:
                found_cuits.append(fmt)
    for c in found_cuits:
        if re.sub(r"\D", "", c) != emisor_digits:
            prov_cuit = c
            break
    if not prov_cuit and found_cuits:
        prov_cuit = found_cuits[0]

    # 2. Tipo comprobante
    tipo_cbte = "FA"
    if re.search(r"FACTURA\s+B|\bCOD\.?\s*0?06\b", upper_text):
        tipo_cbte = "FB"
    elif re.search(r"FACTURA\s+C|\bCOD\.?\s*0?11\b", upper_text):
        tipo_cbte = "FC"
    elif re.search(r"\bREMITO\b", upper_text):
        tipo_cbte = "REM"
    elif re.search(r"FACTURA\s+A|\bCOD\.?\s*0?01\b|\bCOD\.?\s*0?51\b", upper_text):
        tipo_cbte = "FA"

    # 3. Punto de venta y numero comprobante (e.g. 00001-00001234 or 0001-00005555)
    pto_vta = "0001"
    nro_cbte = ""
    m_nro = re.search(r"\b(\d{4,5})\s*[-]\s*(\d{6,8})\b", text or "")
    if m_nro:
        pto_vta = m_nro.group(1)
        nro_cbte = f"{m_nro.group(1)}-{m_nro.group(2)}"

    # 4. Fecha (DD/MM/YYYY or YYYY-MM-DD)
    fecha = datetime.now().strftime("%Y-%m-%d")
    m_f_iso = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b", text or "")
    m_f_ar = re.search(r"\b(\d{2})[/.-](\d{2})[/.-](20\d{2})\b", text or "")
    if m_f_ar:
        dd, mm, yyyy = m_f_ar.group(1), m_f_ar.group(2), m_f_ar.group(3)
        try:
            fecha = datetime(int(yyyy), int(mm), int(dd)).strftime("%Y-%m-%d")
        except ValueError:
            pass
    elif m_f_iso:
        fecha = m_f_iso.group(0)

    # 5. Razon social heuristic (first non-generic header line or after "Razon Social:")
    prov_rs = ""
    m_rs = re.search(r"(?:RAZ[ÓO]N\s+SOCIAL|PROVEEDOR)\s*[:\-]\s*(.+)", text or "", re.IGNORECASE)
    if m_rs:
        prov_rs = clean_text(m_rs.group(1).split("CUIT")[0], max_len=120)
    elif lines:
        for ln in lines[:5]:
            if len(ln) >= 4 and not re.match(r"^(ORIGINAL|DUPLICADO|FACTURA|REMITO|CUIT|FECHA|COD)", ln, re.IGNORECASE):
                prov_rs = clean_text(ln, max_len=120)
                break

    # 6. Totals (Neto, IVA, Percepcion IIBB, Percepcion IVA, Total)
    def _find_amt(patterns: List[str]) -> Decimal:
        for pat in patterns:
            m = re.search(pat, text or "", re.IGNORECASE)
            if m:
                val = _parse_ar_amount(m.group(1))
                if val > ZERO:
                    return val
        return ZERO

    neto = _find_amt([
        r"(?:IMPORTE\s+)?NETO(?:\s+GRAVADO)?\s*[:$]?\s*\$?\s*([\d.,]+)",
        r"SUBTOTAL\s*[:$]?\s*\$?\s*([\d.,]+)",
    ])
    iva = _find_amt([
        r"IVA\s*(?:21%|10[.,]5%|27%)?\s*[:$]?\s*\$?\s*([\d.,]+)",
    ])
    perc_iibb = _find_amt([
        r"PERCEP(?:CI[ÓO]N)?\.?\s*IIBB\s*[:$]?\s*\$?\s*([\d.,]+)",
        r"INGRESOS\s+BRUTOS\s*[:$]?\s*\$?\s*([\d.,]+)",
    ])
    perc_iva = _find_amt([
        r"PERCEP(?:CI[ÓO]N)?\.?\s*IVA\s*[:$]?\s*\$?\s*([\d.,]+)",
    ])
    total = _find_amt([
        r"(?:IMPORTE\s+)?TOTAL\s*(?:A\s+PAGAR)?\s*[:$]?\s*\$?\s*([\d.,]+)",
    ])

    # 7. Item lines heuristic: [CODE] Description  QTY  PRICE  SUBTOTAL
    items: List[Dict[str, Any]] = []
    skip_words = ("SUBTOTAL", "NETO", "TOTAL", "IVA", "PERCEP", "RETENC", "CAE", "CUIT", "FECHA", "DOMICILIO", "ORIGINAL")
    line_re = re.compile(
        r"^(?:([A-Za-z0-9._/-]{2,20})\s+)?(.{4,70}?)\s+(\d+(?:[.,]\d{1,3})?)\s+\$?\s*(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})|\d+(?:[.,]\d{1,2})?)\s+\$?\s*(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})|\d+(?:[.,]\d{1,2})?)$"
    )
    for ln in lines:
        up = ln.upper()
        if any(up.startswith(sw) for sw in skip_words):
            continue
        m = line_re.match(ln)
        if m:
            cod = (m.group(1) or "").strip()
            desc = (m.group(2) or "").strip()
            qty = _parse_ar_amount(m.group(3))
            pu = _parse_ar_amount(m.group(4))
            sub = _parse_ar_amount(m.group(5))
            if qty > ZERO and pu > ZERO:
                items.append({
                    "codigo": cod,
                    "descripcion": desc,
                    "cantidad": str(qty),
                    "precio_unit": str(pu),
                    "alicuota_iva": "21",
                    "subtotal": str(sub if sub > ZERO else q2(qty * pu)),
                })

    return {
        "proveedor_cuit": prov_cuit,
        "proveedor_razon_social": prov_rs,
        "tipo_cbte": tipo_cbte,
        "pto_vta": pto_vta,
        "nro_cbte": nro_cbte,
        "fecha": fecha,
        "neto": str(neto),
        "iva": str(iva),
        "percepcion_iibb": str(perc_iibb),
        "percepcion_iva": str(perc_iva),
        "total": str(total),
        "items": items,
        "raw_text_preview": (text or "")[:1500],
    }


def extract_invoice_data(file_info: Dict[str, Any], cfg: Dict[str, str]) -> Tuple[str, Dict[str, Any]]:
    path: Path = file_info["path"]
    mime = file_info["mime_type"]
    emisor_cuit = cfg.get("cuit", "")
    provider = (cfg.get("ocr_provider") or OCR_PROVIDER or "local").lower()

    # Option A: External Vision API if configured and key exists
    if OCR_API_KEY and provider in ("openai", "openrouter", "gemini") and mime.startswith("image/"):
        vis = _call_vision_api(path.read_bytes(), mime, provider, OCR_API_KEY, OCR_MODEL)
        if vis and isinstance(vis, dict):
            return "vision_api", vis

    # Option B: Local fallback
    if mime == "application/pdf":
        txt = _extract_pdf_text(path)
        parsed = parse_argentine_invoice_text(txt, emisor_cuit=emisor_cuit)
        return ("pdf_texto" if txt else "manual"), parsed

    txt = _extract_tesseract_text(path)
    parsed = parse_argentine_invoice_text(txt, emisor_cuit=emisor_cuit)
    return ("tesseract_local" if txt else "manual"), parsed


def auto_match_extracted(conn, extracted: Dict[str, Any]) -> Dict[str, Any]:
    """Matches proveedor by CUIT and items against productos with confidence badges."""
    cuit = extracted.get("proveedor_cuit") or ""
    cuit_digits = re.sub(r"\D", "", cuit)
    prov_match = None
    if cuit_digits:
        rows = conn.execute("SELECT id, razon_social, cuit, condicion_iva FROM proveedores WHERE activo = 1").fetchall()
        for r in rows:
            if re.sub(r"\D", "", r["cuit"] or "") == cuit_digits:
                prov_match = dict(r)
                break
    if not prov_match and extracted.get("proveedor_razon_social"):
        rs_low = extracted["proveedor_razon_social"].lower()
        rows = conn.execute("SELECT id, razon_social, cuit, condicion_iva FROM proveedores WHERE activo = 1").fetchall()
        best_r, best_score = None, 0.0
        for r in rows:
            sc = SequenceMatcher(None, rs_low, (r["razon_social"] or "").lower()).ratio()
            if sc > best_score:
                best_score, best_r = sc, r
        if best_r and best_score >= 0.72:
            prov_match = dict(best_r)

    prods = [
        dict(r)
        for r in conn.execute(
            "SELECT id, codigo, codigo_barras, codigo_proveedor, nombre, unidad, costo_neto, iva_alicuota FROM productos WHERE activo = 1"
        ).fetchall()
    ]
    by_cprov = {(p["codigo_proveedor"] or "").upper(): p for p in prods if p["codigo_proveedor"]}
    by_bar = {(p["codigo_barras"] or "").upper(): p for p in prods if p["codigo_barras"]}
    by_cod = {(p["codigo"] or "").upper(): p for p in prods if p["codigo"]}

    matched_items = []
    for it in (extracted.get("items") or []):
        cod_u = (it.get("codigo") or "").strip().upper()
        desc = (it.get("descripcion") or "").strip()
        found = None
        match_status = "nuevo"
        match_score = 0.0

        if cod_u and cod_u in by_cprov:
            found, match_status, match_score = by_cprov[cod_u], "vinculado", 1.0
        elif cod_u and cod_u in by_bar:
            found, match_status, match_score = by_bar[cod_u], "vinculado", 1.0
        elif cod_u and cod_u in by_cod:
            found, match_status, match_score = by_cod[cod_u], "vinculado", 0.98
        elif desc:
            d_low = desc.lower()
            best_p, best_sc = None, 0.0
            for p in prods:
                sc = SequenceMatcher(None, d_low, (p["nombre"] or "").lower()).ratio()
                if sc > best_sc:
                    best_sc, best_p = sc, p
            if best_p and best_sc >= 0.68:
                found = best_p
                match_status = "vinculado" if best_sc >= 0.86 else "sugerido"
                match_score = round(best_sc, 2)

        it_out = dict(it)
        it_out["producto_id"] = found["id"] if found else None
        it_out["producto_codigo"] = found["codigo"] if found else ""
        it_out["producto_nombre"] = found["nombre"] if found else ""
        it_out["match_status"] = match_status
        it_out["match_score"] = match_score
        matched_items.append(it_out)

    res = dict(extracted)
    res["proveedor_match"] = prov_match
    res["items"] = matched_items
    return res
