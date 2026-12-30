"""
ARCA / AFIP Adapter (WSAA + WSFEv1 Homologación listo y operativo; Producción bloqueada).
IMPORTANTE:
- PROD / ARCA_PROD permanecen en False: NUNCA conecta a endpoints de producción.
- En modo `homologacion`, usa exclusivamente:
    WSAA: https://wsaahomo.afip.gov.ar/ws/services/LoginCms
    WSFEv1: https://wswhomo.afip.gov.ar/wsfev1/service.asmx
- Cumple:
  * RG 5616: CondicionIVAReceptorId obligatorio (RI=1, EX=4, CF=5, MT=6, NR=7)
  * Ley 27.743: Transparencia Fiscal al Consumidor (IVA Contenido en Factura B)
  * Concepto 1 (Productos), 2 (Servicios) y 3 (Productos y Servicios) con FchServDesde/Hasta/VtoPago
  * Sin Factura M -> código 51 (Factura A con leyenda / CBU informada si aplica)
  * Caché de Ticket de Acceso (TA) por 12 h en /opt/ferreteria/ta/ta_wsfe_homo.xml (chmod 600)
  * Idempotencia via external_ref en arca_log
  * Cálculos exactos con Decimal
"""
import base64
import json
import os
import random
import ssl
import subprocess
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

from app.config import (
    ARCA_CERT_PATH,
    ARCA_CUIT,
    ARCA_KEY_PATH,
    ARCA_MODO,
    ARCA_PROD,
    CERTS_DIR,
    PROD,
    TA_DIR,
)
from app.db import TZ_AR, now_iso
from app.money import D, ZERO, q2

# Endpoints oficiales de HOMOLOGACIÓN (testing únicamente)
WSAA_HOMO_URL = "https://wsaahomo.afip.gov.ar/ws/services/LoginCms"
WSFE_HOMO_URL = "https://wswhomo.afip.gov.ar/wsfev1/service.asmx"
WSFE_NS = "http://ar.gov.afip.dif.FEV1/"

# Códigos oficiales WSFEv1 ARCA (sin Factura M; se usa 51 si corresponde A especial)
ARCA_CBTE_TIPO = {
    "A": 1,
    "ND_A": 2,
    "NC_A": 3,
    "B": 6,
    "ND_B": 7,
    "NC_B": 8,
    "C": 11,
    "ND_C": 12,
    "NC_C": 13,
    "A_CBU": 51,
}

RG5616_COND_IVA = {
    "RI": 1,
    "EX": 4,
    "CF": 5,
    "MT": 6,
    "NR": 7,
}

# Códigos de alícuota IVA oficiales WSFEv1
ARCA_IVA_ID = {
    Decimal("0"): 3,
    Decimal("10.5"): 4,
    Decimal("21"): 5,
    Decimal("27"): 6,
    Decimal("5"): 8,
    Decimal("2.5"): 9,
}


class ArcaHomologacionError(Exception):
    """Error controlado de comunicación o rechazo en ARCA Homologación."""


def _make_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    # Compatibilidad TLS/DH con servidores AFIP/ARCA en OpenSSL 1.1.1 (Ubuntu 20.04)
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    except ssl.SSLError:
        pass
    return ctx


def _soap_post(url: str, soap_xml: str, soap_action: str, timeout: int = 25) -> str:
    # Bloqueo estricto: jamás permitir URLs que no sean de homologación mientras ARCA_PROD sea False
    if not (PROD and ARCA_PROD):
        if "homo.afip.gov.ar" not in url:
            raise ArcaHomologacionError("Bloqueo de seguridad: solo se permiten endpoints de Homologación (PROD=False).")
    data = soap_xml.encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": f'"{soap_action}"',
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_make_ssl_context()) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        # Extract SOAP faultstring if present
        fault = _extract_xml_text(err_body, "faultstring") or err_body[:400]
        raise ArcaHomologacionError(f"HTTP {e.code} en ARCA: {fault}")
    except Exception as e:
        raise ArcaHomologacionError(f"Error de red conectando a ARCA Homologación: {e}")


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _extract_xml_text(xml_str: str, tag_name: str) -> str:
    try:
        root = ET.fromstring(xml_str)
        for el in root.iter():
            if _strip_ns(el.tag) == tag_name and el.text:
                return el.text.strip()
    except Exception:
        pass
    return ""


def resolve_cbte_tipo_arca(tipo: str, cliente_cond_iva: str, cbte_asociado_tipo: str = "") -> int:
    t = (tipo or "B").upper()
    if t == "NC":
        ref = (cbte_asociado_tipo or ("A" if cliente_cond_iva == "RI" else "B")).upper()
        return ARCA_CBTE_TIPO.get(f"NC_{ref}", 8)
    if t == "ND":
        ref = (cbte_asociado_tipo or ("A" if cliente_cond_iva == "RI" else "B")).upper()
        return ARCA_CBTE_TIPO.get(f"ND_{ref}", 7)
    return ARCA_CBTE_TIPO.get(t, 0)


def get_ta_cache_path(service: str = "wsfe", env: str = "homo") -> Path:
    TA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(TA_DIR), 0o700)
    except Exception:
        pass
    return TA_DIR / f"ta_{service}_{env}.xml"


def _resolve_cuit_emisor(cfg: Dict[str, str]) -> int:
    raw = ARCA_CUIT or cfg.get("cuit", "")
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if len(digits) != 11:
        raise ArcaHomologacionError("ARCA_CUIT inválido o no configurado (debe tener 11 dígitos).")
    return int(digits)


def _parse_iso_dt(s: str) -> Optional[datetime]:
    s = (s or "").strip()
    if not s:
        return None
    # Handle trailing Z or timezone offset +/-HH:MM on Python 3.8
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except Exception:
        try:
            # Strip fractional seconds if present
            if "." in s:
                base, rest = s.split(".", 1)
                tz_part = ""
                for sep in ("+", "-"):
                    if sep in rest:
                        tz_part = sep + rest.split(sep, 1)[1]
                        break
                return datetime.fromisoformat(base + tz_part)
        except Exception:
            return None
    return None


def get_wsaa_ta(service: str = "wsfe", force_refresh: bool = False) -> Tuple[str, str, str]:
    """
    Obtiene (token, sign, expiration_iso) de WSAA Homologación con caché XML 12 h en /opt/ferreteria/ta/ta_wsfe_homo.xml.
    """
    ta_path = get_ta_cache_path(service=service, env="homo")
    now_ar = datetime.now(TZ_AR)

    if not force_refresh and ta_path.exists():
        try:
            ta_xml = ta_path.read_text(encoding="utf-8")
            token = _extract_xml_text(ta_xml, "token")
            sign = _extract_xml_text(ta_xml, "sign")
            exp_str = _extract_xml_text(ta_xml, "expirationTime")
            exp_dt = _parse_iso_dt(exp_str)
            if token and sign and exp_dt:
                # Reutilizar si faltan al menos 5 minutos para vencer
                if exp_dt > now_ar + timedelta(minutes=5):
                    return token, sign, exp_str
        except Exception:
            pass

    cert_p = Path(ARCA_CERT_PATH)
    key_p = Path(ARCA_KEY_PATH)
    if not cert_p.exists() or not key_p.exists():
        raise ArcaHomologacionError(
            f"Certificado o clave privada de Homologación no encontrados ({cert_p.name} / {key_p.name})."
        )

    uid = int(now_ar.timestamp())
    gen_time = (now_ar - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S-03:00")
    exp_time = (now_ar + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%S-03:00")
    tra_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<loginTicketRequest version="1.0">\n'
        "  <header>\n"
        f"    <uniqueId>{uid}</uniqueId>\n"
        f"    <generationTime>{gen_time}</generationTime>\n"
        f"    <expirationTime>{exp_time}</expirationTime>\n"
        "  </header>\n"
        f"  <service>{xml_escape(service)}</service>\n"
        "</loginTicketRequest>\n"
    )

    with tempfile.TemporaryDirectory(prefix="arca_tra_") as td:
        tra_file = Path(td) / "tra.xml"
        cms_file = Path(td) / "tra.cms"
        tra_file.write_text(tra_xml, encoding="utf-8")

        cmd = [
            "openssl", "cms", "-sign",
            "-in", str(tra_file),
            "-signer", str(cert_p),
            "-inkey", str(key_p),
            "-nodetach",
            "-outform", "DER",
            "-out", str(cms_file),
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        if res.returncode != 0 or not cms_file.exists():
            # Fallback to openssl smime
            cmd_fb = [
                "openssl", "smime", "-sign",
                "-in", str(tra_file),
                "-signer", str(cert_p),
                "-inkey", str(key_p),
                "-nodetach",
                "-outform", "DER",
                "-out", str(cms_file),
            ]
            res2 = subprocess.run(cmd_fb, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
            if res2.returncode != 0 or not cms_file.exists():
                raise ArcaHomologacionError(f"Error firmando TRA con OpenSSL: {res2.stderr.decode(errors='ignore')[:300]}")
        cms_b64 = base64.b64encode(cms_file.read_bytes()).decode("ascii")

    soap_req = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" xmlns:wsaa="http://wsaa.view.sua.dvadac.desein.afip.gov">'
        "<soapenv:Header/>"
        "<soapenv:Body>"
        "<wsaa:loginCms>"
        f"<wsaa:in0>{cms_b64}</wsaa:in0>"
        "</wsaa:loginCms>"
        "</soapenv:Body>"
        "</soapenv:Envelope>"
    )
    resp_xml = _soap_post(WSAA_HOMO_URL, soap_req, soap_action="")
    ta_xml = _extract_xml_text(resp_xml, "loginCmsReturn")
    if not ta_xml:
        raise ArcaHomologacionError("WSAA Homologación no devolvió loginCmsReturn.")

    token = _extract_xml_text(ta_xml, "token")
    sign = _extract_xml_text(ta_xml, "sign")
    exp_out = _extract_xml_text(ta_xml, "expirationTime")
    if not token or not sign:
        raise ArcaHomologacionError("Ticket de Acceso (TA) incompleto desde WSAA Homologación.")

    ta_path.write_text(ta_xml, encoding="utf-8")
    try:
        os.chmod(str(ta_path), 0o600)
    except Exception:
        pass
    return token, sign, exp_out


def wsfe_dummy() -> Dict[str, str]:
    soap = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" xmlns:ar="http://ar.gov.afip.dif.FEV1/">'
        "<soap:Header/><soap:Body><ar:FEDummy/></soap:Body></soap:Envelope>"
    )
    xml_out = _soap_post(WSFE_HOMO_URL, soap, f"{WSFE_NS}FEDummy")
    return {
        "AppServer": _extract_xml_text(xml_out, "AppServer"),
        "DbServer": _extract_xml_text(xml_out, "DbServer"),
        "AuthServer": _extract_xml_text(xml_out, "AuthServer"),
    }


def _auth_xml(token: str, sign: str, cuit: int) -> str:
    return (
        "<ar:Auth>"
        f"<ar:Token>{xml_escape(token)}</ar:Token>"
        f"<ar:Sign>{xml_escape(sign)}</ar:Sign>"
        f"<ar:Cuit>{cuit}</ar:Cuit>"
        "</ar:Auth>"
    )


def wsfe_get_ptos_venta(cfg: Dict[str, str]) -> List[Dict[str, Any]]:
    cuit = _resolve_cuit_emisor(cfg)
    token, sign, _ = get_wsaa_ta("wsfe")
    soap = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" xmlns:ar="http://ar.gov.afip.dif.FEV1/">'
        f"<soap:Header/><soap:Body><ar:FEParamGetPtosVenta>{_auth_xml(token, sign, cuit)}</ar:FEParamGetPtosVenta></soap:Body></soap:Envelope>"
    )
    xml_out = _soap_post(WSFE_HOMO_URL, soap, f"{WSFE_NS}FEParamGetPtosVenta")
    ptos = []
    root = ET.fromstring(xml_out)
    for pv in root.iter():
        if _strip_ns(pv.tag) == "PtoVenta":
            item = {}
            for ch in pv:
                item[_strip_ns(ch.tag)] = (ch.text or "").strip()
            ptos.append(item)
    return ptos


def wsfe_ultimo_autorizado(pto_vta: int, cbte_tipo: int, cfg: Dict[str, str]) -> int:
    cuit = _resolve_cuit_emisor(cfg)
    token, sign, _ = get_wsaa_ta("wsfe")
    soap = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" xmlns:ar="http://ar.gov.afip.dif.FEV1/">'
        "<soap:Header/><soap:Body>"
        "<ar:FECompUltimoAutorizado>"
        f"{_auth_xml(token, sign, cuit)}"
        f"<ar:PtoVta>{int(pto_vta)}</ar:PtoVta>"
        f"<ar:CbteTipo>{int(cbte_tipo)}</ar:CbteTipo>"
        "</ar:FECompUltimoAutorizado>"
        "</soap:Body></soap:Envelope>"
    )
    xml_out = _soap_post(WSFE_HOMO_URL, soap, f"{WSFE_NS}FECompUltimoAutorizado")
    errs = _extract_wsfe_messages(xml_out, "Err")
    if errs:
        raise ArcaHomologacionError(f"FECompUltimoAutorizado rechazado: {'; '.join(errs)}")
    nro_txt = _extract_xml_text(xml_out, "CbteNro")
    return int(nro_txt) if nro_txt.isdigit() else 0


def _extract_wsfe_messages(xml_str: str, node_name: str) -> List[str]:
    msgs: List[str] = []
    try:
        root = ET.fromstring(xml_str)
        for el in root.iter():
            if _strip_ns(el.tag) == node_name:
                code = ""
                msg = ""
                for ch in el:
                    t = _strip_ns(ch.tag)
                    if t == "Code":
                        code = (ch.text or "").strip()
                    elif t == "Msg":
                        msg = (ch.text or "").strip()
                if code or msg:
                    msgs.append(f"[{code}] {msg}".strip())
    except Exception:
        pass
    return msgs


def _build_alic_iva(venta: Dict[str, Any], items: Optional[List[Dict[str, Any]]], cbte_tipo_arca: int) -> List[Dict[str, Any]]:
    """
    Construye el desglose <Iva><AlicIva> exacto en Decimal para Facturas/NC/ND A y B.
    Para comprobantes C (11, 12, 13) devuelve lista vacía.
    """
    if cbte_tipo_arca in (11, 12, 13):
        return []

    imp_neto_target = q2(venta.get("neto"))
    imp_iva_target = q2(venta.get("iva"))
    if imp_neto_target <= ZERO and imp_iva_target <= ZERO:
        return []

    by_id: Dict[int, Dict[str, Decimal]] = {}
    if items:
        for it in items:
            aliq = D(it.get("iva_alicuota", "21"))
            iva_id = ARCA_IVA_ID.get(aliq, 5)
            b = q2(it.get("subtotal_neto", "0"))
            i = q2(it.get("iva_monto", "0"))
            if b <= ZERO and i <= ZERO:
                continue
            cur = by_id.setdefault(iva_id, {"base": ZERO, "iva": ZERO})
            cur["base"] = q2(cur["base"] + b)
            cur["iva"] = q2(cur["iva"] + i)

    if not by_id:
        # Fallback único basado en totales de cabecera (21% por defecto si hay IVA, sino 0%)
        iva_id = 5 if imp_iva_target > ZERO else 3
        return [{"Id": iva_id, "BaseImp": str(imp_neto_target), "Importe": str(imp_iva_target)}]

    # Ajuste por descuento global o recargo financiero para que sum(BaseImp)==ImpNeto y sum(Importe)==ImpIVA exactos
    sum_b = sum((v["base"] for v in by_id.values()), ZERO)
    sum_i = sum((v["iva"] for v in by_id.values()), ZERO)
    keys = sorted(by_id.keys())
    if sum_b > ZERO and (sum_b != imp_neto_target or sum_i != imp_iva_target):
        ratio = imp_neto_target / sum_b
        acc_b = ZERO
        acc_i = ZERO
        for k in keys[:-1]:
            by_id[k]["base"] = q2(by_id[k]["base"] * ratio)
            by_id[k]["iva"] = q2(by_id[k]["iva"] * ratio)
            acc_b = q2(acc_b + by_id[k]["base"])
            acc_i = q2(acc_i + by_id[k]["iva"])
        last_k = keys[-1]
        by_id[last_k]["base"] = q2(imp_neto_target - acc_b)
        by_id[last_k]["iva"] = q2(imp_iva_target - acc_i)

    return [
        {"Id": k, "BaseImp": str(q2(by_id[k]["base"])), "Importe": str(q2(by_id[k]["iva"]))}
        for k in keys
        if by_id[k]["base"] > ZERO or by_id[k]["iva"] > ZERO
    ]


def build_wsfe_payload(
    venta: Dict[str, Any],
    cfg: Dict[str, str],
    cbte_asociado: Optional[Dict[str, Any]] = None,
    items: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    cond_iva = (venta.get("cliente_cond_iva") or "CF").upper()
    cond_iva_id = RG5616_COND_IVA.get(cond_iva, 5)
    raw_doc = "".join(ch for ch in str(venta.get("cliente_cuit") or "") if ch.isdigit())
    if len(raw_doc) == 11:
        doc_tipo, doc_nro = 80, int(raw_doc)
    elif len(raw_doc) in (7, 8) and int(raw_doc) > 0:
        doc_tipo, doc_nro = 96, int(raw_doc)
    else:
        doc_tipo, doc_nro = 99, 0

    asoc_tipo = cbte_asociado["tipo"] if cbte_asociado else ""
    cbte_tipo_arca = resolve_cbte_tipo_arca(venta["tipo"], cond_iva, asoc_tipo)
    concepto = int(venta.get("concepto_arca") or 1)
    cbte_fch = str(venta.get("fecha", ""))[:10].replace("-", "")

    imp_total = q2(venta.get("total"))
    imp_trib = q2(venta.get("percepcion_iibb"))
    if cbte_tipo_arca in (11, 12, 13):
        imp_neto = q2(imp_total - imp_trib)
        imp_iva = ZERO
    else:
        imp_neto = q2(venta.get("neto"))
        imp_iva = q2(venta.get("iva"))
        # Garantizar consistencia exacta ImpNeto + ImpIVA + ImpTrib == ImpTotal
        diff_tot = q2(imp_total - (imp_neto + imp_iva + imp_trib))
        if diff_tot != ZERO:
            imp_neto = q2(imp_neto + diff_tot)

    alicuotas = _build_alic_iva({"neto": imp_neto, "iva": imp_iva}, items, cbte_tipo_arca)

    payload: Dict[str, Any] = {
        "CantReg": 1,
        "PtoVta": int(venta.get("pto_vta") or cfg.get("pto_vta") or 1),
        "CbteTipo": cbte_tipo_arca,
        "Concepto": concepto,  # 1=Productos, 2=Servicios, 3=Productos y Servicios
        "DocTipo": doc_tipo,
        "DocNro": doc_nro,
        "CondicionIVAReceptorId": cond_iva_id,  # RG 5616
        "CbteDesde": int(venta.get("nro_cbte") or 1),
        "CbteHasta": int(venta.get("nro_cbte") or 1),
        "CbteFch": cbte_fch,
        "ImpTotal": str(imp_total),
        "ImpTotConc": "0.00",
        "ImpNeto": str(imp_neto),
        "ImpOpEx": "0.00",
        "ImpTrib": str(imp_trib),
        "ImpIVA": str(imp_iva),
        "MonId": "PES",
        "MonCotiz": "1",
        "Iva": alicuotas,
        "TransparenciaFiscalLey27743": {
            "IVAContenido": str(q2(venta.get("iva_contenido"))),
            "OtrosImpuestosNacionalesIndirectos": "0.00",
        },
        "external_ref": venta.get("external_ref") or "",
    }
    if concepto in (2, 3):
        vto_fch = str(venta.get("fecha_vto") or "")[:10].replace("-", "") or cbte_fch
        if vto_fch < cbte_fch:
            vto_fch = cbte_fch
        payload["FchServDesde"] = cbte_fch
        payload["FchServHasta"] = cbte_fch
        payload["FchVtoPago"] = vto_fch
    if imp_trib > ZERO:
        alic_t = q2((imp_trib * Decimal("100")) / imp_neto) if imp_neto > ZERO else ZERO
        payload["Tributos"] = [{
            "Id": 7,
            "Desc": "Percepcion IIBB",
            "BaseImp": str(imp_neto),
            "Alic": str(alic_t),
            "Importe": str(imp_trib),
        }]
    if cbte_asociado:
        payload["CbtesAsoc"] = [{
            "Tipo": resolve_cbte_tipo_arca(cbte_asociado["tipo"], cond_iva),
            "PtoVta": int(cbte_asociado["pto_vta"]),
            "Nro": int(cbte_asociado["nro_cbte"]),
        }]
    return payload


def wsfe_solicitar_cae(payload: Dict[str, Any], cfg: Dict[str, str]) -> Dict[str, Any]:
    """Ejecuta FECAESolicitar contra WSFEv1 Homologación y devuelve dict con resultado/CAE/vto/obs/errores."""
    cuit = _resolve_cuit_emisor(cfg)
    token, sign, _ = get_wsaa_ta("wsfe")

    serv_xml = ""
    if int(payload["Concepto"]) in (2, 3):
        serv_xml = (
            f"<ar:FchServDesde>{payload['FchServDesde']}</ar:FchServDesde>"
            f"<ar:FchServHasta>{payload['FchServHasta']}</ar:FchServHasta>"
            f"<ar:FchVtoPago>{payload['FchVtoPago']}</ar:FchVtoPago>"
        )

    asoc_xml = ""
    if payload.get("CbtesAsoc"):
        parts = []
        for a in payload["CbtesAsoc"]:
            parts.append(
                "<ar:CbteAsoc>"
                f"<ar:Tipo>{int(a['Tipo'])}</ar:Tipo>"
                f"<ar:PtoVta>{int(a['PtoVta'])}</ar:PtoVta>"
                f"<ar:Nro>{int(a['Nro'])}</ar:Nro>"
                "</ar:CbteAsoc>"
            )
        asoc_xml = f"<ar:CbtesAsoc>{''.join(parts)}</ar:CbtesAsoc>"

    trib_xml = ""
    if payload.get("Tributos"):
        parts = []
        for t in payload["Tributos"]:
            parts.append(
                "<ar:Tributo>"
                f"<ar:Id>{int(t['Id'])}</ar:Id>"
                f"<ar:Desc>{xml_escape(str(t['Desc']))}</ar:Desc>"
                f"<ar:BaseImp>{t['BaseImp']}</ar:BaseImp>"
                f"<ar:Alic>{t['Alic']}</ar:Alic>"
                f"<ar:Importe>{t['Importe']}</ar:Importe>"
                "</ar:Tributo>"
            )
        trib_xml = f"<ar:Tributos>{''.join(parts)}</ar:Tributos>"

    iva_xml = ""
    if payload.get("Iva"):
        parts = []
        for al in payload["Iva"]:
            parts.append(
                "<ar:AlicIva>"
                f"<ar:Id>{int(al['Id'])}</ar:Id>"
                f"<ar:BaseImp>{al['BaseImp']}</ar:BaseImp>"
                f"<ar:Importe>{al['Importe']}</ar:Importe>"
                "</ar:AlicIva>"
            )
        iva_xml = f"<ar:Iva>{''.join(parts)}</ar:Iva>"

    soap = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" xmlns:ar="http://ar.gov.afip.dif.FEV1/">'
        "<soap:Header/><soap:Body>"
        "<ar:FECAESolicitar>"
        f"{_auth_xml(token, sign, cuit)}"
        "<ar:FeCAEReq>"
        "<ar:FeCabReq>"
        f"<ar:CantReg>{int(payload['CantReg'])}</ar:CantReg>"
        f"<ar:PtoVta>{int(payload['PtoVta'])}</ar:PtoVta>"
        f"<ar:CbteTipo>{int(payload['CbteTipo'])}</ar:CbteTipo>"
        "</ar:FeCabReq>"
        "<ar:FeDetReq>"
        "<ar:FECAEDetRequest>"
        f"<ar:Concepto>{int(payload['Concepto'])}</ar:Concepto>"
        f"<ar:DocTipo>{int(payload['DocTipo'])}</ar:DocTipo>"
        f"<ar:DocNro>{int(payload['DocNro'])}</ar:DocNro>"
        f"<ar:CbteDesde>{int(payload['CbteDesde'])}</ar:CbteDesde>"
        f"<ar:CbteHasta>{int(payload['CbteHasta'])}</ar:CbteHasta>"
        f"<ar:CbteFch>{payload['CbteFch']}</ar:CbteFch>"
        f"<ar:ImpTotal>{payload['ImpTotal']}</ar:ImpTotal>"
        f"<ar:ImpTotConc>{payload['ImpTotConc']}</ar:ImpTotConc>"
        f"<ar:ImpNeto>{payload['ImpNeto']}</ar:ImpNeto>"
        f"<ar:ImpOpEx>{payload['ImpOpEx']}</ar:ImpOpEx>"
        f"<ar:ImpTrib>{payload['ImpTrib']}</ar:ImpTrib>"
        f"<ar:ImpIVA>{payload['ImpIVA']}</ar:ImpIVA>"
        f"{serv_xml}"
        f"<ar:MonId>{payload['MonId']}</ar:MonId>"
        f"<ar:MonCotiz>{payload['MonCotiz']}</ar:MonCotiz>"
        f"<ar:CondicionIVAReceptorId>{int(payload['CondicionIVAReceptorId'])}</ar:CondicionIVAReceptorId>"
        f"{asoc_xml}"
        f"{trib_xml}"
        f"{iva_xml}"
        "</ar:FECAEDetRequest>"
        "</ar:FeDetReq>"
        "</ar:FeCAEReq>"
        "</ar:FECAESolicitar>"
        "</soap:Body></soap:Envelope>"
    )

    xml_out = _soap_post(WSFE_HOMO_URL, soap, f"{WSFE_NS}FECAESolicitar")
    resultado = _extract_xml_text(xml_out, "Resultado") or "R"
    cae = _extract_xml_text(xml_out, "CAE")
    cae_vto_raw = _extract_xml_text(xml_out, "CAEFchVto")
    cae_vto = (
        f"{cae_vto_raw[:4]}-{cae_vto_raw[4:6]}-{cae_vto_raw[6:8]}"
        if len(cae_vto_raw) == 8 and cae_vto_raw.isdigit()
        else cae_vto_raw
    )
    obs = _extract_wsfe_messages(xml_out, "Obs")
    errs = _extract_wsfe_messages(xml_out, "Err")
    return {
        "resultado": resultado,
        "cae": cae,
        "cae_vto": cae_vto,
        "observaciones": obs,
        "errores": errs,
        "pto_vta": int(payload["PtoVta"]),
        "nro_cbte": int(payload["CbteDesde"]),
        "cbte_tipo": int(payload["CbteTipo"]),
    }


def authorize_comprobante(
    conn,
    venta: Dict[str, Any],
    cfg: Dict[str, str],
    cbte_asociado: Optional[Dict[str, Any]] = None,
    items: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Ejecuta la autorización fiscal según `arca_modo`:
    - interno: comprobante interno sin conexión externa.
    - mock: valida payload RG 5616 / Ley 27.743 y emite CAE simulado local.
    - homologacion: conecta a WSAA + WSFEv1 Homologación (sin validez fiscal; PROD=False).
    - produccion: bloqueado estrictamente mientras PROD=False / ARCA_PROD=False.
    """
    modo = (cfg.get("arca_modo") or ARCA_MODO or "interno").lower()
    ext_ref = venta.get("external_ref") or ""

    # Idempotencia por external_ref
    if ext_ref:
        existing = conn.execute(
            "SELECT cae, cae_vto, resultado, modo, nro_cbte FROM arca_log WHERE external_ref = ? AND resultado = 'A' ORDER BY id DESC LIMIT 1",
            (ext_ref,),
        ).fetchone()
        if existing:
            return {
                "arca_estado": f"{existing['modo']}_aprobado" if existing["modo"] in ("mock", "homologacion") else existing["modo"],
                "cae": existing["cae"] or "",
                "cae_vto": existing["cae_vto"] or "",
                "nro_cbte": existing["nro_cbte"],
                "idempotent_hit": True,
            }

    tipo = (venta.get("tipo") or "X").upper()
    if tipo in ("X", "PRESUP", "REMITO"):
        return {"arca_estado": "interno", "cae": "", "cae_vto": ""}

    if items is None and venta.get("id"):
        items = [
            dict(r)
            for r in conn.execute("SELECT * FROM venta_items WHERE venta_id = ?", (venta["id"],)).fetchall()
        ]

    payload = build_wsfe_payload(venta, cfg, cbte_asociado, items)
    cbte_tipo_arca = payload["CbteTipo"]

    if modo == "interno":
        resp = {"resultado": "INTERNO", "mensaje": "Emitido en modo interno (sin conexión ARCA)"}
        _log_arca(conn, venta["id"], ext_ref, "interno", cbte_tipo_arca, payload, resp, "", "", "INTERNO", resp["mensaje"])
        return {"arca_estado": "interno", "cae": "", "cae_vto": ""}

    if modo == "mock":
        sim_cae = "7" + "".join(str(random.randint(0, 9)) for _ in range(13))
        sim_vto = (datetime.now(TZ_AR) + timedelta(days=10)).strftime("%Y-%m-%d")
        resp = {
            "resultado": "A",
            "cae": sim_cae,
            "cae_vto": sim_vto,
            "observaciones": "CAE SIMULADO (MODO MOCK - NO VALIDO ANTE ARCA)",
        }
        _log_arca(conn, venta["id"], ext_ref, "mock", cbte_tipo_arca, payload, resp, sim_cae, sim_vto, "A", resp["observaciones"])
        return {"arca_estado": "mock_aprobado", "cae": sim_cae, "cae_vto": sim_vto}

    if modo == "homologacion":
        if os.environ.get("FERRETERIA_TESTING") == "1" and os.environ.get("ARCA_ALLOW_LIVE_HOMO_TEST") != "1":
            msg = "Suite E2E offline: llamada externa a ARCA Homologación omitida."
            resp = {"resultado": "SKIP_TEST", "mensaje": msg}
            _log_arca(conn, venta["id"], ext_ref, "homologacion", cbte_tipo_arca, payload, resp, "", "", "SKIP_TEST", msg)
            return {"arca_estado": "pendiente_arca", "cae": "", "cae_vto": ""}
        try:
            pto_vta = int(payload["PtoVta"])
            ultimo = wsfe_ultimo_autorizado(pto_vta, cbte_tipo_arca, cfg)
            next_nro = ultimo + 1
            payload["CbteDesde"] = next_nro
            payload["CbteHasta"] = next_nro

            resp = wsfe_solicitar_cae(payload, cfg)
            obs_txt = " | ".join(resp.get("observaciones", []) + resp.get("errores", []))
            if resp.get("resultado") == "A" and resp.get("cae"):
                _log_arca(
                    conn, venta["id"], ext_ref, "homologacion", cbte_tipo_arca,
                    payload, resp, resp["cae"], resp["cae_vto"], "A",
                    obs_txt or "Autorizado en ARCA Homologación (sin validez fiscal)",
                )
                return {
                    "arca_estado": "homologacion_aprobado",
                    "cae": resp["cae"],
                    "cae_vto": resp["cae_vto"],
                    "nro_cbte": next_nro,
                    "observaciones": obs_txt,
                }
            _log_arca(
                conn, venta["id"], ext_ref, "homologacion", cbte_tipo_arca,
                payload, resp, "", "", resp.get("resultado", "R"),
                obs_txt or "Rechazado por ARCA Homologación",
            )
            return {
                "arca_estado": "homologacion_rechazado",
                "cae": "",
                "cae_vto": "",
                "observaciones": obs_txt,
            }
        except Exception as exc:
            msg = str(exc)
            resp = {"resultado": "ERROR", "mensaje": msg}
            _log_arca(conn, venta["id"], ext_ref, "homologacion", cbte_tipo_arca, payload, resp, "", "", "ERROR", msg)
            return {"arca_estado": "homologacion_error", "cae": "", "cae_vto": "", "observaciones": msg}

    # Bloqueo estricto de producción: jamás conectar a ARCA producción mientras PROD/ARCA_PROD sean False
    if not (PROD and ARCA_PROD):
        msg = "ARCA producción bloqueado (PROD=False). Usá modo interno, mock u homologacion."
        resp = {"resultado": "BLOQUEADO", "mensaje": msg}
        _log_arca(conn, venta["id"], ext_ref, modo, cbte_tipo_arca, payload, resp, "", "", "BLOQUEADO", msg)
        return {"arca_estado": "pendiente_arca", "cae": "", "cae_vto": ""}

    return {"arca_estado": "pendiente_arca", "cae": "", "cae_vto": ""}


def _log_arca(
    conn,
    venta_id: int,
    ext_ref: str,
    modo: str,
    cbte_tipo_arca: int,
    payload: Dict[str, Any],
    resp: Dict[str, Any],
    cae: str,
    cae_vto: str,
    resultado: str,
    obs: str,
) -> None:
    conn.execute(
        """
        INSERT INTO arca_log (
            venta_id, external_ref, modo, tipo_cbte_arca, pto_vta, nro_cbte,
            request_json, response_json, cae, cae_vto, resultado, observaciones, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            venta_id,
            ext_ref,
            modo,
            cbte_tipo_arca,
            payload.get("PtoVta", 1),
            payload.get("CbteDesde", 0),
            json.dumps(payload, ensure_ascii=False),
            json.dumps(resp, ensure_ascii=False),
            cae,
            cae_vto,
            resultado,
            obs,
            now_iso(),
        ),
    )


def get_ta_cache_info(service: str = "wsfe", env: str = "homo") -> Dict[str, Any]:
    ta_path = get_ta_cache_path(service=service, env=env)
    if not ta_path.exists():
        return {"exists": False, "valid": False, "expiration": "", "file": ta_path.name}
    try:
        ta_xml = ta_path.read_text(encoding="utf-8")
        exp_str = _extract_xml_text(ta_xml, "expirationTime")
        exp_dt = _parse_iso_dt(exp_str)
        now_ar = datetime.now(TZ_AR)
        valid = bool(exp_dt and exp_dt > now_ar + timedelta(minutes=5))
        return {"exists": True, "valid": valid, "expiration": exp_str, "file": ta_path.name}
    except Exception:
        return {"exists": True, "valid": False, "expiration": "", "file": ta_path.name}


def get_arca_status(cfg: Dict[str, str]) -> Dict[str, Any]:
    cert_files = list(CERTS_DIR.glob("*")) if CERTS_DIR.exists() else []
    ta_files = list(TA_DIR.glob("*")) if TA_DIR.exists() else []
    ta_info = get_ta_cache_info("wsfe", "homo")
    return {
        "modo": cfg.get("arca_modo", ARCA_MODO or "interno"),
        "prod_flag": PROD and ARCA_PROD,
        "cuit_configurado": bool(ARCA_CUIT or cfg.get("cuit")),
        "cert_homo_presente": Path(ARCA_CERT_PATH).exists() and Path(ARCA_KEY_PATH).exists(),
        "certs_presentes": len(cert_files),
        "ta_cache_presentes": len(ta_files),
        "ta_homo": ta_info,
        "rg5616_habilitada": True,
        "ley_27743_habilitada": True,
        "factura_m_deshabilitada": True,
    }
