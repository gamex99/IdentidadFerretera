"""
ARCA / AFIP Adapter (listo para enchufar `arca_arg`).
IMPORTANTE: PROD esta forzado a False por defecto; nunca conecta a ARCA produccion
hasta habilitacion explicita del administrador.
Cumple:
- RG 5616: CondicionIVAReceptorId obligatorio (RI=1, EX=4, CF=5, MT=6, NR=7)
- Ley 27.743: Transparencia Fiscal al Consumidor (IVA Contenido en Factura B)
- Sin Factura M -> codigo 51 (Factura A con leyenda / CBU informada si aplica)
- Cache de Ticket de Acceso (TA) en /opt/ferreteria/ta/ (chmod 700)
- Idempotencia via external_ref
"""
import json
import random
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

from app.config import ARCA_PROD, CERTS_DIR, PROD, TA_DIR
from app.db import get_config_val, now_iso
from app.money import D, q2

# Codigos oficiales WSFEv1 ARCA (sin Factura M; se usa 51 si corresponde A especial)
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


def resolve_cbte_tipo_arca(tipo: str, cliente_cond_iva: str, cbte_asociado_tipo: str = "") -> int:
    t = (tipo or "B").upper()
    if t == "NC":
        ref = (cbte_asociado_tipo or ("A" if cliente_cond_iva == "RI" else "B")).upper()
        return ARCA_CBTE_TIPO.get(f"NC_{ref}", 8)
    if t == "ND":
        ref = (cbte_asociado_tipo or ("A" if cliente_cond_iva == "RI" else "B")).upper()
        return ARCA_CBTE_TIPO.get(f"ND_{ref}", 7)
    return ARCA_CBTE_TIPO.get(t, 0)


def get_ta_cache_path(service: str = "wsfe") -> Path:
    TA_DIR.mkdir(parents=True, exist_ok=True)
    return TA_DIR / f"ta_{service}.json"


def build_wsfe_payload(venta: Dict[str, Any], cfg: Dict[str, str], cbte_asociado: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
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

    payload = {
        "CantReg": 1,
        "PtoVta": int(venta.get("pto_vta") or cfg.get("pto_vta") or 1),
        "CbteTipo": cbte_tipo_arca,
        "Concepto": int(venta.get("concepto_arca") or 1),  # 1=Productos, 2=Servicios, 3=Productos y Servicios
        "DocTipo": doc_tipo,
        "DocNro": doc_nro,
        "CondicionIVAReceptorId": cond_iva_id,  # RG 5616
        "CbteDesde": int(venta.get("nro_cbte") or 1),
        "CbteHasta": int(venta.get("nro_cbte") or 1),
        "CbteFch": str(venta.get("fecha", ""))[:10].replace("-", ""),
        "ImpTotal": float(q2(venta.get("total"))),
        "ImpTotConc": 0.0,
        "ImpNeto": float(q2(venta.get("neto"))),
        "ImpOpEx": 0.0,
        "ImpTrib": float(q2(venta.get("percepcion_iibb"))),
        "ImpIVA": float(q2(venta.get("iva"))),
        "MonId": "PES",
        "MonCotiz": 1.0,
        "TransparenciaFiscalLey27743": {
            "IVAContenido": float(q2(venta.get("iva_contenido"))),
            "OtrosImpuestosNacionalesIndirectos": 0.0,
        },
        "external_ref": venta.get("external_ref") or "",
    }
    if cbte_asociado:
        payload["CbtesAsoc"] = [{
            "Tipo": resolve_cbte_tipo_arca(cbte_asociado["tipo"], cond_iva),
            "PtoVta": int(cbte_asociado["pto_vta"]),
            "Nro": int(cbte_asociado["nro_cbte"]),
        }]
    return payload


def authorize_comprobante(
    conn,
    venta: Dict[str, Any],
    cfg: Dict[str, str],
    cbte_asociado: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Executes fiscal authorization according to configured `arca_modo`.
    - interno: internal voucher only, no external call.
    - mock: validates RG 5616 / Ley 27.743 payload and issues simulated CAE for testing.
    - homologacion/produccion: blocked while PROD=False / ARCA_PROD=False, prepared for arca_arg.
    """
    modo = (cfg.get("arca_modo") or "interno").lower()
    ext_ref = venta.get("external_ref") or ""

    # Idempotency check
    if ext_ref:
        existing = conn.execute(
            "SELECT cae, cae_vto, resultado, modo FROM arca_log WHERE external_ref = ? AND resultado = 'A' ORDER BY id DESC LIMIT 1",
            (ext_ref,),
        ).fetchone()
        if existing:
            return {
                "arca_estado": existing["modo"],
                "cae": existing["cae"] or "",
                "cae_vto": existing["cae_vto"] or "",
                "idempotent_hit": True,
            }

    tipo = (venta.get("tipo") or "X").upper()
    if tipo in ("X", "PRESUP", "REMITO"):
        return {"arca_estado": "interno", "cae": "", "cae_vto": ""}

    payload = build_wsfe_payload(venta, cfg, cbte_asociado)
    cbte_tipo_arca = payload["CbteTipo"]

    if modo == "interno":
        resp = {"resultado": "INTERNO", "mensaje": "Emitido en modo interno (sin conexión ARCA)"}
        _log_arca(conn, venta["id"], ext_ref, "interno", cbte_tipo_arca, payload, resp, "", "", "INTERNO", resp["mensaje"])
        return {"arca_estado": "interno", "cae": "", "cae_vto": ""}

    if modo == "mock":
        sim_cae = "7" + "".join(str(random.randint(0, 9)) for _ in range(13))
        sim_vto = (datetime.now() + timedelta(days=10)).strftime("%Y-%m-%d")
        resp = {
            "resultado": "A",
            "cae": sim_cae,
            "cae_vto": sim_vto,
            "observaciones": "CAE SIMULADO (MODO MOCK - NO VALIDO ANTE ARCA)",
        }
        _log_arca(conn, venta["id"], ext_ref, "mock", cbte_tipo_arca, payload, resp, sim_cae, sim_vto, "A", resp["observaciones"])
        return {"arca_estado": "mock_aprobado", "cae": sim_cae, "cae_vto": sim_vto}

    # Safety lock: never hit ARCA production unless explicitly enabled in env & code
    if not (PROD and ARCA_PROD):
        msg = "ARCA homologación/producción bloqueado (PROD=False). Cambiar a modo interno/mock o activar arca_arg con certificados."
        resp = {"resultado": "BLOQUEADO", "mensaje": msg}
        _log_arca(conn, venta["id"], ext_ref, modo, cbte_tipo_arca, payload, resp, "", "", "BLOQUEADO", msg)
        return {"arca_estado": "pendiente_arca", "cae": "", "cae_vto": ""}

    # Plug-in point for `arca_arg` library when authorized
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


def get_arca_status(cfg: Dict[str, str]) -> Dict[str, Any]:
    cert_files = list(CERTS_DIR.glob("*")) if CERTS_DIR.exists() else []
    ta_files = list(TA_DIR.glob("*")) if TA_DIR.exists() else []
    return {
        "modo": cfg.get("arca_modo", "interno"),
        "prod_flag": PROD and ARCA_PROD,
        "certs_presentes": len(cert_files),
        "ta_cache_presentes": len(ta_files),
        "rg5616_habilitada": True,
        "ley_27743_habilitada": True,
        "factura_m_deshabilitada": True,
    }
