import json
import os
import secrets
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

from app.accounting import asiento_nc, asiento_venta
from app.arca_adapter import authorize_comprobante
from app.auth import get_client_ip, log_audit, require_csrf, require_roles, require_user
from app.config import TELEGRAM_BOT_TOKEN
from app.db import (
    CajaGuardError,
    TZ_AR,
    atomic_tx,
    get_caja_status,
    get_config_map,
    get_config_val,
    get_db,
    get_db_version,
    next_number,
    now_iso,
    require_caja_abierta_hoy,
    today_iso,
)
from app.money import D, ZERO, calc_costo_ars, calc_item_totals, calc_percepcion, calc_recargo, fmt_ars, q2, q3
from app.pdf_service import generate_cierre_z_pdf, generate_venta_pdf_80mm, generate_venta_pdf_a4
from app.telegram_notify import send_telegram
from app.validators import (
    VALID_UNIDADES,
    VALID_UNIDADES_VENTA,
    clean_text,
    parse_iva_alicuota,
    parse_money,
    parse_percent,
    parse_qty,
    validate_code,
    validate_date_order,
    validate_iso_date,
)

router = APIRouter(prefix="/api", tags=["ventas"])


class VentaItemIn(BaseModel):
    producto_id: Optional[int] = None
    presentacion_id: Optional[int] = None
    codigo: str = ""
    descripcion: str = ""
    es_servicio: bool = False
    unidad: str = "U"
    factor_conversion: str = "1"
    cantidad: str = "1"
    precio_unitario: Optional[str] = None
    desc_pct: str = "0"
    iva_alicuota: Optional[str] = None


class VentaPagoIn(BaseModel):
    medio: str
    monto: str
    recargo_pct: Optional[str] = None
    cuenta_tesoreria_id: Optional[int] = None
    voucher_codigo: str = ""
    referencia: str = ""
    cheque: Optional[Dict[str, Any]] = None


class VentaCreateIn(BaseModel):
    tipo: str = "B"
    cliente_id: Optional[int] = None
    lista_precio: int = 1
    transporte: str = ""
    desc_global_pct: str = "0"
    percepcion_iibb_pct: str = "0"
    observaciones: str = ""
    reservar: bool = False
    dias_validez: int = 15
    fecha_vto: Optional[str] = None
    override_limite_credito: bool = False
    remanente_a_cta_cte: bool = False
    external_ref: Optional[str] = None
    origen_documento_id: Optional[int] = None
    items: List[VentaItemIn]
    pagos: List[VentaPagoIn] = []


class DevolucionItemIn(BaseModel):
    venta_item_id: int
    cantidad: str


class DevolucionIn(BaseModel):
    venta_id: int
    items: List[DevolucionItemIn]
    destino: str = "efectivo"
    motivo: str = ""


class AnularVentaIn(BaseModel):
    motivo: str = ""


class CajaAbrirIn(BaseModel):
    monto_inicial: str = "0"
    observaciones: str = ""


class CajaMovIn(BaseModel):
    tipo: str
    monto: str
    concepto: str


class CajaCerrarIn(BaseModel):
    saldo_contado: str
    observaciones: str = ""


def _resolve_cuenta(conn, medio: str, requested_id: Optional[int]) -> Optional[int]:
    if requested_id:
        return requested_id
    if medio == "efectivo":
        row = conn.execute("SELECT id FROM cuentas_tesoreria WHERE tipo = 'caja' AND activo = 1 ORDER BY id ASC LIMIT 1").fetchone()
    elif medio == "mp":
        row = conn.execute("SELECT id FROM cuentas_tesoreria WHERE tipo = 'billetera' AND activo = 1 ORDER BY id ASC LIMIT 1").fetchone()
    elif medio in ("transferencia", "debito", "credito"):
        row = conn.execute("SELECT id FROM cuentas_tesoreria WHERE tipo = 'banco' AND activo = 1 ORDER BY id ASC LIMIT 1").fetchone()
    else:
        return None
    return row["id"] if row else None


def _recalc_caja_totals(conn, caja_id: int) -> Dict[str, Any]:
    turno = conn.execute("SELECT * FROM caja_turnos WHERE id = ?", (caja_id,)).fetchone()
    if not turno:
        return {}
    teorico = q2(
        D(turno["monto_inicial"])
        + D(turno["total_ventas_efectivo"])
        + D(turno["total_cobranzas_ef"])
        + D(turno["total_ingresos"])
        - D(turno["total_retiros"])
    )
    conn.execute("UPDATE caja_turnos SET saldo_teorico = ? WHERE id = ?", (str(teorico), caja_id))
    return dict(conn.execute("SELECT * FROM caja_turnos WHERE id = ?", (caja_id,)).fetchone())


def _caja_payment_breakdown(conn, caja_id: int) -> Dict[str, str]:
    totals: Dict[str, Decimal] = {}
    for r in conn.execute(
        """
        SELECT vp.medio, vp.monto, vp.recargo_monto
        FROM venta_pagos vp
        JOIN ventas v ON v.id = vp.venta_id
        WHERE v.caja_turno_id = ? AND v.estado = 'confirmada' AND v.tipo IN ('A','B','C','X')
        """,
        (caja_id,),
    ).fetchall():
        m = str(r["medio"] or "otro").lower()
        totals[m] = q2(totals.get(m, ZERO) + D(r["monto"]) + D(r["recargo_monto"]))
    for r in conn.execute(
        """
        SELECT rm.medio, rm.monto
        FROM recibo_medios rm
        JOIN recibos_cobranza rc ON rc.id = rm.recibo_id
        WHERE rc.caja_turno_id = ? AND rc.estado = 'emitido'
        """,
        (caja_id,),
    ).fetchall():
        m = str(r["medio"] or "otro").lower()
        totals[m] = q2(totals.get(m, ZERO) + D(r["monto"]))
    return {k: str(v) for k, v in sorted(totals.items()) if v > ZERO}


@router.get("/pos/init")
def pos_init(user: Dict = Depends(require_user)):
    with get_db() as conn:
        cfg = get_config_map(conn)
        cf = conn.execute("SELECT * FROM clientes WHERE nombre = 'Consumidor Final' LIMIT 1").fetchone()
        if user["rol"] == "cajero":
            cuentas = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, nombre, tipo FROM cuentas_tesoreria WHERE activo = 1 ORDER BY id"
                ).fetchall()
            ]
        else:
            cuentas = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM cuentas_tesoreria WHERE activo = 1 ORDER BY id"
                ).fetchall()
            ]
        st = get_caja_status(conn)
        caja_dict = _recalc_caja_totals(conn, st["caja"]["id"]) if st["caja"] else None
        desglose = _caja_payment_breakdown(conn, st["caja"]["id"]) if st["caja"] else {}
        reservados = [
            dict(r)
            for r in conn.execute(
                "SELECT id, numero_completo, fecha, cliente_nombre, total FROM ventas WHERE estado = 'reservada' ORDER BY id DESC LIMIT 20"
            ).fetchall()
        ]
        try:
            recargos = json.loads(cfg.get("recargos_medios_pago") or "{}")
        except Exception:
            recargos = {}
    return {
        "cliente_default": dict(cf) if cf else None,
        "cuentas_tesoreria": cuentas,
        "caja_abierta": caja_dict,
        "caja_estado": st["estado"],
        "caja_es_dia_anterior": st["es_dia_anterior"],
        "caja_fecha_apertura_ar": st["fecha_apertura_ar"],
        "hoy_ar": st["hoy_ar"],
        "desglose_medios": desglose,
        "reservados": reservados,
        "recargos_medios_pago": recargos,
        "pto_vta": int(cfg.get("pto_vta") or 1),
        "condicion_iva_emisor": cfg.get("condicion_iva_emisor", "RI"),
        "arca_modo": cfg.get("arca_modo", "interno"),
        "cajero_edita_precio_servicio": cfg.get("cajero_edita_precio_servicio", "1") == "1",
    }


_POS_CACHE_VER: Tuple[int, int, int] = (0, 0, 0)
_POS_CACHE_BYTES: bytes = b""


@router.get("/pos/cache")
def pos_cache(user: Dict = Depends(require_user)):
    """Lightweight version-cached snapshot of active clientes & productos/servicios for 0ms client-side search."""
    global _POS_CACHE_VER, _POS_CACHE_BYTES
    ver = get_db_version()
    if _POS_CACHE_BYTES and ver == _POS_CACHE_VER:
        return Response(content=_POS_CACHE_BYTES, media_type="application/json")

    with get_db() as conn:
        clientes = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, codigo, nombre, cuit_dni, condicion_iva, condicion_iva_id,
                       lista_default, limite_credito, saldo_cc, whatsapp
                FROM clientes
                WHERE activo = 1
                ORDER BY CASE WHEN LOWER(nombre) = 'consumidor final' THEN 0 ELSE 1 END, nombre ASC
                """
            ).fetchall()
        ]
        pres_map: Dict[int, List[Dict[str, Any]]] = {}
        for pr in conn.execute(
            """
            SELECT id, producto_id, nombre, unidad, factor_conversion, codigo_barras, precio_override
            FROM producto_presentaciones
            WHERE activo = 1
            ORDER BY id ASC
            """
        ).fetchall():
            pd = dict(pr)
            pres_map.setdefault(pd["producto_id"], []).append(pd)

        productos = []
        for r in conn.execute(
            """
            SELECT p.id, p.codigo, p.codigo_barras, p.codigo_proveedor, p.nombre, p.descripcion,
                   p.tipo_item, p.unidad, p.permite_decimal, p.stock, p.stock_minimo,
                   p.precio_l1, p.precio_l2, p.precio_l3, p.iva_alicuota,
                   COALESCE(u.codigo, '') AS ubicacion_codigo,
                   COALESCE(m.nombre, '') AS marca_nombre,
                   COALESCE(c.nombre, '') AS categoria_nombre
            FROM productos p
            LEFT JOIN ubicaciones u ON u.id = p.ubicacion_id
            LEFT JOIN marcas m ON m.id = p.marca_id
            LEFT JOIN categorias c ON c.id = p.categoria_id
            WHERE p.activo = 1
            ORDER BY p.nombre ASC
            """
        ).fetchall():
            d = dict(r)
            d["producto_id"] = d["id"]
            d["presentacion_id"] = None
            d["factor_conversion"] = "1.000"
            d["es_servicio"] = (d.get("tipo_item") or "producto") == "servicio"
            d["presentaciones"] = pres_map.get(d["id"], [])
            productos.append(d)
    payload_bytes = json.dumps({"clientes": clientes, "productos": productos}, ensure_ascii=False).encode("utf-8")
    _POS_CACHE_VER = get_db_version()
    _POS_CACHE_BYTES = payload_bytes
    return Response(content=payload_bytes, media_type="application/json")


@router.post("/ventas")
def create_venta(
    body: VentaCreateIn,
    request: Request,
    user: Dict = Depends(require_user),
    _csrf: Dict = Depends(require_csrf),
):
    if not body.items:
        raise HTTPException(status_code=400, detail="Agregá al menos un producto al comprobante.")

    tipo = clean_text(body.tipo or "B", field="Tipo comprobante", max_len=10, required=True).upper()
    if tipo not in ("A", "B", "C", "X", "PRESUP", "REMITO"):
        raise HTTPException(status_code=400, detail="Tipo de comprobante inválido.")

    dg_pct = parse_percent(body.desc_global_pct, field="Descuento global (%)", min_val=ZERO, max_val=Decimal("100"), default=ZERO)
    perc_pct = parse_percent(body.percepcion_iibb_pct, field="Percepción IIBB (%)", min_val=ZERO, max_val=Decimal("100"), default=ZERO)
    transporte = clean_text(body.transporte, field="Transporte", max_len=120)
    observaciones = clean_text(body.observaciones, field="Observaciones", max_len=400)
    dias_validez = int(body.dias_validez)
    if dias_validez < 0 or dias_validez > 365:
        raise HTTPException(status_code=400, detail="Días de validez debe estar entre 0 y 365.")

    now = now_iso()
    today = today_iso()
    if body.fecha_vto:
        fecha_vto_override = validate_iso_date(body.fecha_vto, field="Fecha de vencimiento", required=True)
        validate_date_order(today, fecha_vto_override, "Fecha emisión", "Fecha vencimiento")
    else:
        fecha_vto_override = ""

    ext_ref = clean_text(body.external_ref, field="Referencia externa", max_len=80) or f"V-{secrets.token_hex(8)}"

    with atomic_tx() as conn:
        dup = conn.execute("SELECT id FROM ventas WHERE external_ref = ?", (ext_ref,)).fetchone()
        if dup:
            existing = conn.execute("SELECT * FROM ventas WHERE id = ?", (dup["id"],)).fetchone()
            return {"ok": True, "venta": dict(existing), "idempotent": True}

        cfg = get_config_map(conn)
        usd = D(cfg.get("cotizacion_usd", "1200.00"))
        pto_vta = int(cfg.get("pto_vta") or 1)
        allow_neg_stock = cfg.get("stock_negativo_permitido", "0") == "1"
        try:
            recargos_cfg = json.loads(cfg.get("recargos_medios_pago") or "{}")
        except Exception:
            recargos_cfg = {}

        cli = None
        if body.cliente_id:
            cli = conn.execute("SELECT * FROM clientes WHERE id = ? AND activo = 1", (body.cliente_id,)).fetchone()
        if not cli:
            cli = conn.execute("SELECT * FROM clientes WHERE nombre = 'Consumidor Final' LIMIT 1").fetchone()
        if not cli:
            raise HTTPException(status_code=400, detail="Cliente no encontrado.")

        if tipo == "A" and cli["condicion_iva"] not in ("RI", "MT"):
            raise HTTPException(status_code=400, detail="Factura A requiere cliente Responsable Inscripto o Monotributo.")

        lista = int(body.lista_precio)
        if lista not in (1, 2, 3):
            raise HTTPException(status_code=400, detail="Lista de precios inválida (1, 2 o 3).")
        price_col = f"precio_l{lista}"

        calc_items = []
        neto_sum = ZERO
        iva_sum = ZERO
        total_items_sum = ZERO
        can_edit_serv_price = user["rol"] in ("admin", "encargado") or cfg.get("cajero_edita_precio_servicio", "1") == "1"

        for idx, raw_it in enumerate(body.items, start=1):
            desc_it_pct = parse_percent(raw_it.desc_pct, field=f"Descuento ítem #{idx} (%)", min_val=ZERO, max_val=Decimal("100"), default=ZERO)
            prod = None
            pres = None
            es_serv = bool(raw_it.es_servicio)
            factor = q3(parse_qty(raw_it.factor_conversion or "1", field=f"Factor ítem #{idx}", permite_decimal=True, allow_zero=False))

            if raw_it.producto_id:
                prod = conn.execute("SELECT * FROM productos WHERE id = ? AND activo = 1", (raw_it.producto_id,)).fetchone()
                if not prod:
                    raise HTTPException(status_code=404, detail=f"Producto ID {raw_it.producto_id} no encontrado.")
                is_cat_serv = (prod["tipo_item"] or "producto") == "servicio"
                # Server-authoritative item type and factor (client cannot bypass stock deduction)
                es_serv = is_cat_serv
                factor = Decimal("1")
                perm_dec = True if is_cat_serv else bool(prod["permite_decimal"])
                if raw_it.presentacion_id and not is_cat_serv:
                    pres = conn.execute(
                        "SELECT * FROM producto_presentaciones WHERE id = ? AND producto_id = ? AND activo = 1",
                        (raw_it.presentacion_id, prod["id"]),
                    ).fetchone()
                    if not pres:
                        raise HTTPException(status_code=404, detail=f"Presentación ID {raw_it.presentacion_id} no encontrada.")
                    factor = q3(pres["factor_conversion"])
                    perm_dec = False

                qty = q3(parse_qty(raw_it.cantidad, field=f"Cantidad de '{prod['nombre']}'", permite_decimal=perm_dec, allow_zero=False))

                if is_cat_serv and raw_it.precio_unitario not in (None, "") and can_edit_serv_price:
                    pu = q2(parse_money(raw_it.precio_unitario, field=f"Precio servicio #{idx}", allow_zero=False))
                elif pres and pres["precio_override"]:
                    pu = q2(pres["precio_override"])
                elif pres:
                    pu = q2(D(prod[price_col]) * factor)
                else:
                    pu = q2(prod[price_col])
                iva_aliq = D(prod["iva_alicuota"])
                costo_hist = ZERO if is_cat_serv else calc_costo_ars(prod["costo_neto"], prod["moneda_costo"], usd)
                cod = prod["codigo"]
                default_desc = f"{prod['nombre']} [{pres['nombre']}]" if pres else prod["nombre"]
                edited_desc = clean_text(raw_it.descripcion, field=f"Descripción ítem #{idx}", max_len=250, required=False)
                desc = edited_desc if edited_desc else default_desc
                uni = pres["unidad"] if pres else prod["unidad"]

                unidades_a_descontar = q3(qty * factor)
                if not is_cat_serv and not body.reservar and tipo != "PRESUP" and not allow_neg_stock:
                    if D(prod["stock"]) < unidades_a_descontar:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Stock insuficiente para {prod['nombre']} (disp: {prod['stock']} {prod['unidad']}, req: {unidades_a_descontar}).",
                        )
            else:
                desc = clean_text(raw_it.descripcion, field=f"Descripción ítem manual #{idx}", max_len=250, required=True)
                if len(desc) < 3:
                    raise HTTPException(status_code=400, detail=f"Ítem #{idx}: la descripción debe tener al menos 3 caracteres.")
                if raw_it.precio_unitario is None or str(raw_it.precio_unitario).strip() == "":
                    raise HTTPException(status_code=400, detail=f"Ítem #{idx}: precio unitario en ARS requerido.")
                qty = q3(parse_qty(raw_it.cantidad, field=f"Cantidad ítem #{idx}", permite_decimal=True, allow_zero=False))
                pu = q2(parse_money(raw_it.precio_unitario, field=f"Precio ítem #{idx}", allow_zero=False))
                iva_aliq = parse_iva_alicuota(raw_it.iva_alicuota if raw_it.iva_alicuota is not None else "21", field=f"IVA ítem #{idx}")
                costo_hist = ZERO
                default_cod = "SERV" if es_serv else "MANUAL"
                cod = validate_code(raw_it.codigo or default_cod, field=f"Código ítem #{idx}", required=True).upper()
                uni = clean_text(raw_it.unidad or ("SERV" if es_serv else "U"), field=f"Unidad ítem #{idx}", max_len=10, required=True).upper()
                if uni not in VALID_UNIDADES_VENTA:
                    raise HTTPException(status_code=400, detail=f"Ítem #{idx}: unidad '{uni}' inválida. Permitidas: {', '.join(sorted(VALID_UNIDADES_VENTA))}.")

            t = calc_item_totals(qty, pu, desc_it_pct, iva_aliq, tipo)
            neto_sum = q2(neto_sum + t["subtotal_neto"])
            iva_sum = q2(iva_sum + t["iva_monto"])
            total_items_sum = q2(total_items_sum + t["subtotal_total"])

            calc_items.append({
                "producto_id": prod["id"] if prod else None,
                "presentacion_id": pres["id"] if pres else None,
                "codigo": cod,
                "descripcion": desc,
                "es_servicio": 1 if es_serv else 0,
                "unidad": uni,
                "factor_conversion": str(factor),
                "cantidad": str(t["cantidad"]),
                "precio_unitario": str(t["precio_unitario"]),
                "costo_unitario_hist": str(costo_hist),
                "desc_pct": str(t["desc_pct"]),
                "desc_monto": str(t["desc_monto"]),
                "iva_alicuota": str(t["iva_alicuota"]),
                "subtotal_neto": str(t["subtotal_neto"]),
                "iva_monto": str(t["iva_monto"]),
                "subtotal_total": str(t["subtotal_total"]),
            })

        # Concepto ARCA: 1=Productos, 2=Servicios, 3=Productos y Servicios
        has_serv = any(it["es_servicio"] == 1 for it in calc_items)
        has_prod = any(it["es_servicio"] == 0 for it in calc_items)
        concepto_arca = 3 if (has_serv and has_prod) else (2 if has_serv else 1)

        dg_monto = q2(total_items_sum * dg_pct / Decimal("100"))
        base_tras_desc = q2(total_items_sum - dg_monto)
        if base_tras_desc < ZERO:
            raise HTTPException(status_code=400, detail="El total del comprobante no puede ser negativo.")

        if total_items_sum > ZERO and dg_monto > ZERO:
            ratio = base_tras_desc / total_items_sum
            neto_final = q2(neto_sum * ratio)
            iva_final = q2(base_tras_desc - neto_final) if tipo in ("A", "B") else ZERO
        else:
            neto_final = neto_sum
            iva_final = iva_sum

        perc_iibb = calc_percepcion(neto_final, perc_pct)
        base_a_cobrar = q2(base_tras_desc + perc_iibb)

        recargo_total = ZERO
        voucher_monto_total = ZERO
        voucher_id_used = None
        pagos_preparados = []
        override_used = False

        is_fiscal_or_sale = (not body.reservar) and (tipo in ("A", "B", "C", "X"))

        if is_fiscal_or_sale:
            if not body.pagos:
                raise HTTPException(status_code=400, detail="Indicá al menos un medio de pago.")

            suma_base_pagos = ZERO
            cta_cte_monto = ZERO
            voucher_spent: Dict[int, Decimal] = {}
            for pidx, p in enumerate(body.pagos, start=1):
                medio = clean_text(p.medio, field=f"Medio pago #{pidx}", max_len=20, required=True).lower()
                if medio not in ("efectivo", "debito", "credito", "transferencia", "mp", "cta_cte", "cheque", "voucher"):
                    raise HTTPException(status_code=400, detail=f"Medio de pago inválido: {medio}")
                monto_p = q2(parse_money(p.monto, field=f"Monto pago #{pidx}", allow_zero=False))
                suma_base_pagos = q2(suma_base_pagos + monto_p)

                if user["rol"] in ("admin", "encargado") and p.recargo_pct not in (None, ""):
                    rpct = parse_percent(p.recargo_pct, field=f"Recargo pago #{pidx}", min_val=ZERO, max_val=Decimal("100"))
                else:
                    rpct = D(recargos_cfg.get(medio, 0))
                rmonto = calc_recargo(monto_p, rpct)
                recargo_total = q2(recargo_total + rmonto)

                v_id = None
                ch_clean = None
                if medio == "voucher":
                    v_cod = validate_code(p.voucher_codigo, field="Código de voucher", required=True).upper()
                    v_row = conn.execute(
                        "SELECT * FROM vouchers WHERE UPPER(codigo) = ? AND estado = 'activo'",
                        (v_cod,),
                    ).fetchone()
                    if not v_row:
                        raise HTTPException(status_code=400, detail="Voucher inválido o inactivo.")
                    if v_row["fecha_vto"] and str(v_row["fecha_vto"])[:10] < today:
                        raise HTTPException(status_code=400, detail="El voucher se encuentra vencido.")
                    v_id = v_row["id"]
                    new_v_spent = q2(voucher_spent.get(v_id, ZERO) + monto_p)
                    if D(v_row["saldo_disponible"]) < new_v_spent:
                        raise HTTPException(status_code=400, detail=f"Saldo insuficiente en voucher ({v_row['saldo_disponible']}).")
                    voucher_spent[v_id] = new_v_spent
                    voucher_id_used = v_id
                    voucher_monto_total = q2(voucher_monto_total + monto_p)
                elif medio == "cta_cte":
                    if cli["nombre"] == "Consumidor Final":
                        raise HTTPException(status_code=400, detail="Consumidor Final no puede operar en Cuenta Corriente.")
                    cta_cte_monto = q2(cta_cte_monto + monto_p + rmonto)
                elif medio == "cheque":
                    ch = p.cheque or {}
                    f_em = validate_iso_date(ch.get("fecha_emision") or today, field="Fecha emisión cheque", required=True)
                    f_cob = validate_iso_date(ch.get("fecha_cobro") or today, field="Fecha cobro cheque", required=True)
                    validate_date_order(f_em, f_cob, "Fecha emisión cheque", "Fecha cobro cheque")
                    ch_clean = {
                        "banco": clean_text(ch.get("banco") or "Banco", field="Banco cheque", max_len=80, required=True),
                        "numero": validate_code(ch.get("numero") or "S/N", field="Número cheque", required=True),
                        "cuit_librador": clean_text(ch.get("cuit_librador") or "", max_len=20),
                        "librador_nombre": clean_text(ch.get("librador_nombre") or "", max_len=120),
                        "fecha_emision": f_em,
                        "fecha_cobro": f_cob,
                    }

                pagos_preparados.append({
                    "medio": medio,
                    "monto": monto_p,
                    "recargo_pct": q2(rpct),
                    "recargo_monto": rmonto,
                    "cuenta_tesoreria_id": p.cuenta_tesoreria_id,
                    "voucher_id": v_id,
                    "referencia": clean_text(p.referencia, field="Referencia pago", max_len=120),
                    "cheque": ch_clean,
                })

            faltante = q2(base_a_cobrar - suma_base_pagos)
            if faltante > Decimal("0.05"):
                if body.remanente_a_cta_cte:
                    if cli["nombre"] == "Consumidor Final":
                        raise HTTPException(status_code=400, detail="Consumidor Final no puede enviar remanente a Cuenta Corriente.")
                    pagos_preparados.append({
                        "medio": "cta_cte",
                        "monto": faltante,
                        "recargo_pct": ZERO,
                        "recargo_monto": ZERO,
                        "cuenta_tesoreria_id": None,
                        "voucher_id": None,
                        "referencia": "Remanente a Cta. Cte.",
                        "cheque": None,
                    })
                    cta_cte_monto = q2(cta_cte_monto + faltante)
                else:
                    raise HTTPException(
                        status_code=400,
                        detail=f"La suma de pagos ({suma_base_pagos}) no cubre el subtotal a cobrar ({base_a_cobrar}). Faltan ${faltante}.",
                    )
            elif faltante < Decimal("-0.05"):
                raise HTTPException(
                    status_code=400,
                    detail=f"La suma de pagos ({suma_base_pagos}) supera el subtotal a cobrar ({base_a_cobrar}).",
                )

            if cta_cte_monto > ZERO:
                limite = q2(cli["limite_credito"])
                saldo_proyectado = q2(D(cli["saldo_cc"]) + cta_cte_monto)
                if limite > ZERO and saldo_proyectado > limite:
                    if body.override_limite_credito and user["rol"] in ("admin", "encargado"):
                        override_used = True
                    else:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Límite de crédito excedido para {cli['nombre']} (Límite: ${limite}, Saldo proyectado: ${saldo_proyectado}). Solo admin/encargado puede autorizar override.",
                        )

        total_final = q2(base_a_cobrar + recargo_total)
        if total_final < ZERO:
            raise HTTPException(status_code=400, detail="Total final inválido.")
        iva_contenido = iva_final if tipo == "B" else ZERO

        estado = "reservada" if body.reservar else ("pendiente" if tipo in ("PRESUP", "REMITO") else "confirmada")
        num_key = f"cbte_{tipo}_{pto_vta}" if not body.reservar else "cbte_RESERVA"
        nro = next_number(conn, num_key)
        numero_completo = f"{tipo}-{pto_vta:04d}-{nro:08d}" if not body.reservar else f"RES-{nro:06d}"

        if fecha_vto_override:
            fecha_vto = fecha_vto_override
        else:
            dias_vto = dias_validez if tipo == "PRESUP" else int(cli["dias_plazo"] or 30)
            fecha_vto = (datetime.now(TZ_AR) + timedelta(days=max(0, dias_vto))).strftime("%Y-%m-%d")

        if not body.reservar and tipo != "PRESUP":
            caja = require_caja_abierta_hoy(conn)
            caja_id = caja["id"]
        else:
            caja_row = conn.execute("SELECT id FROM caja_turnos WHERE estado = 'abierta' ORDER BY id DESC LIMIT 1").fetchone()
            caja_id = caja_row["id"] if caja_row else None

        cur = conn.execute(
            """
            INSERT INTO ventas (
                tipo, pto_vta, nro_cbte, numero_completo, fecha, fecha_vto,
                cliente_id, cliente_nombre, cliente_cuit, cliente_cond_iva,
                vendedor_id, vendedor_nombre, lista_precio, transporte,
                subtotal, desc_global_pct, desc_global_monto, recargo_financiero,
                voucher_id, voucher_monto, neto, iva, iva_contenido, percepcion_iibb, total,
                estado, arca_estado, concepto_arca, external_ref, caja_turno_id, observaciones, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'interno', ?, ?, ?, ?, ?, ?)
            """,
            (
                tipo, pto_vta, nro, numero_completo, now, fecha_vto,
                cli["id"], cli["nombre"], cli["cuit_dni"], cli["condicion_iva"],
                user["id"], user["nombre"], lista, transporte,
                str(total_items_sum), str(q2(dg_pct)), str(dg_monto), str(recargo_total),
                voucher_id_used, str(voucher_monto_total), str(neto_final), str(iva_final),
                str(iva_contenido), str(perc_iibb), str(total_final),
                estado, concepto_arca, ext_ref, caja_id, observaciones, now, now,
            ),
        )
        venta_id = cur.lastrowid

        for it in calc_items:
            conn.execute(
                """
                INSERT INTO venta_items (
                    venta_id, producto_id, presentacion_id, codigo, descripcion, es_servicio, unidad, factor_conversion,
                    cantidad, cant_devuelta, precio_unitario, costo_unitario_hist,
                    desc_pct, desc_monto, iva_alicuota, subtotal_neto, iva_monto, subtotal_total
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '0.000', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    venta_id, it["producto_id"], it["presentacion_id"], it["codigo"], it["descripcion"],
                    it["es_servicio"], it["unidad"], it["factor_conversion"], it["cantidad"], it["precio_unitario"],
                    it["costo_unitario_hist"], it["desc_pct"], it["desc_monto"], it["iva_alicuota"],
                    it["subtotal_neto"], it["iva_monto"], it["subtotal_total"],
                ),
            )
            if it["producto_id"] and not it["es_servicio"] and not body.reservar and tipo != "PRESUP":
                prod_now = conn.execute("SELECT stock, costo_neto FROM productos WHERE id = ?", (it["producto_id"],)).fetchone()
                prev_s = D(prod_now["stock"])
                descuento_s = q3(D(it["cantidad"]) * D(it["factor_conversion"]))
                new_s = q3(prev_s - descuento_s)
                conn.execute("UPDATE productos SET stock = ?, updated_at = ? WHERE id = ?", (str(new_s), now, it["producto_id"]))
                conn.execute(
                    """
                    INSERT INTO movimientos_stock (producto_id, tipo, cantidad, stock_anterior, stock_nuevo, costo_unitario, referencia_tipo, referencia_id, motivo, usuario_id, created_at)
                    VALUES (?, 'venta', ?, ?, ?, ?, 'venta', ?, ?, ?, ?)
                    """,
                    (it["producto_id"], str(-descuento_s), str(prev_s), str(new_s), it["costo_unitario_hist"], venta_id, f"{numero_completo}", user["id"], now),
                )

        if body.origen_documento_id:
            conn.execute(
                "UPDATE ventas SET estado = 'convertida', updated_at = ? WHERE id = ? AND estado IN ('pendiente','reservada')",
                (now, body.origen_documento_id),
            )

        pagos_for_acc = []
        if is_fiscal_or_sale:
            ef_total_venta = ZERO
            otros_total_venta = ZERO
            for pp in pagos_preparados:
                medio = pp["medio"]
                monto_con_rec = q2(pp["monto"] + pp["recargo_monto"])
                cheque_id = None
                cuenta_id = _resolve_cuenta(conn, medio, pp["cuenta_tesoreria_id"])

                if medio == "cheque":
                    ch = pp["cheque"]
                    ch_cur = conn.execute(
                        """
                        INSERT INTO cheques (origen, banco, numero, cuit_librador, librador_nombre, importe, fecha_emision, fecha_cobro, estado, cliente_id, venta_id, observaciones, created_at, updated_at)
                        VALUES ('terceros', ?, ?, ?, ?, ?, ?, ?, 'en_cartera', ?, ?, ?, ?, ?)
                        """,
                        (
                            ch["banco"], ch["numero"],
                            ch["cuit_librador"] or cli["cuit_dni"],
                            ch["librador_nombre"] or cli["nombre"],
                            str(monto_con_rec), ch["fecha_emision"], ch["fecha_cobro"],
                            cli["id"], venta_id, f"Venta {numero_completo}", now, now,
                        ),
                    )
                    cheque_id = ch_cur.lastrowid
                    cuenta_id = None
                    otros_total_venta = q2(otros_total_venta + monto_con_rec)
                elif medio == "cta_cte":
                    cuenta_id = None
                    cli_cur = conn.execute("SELECT saldo_cc FROM clientes WHERE id = ?", (cli["id"],)).fetchone()
                    nuevo_saldo = q2(D(cli_cur["saldo_cc"]) + monto_con_rec)
                    conn.execute("UPDATE clientes SET saldo_cc = ?, updated_at = ? WHERE id = ?", (str(nuevo_saldo), now, cli["id"]))
                    conn.execute(
                        """
                        INSERT INTO cc_clientes (cliente_id, fecha, fecha_vto, tipo, comprobante_ref, venta_id, debe, haber, saldo_acumulado, saldo_pendiente_cbte, observacion, created_at)
                        VALUES (?, ?, ?, 'venta', ?, ?, ?, '0.00', ?, ?, ?, ?)
                        """,
                        (cli["id"], now, fecha_vto, numero_completo, venta_id, str(monto_con_rec), str(nuevo_saldo), str(monto_con_rec), f"Venta {numero_completo}", now),
                    )
                    otros_total_venta = q2(otros_total_venta + monto_con_rec)
                elif medio == "voucher":
                    cuenta_id = None
                    v_row = conn.execute("SELECT saldo_disponible FROM vouchers WHERE id = ?", (pp["voucher_id"],)).fetchone()
                    rem = q2(D(v_row["saldo_disponible"]) - pp["monto"])
                    st_v = "usado" if rem <= ZERO else "activo"
                    conn.execute("UPDATE vouchers SET saldo_disponible = ?, estado = ? WHERE id = ?", (str(max(ZERO, rem)), st_v, pp["voucher_id"]))
                    otros_total_venta = q2(otros_total_venta + monto_con_rec)
                else:
                    if cuenta_id:
                        cta = conn.execute("SELECT saldo FROM cuentas_tesoreria WHERE id = ? AND activo = 1", (cuenta_id,)).fetchone()
                        if not cta:
                            raise HTTPException(status_code=400, detail="Cuenta de tesorería inválida o inactiva.")
                        new_sal = q2(D(cta["saldo"]) + monto_con_rec)
                        conn.execute("UPDATE cuentas_tesoreria SET saldo = ? WHERE id = ?", (str(new_sal), cuenta_id))
                        conn.execute(
                            """
                            INSERT INTO tesoreria_movimientos (cuenta_id, fecha, tipo, monto, saldo_posterior, concepto, referencia_tipo, referencia_id, usuario_id, created_at)
                            VALUES (?, ?, 'ingreso', ?, ?, ?, 'venta', ?, ?, ?)
                            """,
                            (cuenta_id, now, str(monto_con_rec), str(new_sal), f"Venta {numero_completo} ({medio})", venta_id, user["id"], now),
                        )
                    if medio == "efectivo":
                        ef_total_venta = q2(ef_total_venta + monto_con_rec)
                    else:
                        otros_total_venta = q2(otros_total_venta + monto_con_rec)

                conn.execute(
                    """
                    INSERT INTO venta_pagos (venta_id, medio, monto, recargo_pct, recargo_monto, cuenta_tesoreria_id, cheque_id, voucher_id, referencia, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (venta_id, medio, str(pp["monto"]), str(pp["recargo_pct"]), str(pp["recargo_monto"]), cuenta_id, cheque_id, pp["voucher_id"], pp["referencia"], now),
                )
                pagos_for_acc.append({"medio": medio, "monto": str(pp["monto"]), "recargo_monto": str(pp["recargo_monto"])})

            if caja_id:
                c_now = conn.execute("SELECT total_ventas_efectivo, total_ventas_otros FROM caja_turnos WHERE id = ?", (caja_id,)).fetchone()
                conn.execute(
                    "UPDATE caja_turnos SET total_ventas_efectivo = ?, total_ventas_otros = ? WHERE id = ?",
                    (
                        str(q2(D(c_now["total_ventas_efectivo"]) + ef_total_venta)),
                        str(q2(D(c_now["total_ventas_otros"]) + otros_total_venta)),
                        caja_id,
                    ),
                )
                if ef_total_venta > ZERO:
                    conn.execute(
                        """
                        INSERT INTO caja_movimientos (caja_turno_id, tipo, medio, monto, concepto, referencia_tipo, referencia_id, usuario_id, created_at)
                        VALUES (?, 'venta', 'efectivo', ?, ?, 'venta', ?, ?, ?)
                        """,
                        (caja_id, str(ef_total_venta), f"Venta {numero_completo}", venta_id, user["id"], now),
                    )
                _recalc_caja_totals(conn, caja_id)

        venta_dict = dict(conn.execute("SELECT * FROM ventas WHERE id = ?", (venta_id,)).fetchone())

        if is_fiscal_or_sale:
            arca_res = authorize_comprobante(conn, venta_dict, cfg, items=calc_items)
            if arca_res.get("nro_cbte") and int(arca_res["nro_cbte"]) != int(venta_dict["nro_cbte"]):
                real_nro = int(arca_res["nro_cbte"])
                real_num_comp = f"{tipo}-{pto_vta:04d}-{real_nro:08d}"
                conn.execute(
                    "UPDATE ventas SET nro_cbte = ?, numero_completo = ?, arca_estado = ?, cae = ?, cae_vto = ? WHERE id = ?",
                    (real_nro, real_num_comp, arca_res["arca_estado"], arca_res["cae"], arca_res["cae_vto"], venta_id),
                )
                conn.execute(
                    "INSERT INTO numeradores (clave, ultimo_numero) VALUES (?, ?) ON CONFLICT(clave) DO UPDATE SET ultimo_numero = MAX(ultimo_numero, excluded.ultimo_numero)",
                    (num_key, real_nro),
                )
                venta_dict["nro_cbte"] = real_nro
                venta_dict["numero_completo"] = real_num_comp
                numero_completo = real_num_comp
            else:
                conn.execute(
                    "UPDATE ventas SET arca_estado = ?, cae = ?, cae_vto = ? WHERE id = ?",
                    (arca_res["arca_estado"], arca_res["cae"], arca_res["cae_vto"], venta_id),
                )
            venta_dict["arca_estado"] = arca_res["arca_estado"]
            venta_dict["cae"] = arca_res["cae"]
            venta_dict["cae_vto"] = arca_res["cae_vto"]
            asiento_venta(conn, venta_dict, calc_items, pagos_for_acc, user["id"])

        audit_meta = {"numero": numero_completo, "total": str(total_final), "tipo": tipo}
        if override_used:
            audit_meta["override_limite_credito"] = True
            audit_meta["cliente_limite"] = cli["limite_credito"]
        log_audit(conn, user, "ventas", "create_override_credito" if override_used else "create", "ventas", venta_id, None, audit_meta, get_client_ip(request))

    return {"ok": True, "venta": venta_dict, "items": calc_items}


@router.post("/ventas/{venta_id}/anular")
def anular_venta(
    venta_id: int,
    body: AnularVentaIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    motivo = clean_text(body.motivo, field="Motivo de anulación", max_len=250) or "Anulación de comprobante"
    now = now_iso()
    today = today_iso()
    with atomic_tx() as conn:
        v = conn.execute("SELECT * FROM ventas WHERE id = ?", (venta_id,)).fetchone()
        if not v:
            raise HTTPException(status_code=404, detail="Comprobante no encontrado.")
        if v["estado"] == "anulada":
            raise HTTPException(status_code=400, detail="Este comprobante ya fue anulado previamente.")
        if v["tipo"] == "NC":
            raise HTTPException(status_code=400, detail="No se puede anular una Nota de Crédito directamente.")

        items = conn.execute("SELECT * FROM venta_items WHERE venta_id = ?", (venta_id,)).fetchall()
        # Restore remaining non-returned stock if it deducted stock
        if v["estado"] in ("confirmada", "pendiente") and v["tipo"] not in ("PRESUP",):
            for it in items:
                if it["producto_id"] and not (it["es_servicio"] if "es_servicio" in it.keys() else 0):
                    rest_qty = q3(D(it["cantidad"]) - D(it["cant_devuelta"]))
                    if rest_qty > ZERO:
                        p = conn.execute("SELECT stock, COALESCE(tipo_item,'producto') AS tipo_item FROM productos WHERE id = ?", (it["producto_id"],)).fetchone()
                        if p and p["tipo_item"] != "servicio":
                            prev_s = D(p["stock"])
                            reing = q3(rest_qty * D(it["factor_conversion"]))
                            new_s = q3(prev_s + reing)
                            conn.execute("UPDATE productos SET stock = ?, updated_at = ? WHERE id = ?", (str(new_s), now, it["producto_id"]))
                            conn.execute(
                                """
                                INSERT INTO movimientos_stock (producto_id, tipo, cantidad, stock_anterior, stock_nuevo, costo_unitario, referencia_tipo, referencia_id, motivo, usuario_id, created_at)
                                VALUES (?, 'devolucion', ?, ?, ?, ?, 'anulacion', ?, ?, ?, ?)
                                """,
                                (it["producto_id"], str(reing), str(prev_s), str(new_s), it["costo_unitario_hist"], venta_id, f"Anulación {v['numero_completo']}: {motivo}", user["id"], now),
                            )

        # Reverse Cta Cte balance if any Cta Cte payment was made
        cc_pagos = conn.execute(
            "SELECT monto, recargo_monto FROM venta_pagos WHERE venta_id = ? AND medio = 'cta_cte'",
            (venta_id,),
        ).fetchall()
        cc_sum = q2(sum((D(r["monto"]) + D(r["recargo_monto"]) for r in cc_pagos), ZERO))
        if cc_sum > ZERO and v["cliente_id"]:
            cli = conn.execute("SELECT saldo_cc FROM clientes WHERE id = ?", (v["cliente_id"],)).fetchone()
            if cli:
                ns = q2(D(cli["saldo_cc"]) - cc_sum)
                conn.execute("UPDATE clientes SET saldo_cc = ?, updated_at = ? WHERE id = ?", (str(ns), now, v["cliente_id"]))
                conn.execute("UPDATE cc_clientes SET saldo_pendiente_cbte = '0.00' WHERE venta_id = ?", (venta_id,))
                conn.execute(
                    """
                    INSERT INTO cc_clientes (cliente_id, fecha, fecha_vto, tipo, comprobante_ref, venta_id, debe, haber, saldo_acumulado, saldo_pendiente_cbte, observacion, created_at)
                    VALUES (?, ?, ?, 'ajuste', ?, ?, '0.00', ?, ?, '0.00', ?, ?)
                    """,
                    (v["cliente_id"], now, today, f"ANUL-{v['numero_completo']}", venta_id, str(cc_sum), str(ns), motivo, now),
                )

        conn.execute(
            "UPDATE ventas SET estado = 'anulada', observaciones = ?, updated_at = ? WHERE id = ?",
            (f"{v['observaciones']} [ANULADA: {motivo}]".strip(), now, venta_id),
        )
        log_audit(conn, user, "ventas", "anular", "ventas", venta_id, {"estado": v["estado"]}, {"estado": "anulada", "motivo": motivo}, get_client_ip(request))
    return {"ok": True, "venta_id": venta_id, "estado": "anulada"}


@router.get("/ventas")
def list_ventas(
    q: str = "",
    tipo: str = "",
    estado: str = "",
    desde: str = "",
    hasta: str = "",
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    user: Dict = Depends(require_user),
):
    where = ["1=1"]
    params: List[Any] = []
    q_clean = clean_text(q, max_len=100)
    if q_clean:
        like = f"%{q_clean}%"
        where.append("(numero_completo LIKE ? OR cliente_nombre LIKE ? OR cliente_cuit LIKE ?)")
        params.extend([like, like, like])
    if tipo:
        tipos = [t.strip().upper() for t in tipo.split(",") if t.strip()]
        placeholders = ",".join("?" for _ in tipos)
        where.append(f"tipo IN ({placeholders})")
        params.extend(tipos)
    if estado:
        where.append("estado = ?")
        params.append(estado)
    if desde:
        where.append("substr(fecha,1,10) >= ?")
        params.append(validate_iso_date(desde, field="Fecha desde"))
    if hasta:
        where.append("substr(fecha,1,10) <= ?")
        params.append(validate_iso_date(hasta, field="Fecha hasta"))

    where_sql = " AND ".join(where)
    offset = (page - 1) * page_size
    with get_db() as conn:
        total_cnt = conn.execute(f"SELECT COUNT(*) AS c FROM ventas WHERE {where_sql}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM ventas WHERE {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [page_size, offset],
        ).fetchall()
    return {"items": [dict(r) for r in rows], "total": total_cnt, "page": page, "page_size": page_size}


@router.get("/ventas/{venta_id}")
def get_venta(venta_id: int, user: Dict = Depends(require_user)):
    with get_db() as conn:
        v = conn.execute("SELECT * FROM ventas WHERE id = ?", (venta_id,)).fetchone()
        if not v:
            raise HTTPException(status_code=404, detail="Comprobante no encontrado")
        items = [dict(r) for r in conn.execute("SELECT * FROM venta_items WHERE venta_id = ?", (venta_id,)).fetchall()]
        pagos = [dict(r) for r in conn.execute("SELECT * FROM venta_pagos WHERE venta_id = ?", (venta_id,)).fetchall()]
    return {"venta": dict(v), "items": items, "pagos": pagos}


@router.post("/ventas/devolucion")
def devolucion_o_nc(
    body: DevolucionIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    if not body.items:
        raise HTTPException(status_code=400, detail="Seleccioná al menos un ítem a devolver.")
    if body.destino not in ("efectivo", "cta_cte", "voucher"):
        raise HTTPException(status_code=400, detail="Destino de devolución inválido.")
    motivo = clean_text(body.motivo, field="Motivo", max_len=250)

    now = now_iso()
    today = today_iso()
    with atomic_tx() as conn:
        orig = conn.execute("SELECT * FROM ventas WHERE id = ?", (body.venta_id,)).fetchone()
        if not orig:
            raise HTTPException(status_code=404, detail="Comprobante original no encontrado.")
        if orig["estado"] != "confirmada" or orig["tipo"] not in ("A", "B", "C", "X"):
            raise HTTPException(status_code=400, detail="Solo se pueden emitir devoluciones/NC sobre ventas confirmadas.")

        cfg = get_config_map(conn)
        pto_vta = int(cfg.get("pto_vta") or 1)
        nc_items = []
        neto_nc = ZERO
        iva_nc = ZERO
        total_nc = ZERO

        for dev_it in body.items:
            vi = conn.execute(
                "SELECT * FROM venta_items WHERE id = ? AND venta_id = ?",
                (dev_it.venta_item_id, orig["id"]),
            ).fetchone()
            if not vi:
                raise HTTPException(status_code=404, detail=f"Ítem {dev_it.venta_item_id} no encontrado.")
            perm_dec = True
            is_item_serv = bool(vi["es_servicio"]) if "es_servicio" in vi.keys() else False
            if vi["producto_id"]:
                pr_row = conn.execute("SELECT permite_decimal, COALESCE(tipo_item,'producto') AS tipo_item FROM productos WHERE id = ?", (vi["producto_id"],)).fetchone()
                if pr_row:
                    if pr_row["tipo_item"] == "servicio":
                        is_item_serv = True
                        perm_dec = True
                    else:
                        perm_dec = bool(pr_row["permite_decimal"]) and (vi["presentacion_id"] is None)
            qty_dev = q3(parse_qty(dev_it.cantidad, field=f"Cantidad a devolver ({vi['descripcion']})", permite_decimal=perm_dec, allow_zero=False))

            disp = q3(D(vi["cantidad"]) - D(vi["cant_devuelta"]))
            if qty_dev > disp:
                raise HTTPException(status_code=400, detail=f"Cantidad a devolver ({qty_dev}) supera lo disponible ({disp}) para {vi['descripcion']}.")

            prop = qty_dev / D(vi["cantidad"])
            sub_tot = q2(D(vi["subtotal_total"]) * prop)
            sub_neto = q2(D(vi["subtotal_neto"]) * prop)
            sub_iva = q2(sub_tot - sub_neto)

            neto_nc = q2(neto_nc + sub_neto)
            iva_nc = q2(iva_nc + sub_iva)
            total_nc = q2(total_nc + sub_tot)

            conn.execute(
                "UPDATE venta_items SET cant_devuelta = ? WHERE id = ?",
                (str(q3(D(vi["cant_devuelta"]) + qty_dev)), vi["id"]),
            )
            if vi["producto_id"] and not is_item_serv:
                p = conn.execute("SELECT stock, COALESCE(tipo_item,'producto') AS tipo_item FROM productos WHERE id = ?", (vi["producto_id"],)).fetchone()
                if p and p["tipo_item"] != "servicio":
                    prev_s = D(p["stock"])
                    reing = q3(qty_dev * D(vi["factor_conversion"]))
                    new_s = q3(prev_s + reing)
                    conn.execute("UPDATE productos SET stock = ?, updated_at = ? WHERE id = ?", (str(new_s), now, vi["producto_id"]))
                    conn.execute(
                        """
                        INSERT INTO movimientos_stock (producto_id, tipo, cantidad, stock_anterior, stock_nuevo, costo_unitario, referencia_tipo, referencia_id, motivo, usuario_id, created_at)
                        VALUES (?, 'devolucion', ?, ?, ?, ?, 'nc', ?, ?, ?, ?)
                        """,
                        (vi["producto_id"], str(reing), str(prev_s), str(new_s), vi["costo_unitario_hist"], orig["id"], f"Devolución {orig['numero_completo']}", user["id"], now),
                    )
            nc_items.append({
                "producto_id": vi["producto_id"],
                "presentacion_id": vi["presentacion_id"],
                "codigo": vi["codigo"],
                "descripcion": vi["descripcion"],
                "es_servicio": 1 if is_item_serv else 0,
                "unidad": vi["unidad"],
                "factor_conversion": vi["factor_conversion"],
                "cantidad": str(qty_dev),
                "precio_unitario": vi["precio_unitario"],
                "costo_unitario_hist": "0.0000" if is_item_serv else vi["costo_unitario_hist"],
                "desc_pct": vi["desc_pct"],
                "iva_alicuota": vi["iva_alicuota"],
                "subtotal_neto": str(sub_neto),
                "iva_monto": str(sub_iva),
                "subtotal_total": str(sub_tot),
            })

        if total_nc <= ZERO:
            raise HTTPException(status_code=400, detail="Importe de devolución debe ser mayor a 0.")

        has_s_nc = any(it["es_servicio"] == 1 for it in nc_items)
        has_p_nc = any(it["es_servicio"] == 0 for it in nc_items)
        concepto_nc = 3 if (has_s_nc and has_p_nc) else (2 if has_s_nc else 1)

        nro = next_number(conn, f"cbte_NC_{pto_vta}")
        num_nc = f"NC-{pto_vta:04d}-{nro:08d}"
        ext_ref = f"NC-{secrets.token_hex(8)}"
        if body.destino == "efectivo":
            caja = require_caja_abierta_hoy(conn)
            caja_id = caja["id"]
        else:
            caja = conn.execute("SELECT * FROM caja_turnos WHERE estado = 'abierta' ORDER BY id DESC LIMIT 1").fetchone()
            caja_id = caja["id"] if caja else None

        cur = conn.execute(
            """
            INSERT INTO ventas (
                tipo, pto_vta, nro_cbte, numero_completo, fecha, fecha_vto,
                cliente_id, cliente_nombre, cliente_cuit, cliente_cond_iva,
                vendedor_id, vendedor_nombre, lista_precio,
                subtotal, neto, iva, iva_contenido, total, estado, cbte_asociado_id,
                arca_estado, concepto_arca, external_ref, caja_turno_id, observaciones, created_at, updated_at
            ) VALUES ('NC', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmada', ?, 'interno', ?, ?, ?, ?, ?, ?)
            """,
            (
                pto_vta, nro, num_nc, now, today,
                orig["cliente_id"], orig["cliente_nombre"], orig["cliente_cuit"], orig["cliente_cond_iva"],
                user["id"], user["nombre"], orig["lista_precio"],
                str(total_nc), str(neto_nc), str(iva_nc), str(iva_nc if orig["tipo"] == "B" else ZERO),
                str(total_nc), orig["id"], concepto_nc, ext_ref, caja_id,
                motivo or f"Devolución sobre {orig['numero_completo']} ({body.destino})", now, now,
            ),
        )
        nc_id = cur.lastrowid

        for it in nc_items:
            conn.execute(
                """
                INSERT INTO venta_items (
                    venta_id, producto_id, presentacion_id, codigo, descripcion, es_servicio, unidad, factor_conversion,
                    cantidad, cant_devuelta, precio_unitario, costo_unitario_hist, desc_pct, desc_monto,
                    iva_alicuota, subtotal_neto, iva_monto, subtotal_total
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '0.000', ?, ?, ?, '0.00', ?, ?, ?, ?)
                """,
                (
                    nc_id, it["producto_id"], it["presentacion_id"], it["codigo"], it["descripcion"],
                    it["es_servicio"], it["unidad"], it["factor_conversion"], it["cantidad"], it["precio_unitario"],
                    it["costo_unitario_hist"], it["desc_pct"], it["iva_alicuota"],
                    it["subtotal_neto"], it["iva_monto"], it["subtotal_total"],
                ),
            )

        voucher_creado = None
        if body.destino == "cta_cte" and orig["cliente_id"]:
            cli = conn.execute("SELECT saldo_cc FROM clientes WHERE id = ?", (orig["cliente_id"],)).fetchone()
            nuevo_sal = q2(D(cli["saldo_cc"]) - total_nc)
            conn.execute("UPDATE clientes SET saldo_cc = ?, updated_at = ? WHERE id = ?", (str(nuevo_sal), now, orig["cliente_id"]))
            conn.execute(
                """
                INSERT INTO cc_clientes (cliente_id, fecha, fecha_vto, tipo, comprobante_ref, venta_id, debe, haber, saldo_acumulado, saldo_pendiente_cbte, observacion, created_at)
                VALUES (?, ?, ?, 'nc', ?, ?, '0.00', ?, ?, '0.00', ?, ?)
                """,
                (orig["cliente_id"], now, today, num_nc, nc_id, str(total_nc), str(nuevo_sal), f"NC por {orig['numero_completo']}", now),
            )
        elif body.destino == "voucher":
            v_cod = f"VCH-{secrets.token_hex(4).upper()}"
            v_vto = (datetime.now(TZ_AR) + timedelta(days=90)).strftime("%Y-%m-%d")
            conn.execute(
                """
                INSERT INTO vouchers (codigo, cliente_id, monto_original, saldo_disponible, origen_venta_id, fecha_emision, fecha_vto, estado, observaciones, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'activo', ?, ?)
                """,
                (v_cod, orig["cliente_id"], str(total_nc), str(total_nc), nc_id, today, v_vto, f"Emitido por {num_nc}", now),
            )
            voucher_creado = {"codigo": v_cod, "monto": str(total_nc), "fecha_vto": v_vto}
        else:
            cta_caja = conn.execute("SELECT id, saldo FROM cuentas_tesoreria WHERE tipo = 'caja' AND activo = 1 ORDER BY id ASC LIMIT 1").fetchone()
            if cta_caja:
                ns = q2(D(cta_caja["saldo"]) - total_nc)
                conn.execute("UPDATE cuentas_tesoreria SET saldo = ? WHERE id = ?", (str(ns), cta_caja["id"]))
                conn.execute(
                    """
                    INSERT INTO tesoreria_movimientos (cuenta_id, fecha, tipo, monto, saldo_posterior, concepto, referencia_tipo, referencia_id, usuario_id, created_at)
                    VALUES (?, ?, 'egreso', ?, ?, ?, 'nc', ?, ?, ?)
                    """,
                    (cta_caja["id"], now, str(total_nc), str(ns), f"Devolución efectivo {num_nc}", nc_id, user["id"], now),
                )
            if caja_id:
                c_now = conn.execute("SELECT total_retiros FROM caja_turnos WHERE id = ?", (caja_id,)).fetchone()
                conn.execute("UPDATE caja_turnos SET total_retiros = ? WHERE id = ?", (str(q2(D(c_now["total_retiros"]) + total_nc)), caja_id))
                conn.execute(
                    """
                    INSERT INTO caja_movimientos (caja_turno_id, tipo, medio, monto, concepto, referencia_tipo, referencia_id, usuario_id, created_at)
                    VALUES (?, 'devolucion', 'efectivo', ?, ?, 'nc', ?, ?, ?)
                    """,
                    (caja_id, str(total_nc), f"Devolución {num_nc}", nc_id, user["id"], now),
                )
                _recalc_caja_totals(conn, caja_id)

        nc_dict = dict(conn.execute("SELECT * FROM ventas WHERE id = ?", (nc_id,)).fetchone())
        arca_res = authorize_comprobante(conn, nc_dict, cfg, dict(orig), items=nc_items)
        if arca_res.get("nro_cbte") and int(arca_res["nro_cbte"]) != int(nc_dict["nro_cbte"]):
            real_nro = int(arca_res["nro_cbte"])
            real_num_nc = f"NC-{pto_vta:04d}-{real_nro:08d}"
            conn.execute(
                "UPDATE ventas SET nro_cbte = ?, numero_completo = ?, arca_estado = ?, cae = ?, cae_vto = ? WHERE id = ?",
                (real_nro, real_num_nc, arca_res["arca_estado"], arca_res["cae"], arca_res["cae_vto"], nc_id),
            )
            nc_dict["nro_cbte"] = real_nro
            nc_dict["numero_completo"] = real_num_nc
            num_nc = real_num_nc
        else:
            conn.execute(
                "UPDATE ventas SET arca_estado = ?, cae = ?, cae_vto = ? WHERE id = ?",
                (arca_res["arca_estado"], arca_res["cae"], arca_res["cae_vto"], nc_id),
            )
        nc_dict.update({k: arca_res[k] for k in ("arca_estado", "cae", "cae_vto") if k in arca_res})
        asiento_nc(conn, nc_dict, nc_items, body.destino, user["id"])
        log_audit(conn, user, "ventas", "devolucion_nc", "ventas", nc_id, {"orig": orig["id"]}, {"nc": num_nc, "total": str(total_nc)}, get_client_ip(request))

    return {"ok": True, "nc": nc_dict, "voucher": voucher_creado}


@router.get("/vouchers")
def list_vouchers(codigo: str = "", user: Dict = Depends(require_user)):
    with get_db() as conn:
        c = clean_text(codigo, max_len=40)
        if c:
            rows = conn.execute(
                """
                SELECT v.*, c.nombre AS cliente_nombre
                FROM vouchers v LEFT JOIN clientes c ON c.id = v.cliente_id
                WHERE UPPER(v.codigo) = UPPER(?)
                """,
                (c,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT v.*, c.nombre AS cliente_nombre
                FROM vouchers v LEFT JOIN clientes c ON c.id = v.cliente_id
                ORDER BY v.id DESC LIMIT 100
                """
            ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/ventas/{venta_id}/pdf/{formato}")
def venta_pdf(venta_id: int, formato: str, user: Dict = Depends(require_user)):
    with get_db() as conn:
        v = conn.execute("SELECT * FROM ventas WHERE id = ?", (venta_id,)).fetchone()
        if not v:
            raise HTTPException(status_code=404, detail="Comprobante no encontrado")
        v_dict = dict(v)
        if v_dict.get("cliente_id"):
            cli = conn.execute("SELECT domicilio, localidad FROM clientes WHERE id = ?", (v_dict["cliente_id"],)).fetchone()
            if cli:
                v_dict["cliente_domicilio"] = f"{cli['domicilio']} {cli['localidad']}".strip()
        items = [dict(r) for r in conn.execute("SELECT * FROM venta_items WHERE venta_id = ?", (venta_id,)).fetchall()]
        pagos = [dict(r) for r in conn.execute("SELECT * FROM venta_pagos WHERE venta_id = ?", (venta_id,)).fetchall()]
        cfg = get_config_map(conn)
    if formato == "80mm":
        pdf_bytes = generate_venta_pdf_80mm(v_dict, items, pagos, cfg)
    else:
        pdf_bytes = generate_venta_pdf_a4(v_dict, items, pagos, cfg)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{v["numero_completo"]}_{formato}.pdf"'},
    )


# ==================== CAJA & CIERRE Z ====================

@router.get("/caja/actual")
def caja_actual(user: Dict = Depends(require_user)):
    with get_db() as conn:
        st = get_caja_status(conn)
        movs = []
        turno_dict = None
        desglose = {}
        if st["caja"]:
            turno_dict = _recalc_caja_totals(conn, st["caja"]["id"])
            desglose = _caja_payment_breakdown(conn, st["caja"]["id"])
            movs = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM caja_movimientos WHERE caja_turno_id = ? ORDER BY id DESC LIMIT 100",
                    (st["caja"]["id"],),
                ).fetchall()
            ]
        historial = [
            dict(r)
            for r in conn.execute("SELECT * FROM caja_turnos ORDER BY id DESC LIMIT 20").fetchall()
        ]
    return {
        "caja_abierta": turno_dict,
        "caja_estado": st["estado"],
        "caja_es_dia_anterior": st["es_dia_anterior"],
        "caja_fecha_apertura_ar": st["fecha_apertura_ar"],
        "hoy_ar": st["hoy_ar"],
        "desglose_medios": desglose,
        "movimientos": movs,
        "historial": historial,
    }


@router.post("/caja/abrir")
def caja_abrir(
    body: CajaAbrirIn,
    request: Request,
    user: Dict = Depends(require_user),
    _csrf: Dict = Depends(require_csrf),
):
    now = now_iso()
    monto = q2(parse_money(body.monto_inicial, field="Fondo inicial", allow_zero=True, default=ZERO))
    obs = clean_text(body.observaciones, field="Observaciones", max_len=250)
    with atomic_tx() as conn:
        st = get_caja_status(conn)
        if st["estado"] == "dia_anterior":
            f_ar = st["fecha_apertura_ar"]
            raise CajaGuardError(
                code="CAJA_DIA_ANTERIOR",
                detail=f"Tenés una caja abierta del {f_ar}. Debés realizar el Cierre Z antes de abrir la caja de hoy.",
                fecha_apertura=f_ar,
            )
        if st["estado"] == "abierta":
            raise CajaGuardError(
                code="CAJA_YA_ABIERTA",
                detail="Ya existe un turno de caja abierto para hoy.",
                fecha_apertura=st["fecha_apertura_ar"],
            )
        cur = conn.execute(
            """
            INSERT INTO caja_turnos (usuario_id, usuario_nombre, fecha_apertura, monto_inicial, saldo_teorico, estado, observaciones)
            VALUES (?, ?, ?, ?, ?, 'abierta', ?)
            """,
            (user["id"], user["nombre"], now, str(monto), str(monto), obs),
        )
        cid = cur.lastrowid
        log_audit(
            conn,
            user,
            "caja",
            "abrir",
            "caja_turnos",
            cid,
            None,
            {"fecha_apertura": now, "monto_inicial": str(monto), "observaciones": obs},
            get_client_ip(request),
        )
        row = conn.execute("SELECT * FROM caja_turnos WHERE id = ?", (cid,)).fetchone()
    return {"ok": True, "caja": dict(row), "caja_estado": "abierta"}


@router.post("/caja/movimiento")
def caja_movimiento(
    body: CajaMovIn,
    request: Request,
    user: Dict = Depends(require_user),
    _csrf: Dict = Depends(require_csrf),
):
    tipo_mov = (body.tipo or "").strip().lower()
    if tipo_mov not in ("ingreso", "retiro", "gasto"):
        raise HTTPException(status_code=400, detail="Tipo debe ser ingreso, retiro o gasto.")
    monto = q2(parse_money(body.monto, field="Importe", allow_zero=False))
    concepto = clean_text(body.concepto, field="Concepto", max_len=200, required=True)
    now = now_iso()
    with atomic_tx() as conn:
        turno = require_caja_abierta_hoy(conn)
        if tipo_mov == "ingreso":
            nuevo = q2(D(turno["total_ingresos"]) + monto)
            conn.execute("UPDATE caja_turnos SET total_ingresos = ? WHERE id = ?", (str(nuevo), turno["id"]))
        else:
            nuevo = q2(D(turno["total_retiros"]) + monto)
            conn.execute("UPDATE caja_turnos SET total_retiros = ? WHERE id = ?", (str(nuevo), turno["id"]))
        conn.execute(
            """
            INSERT INTO caja_movimientos (caja_turno_id, tipo, medio, monto, concepto, usuario_id, created_at)
            VALUES (?, ?, 'efectivo', ?, ?, ?, ?)
            """,
            (turno["id"], tipo_mov, str(monto), concepto, user["id"], now),
        )
        cta = conn.execute("SELECT id, saldo FROM cuentas_tesoreria WHERE tipo = 'caja' AND activo = 1 ORDER BY id ASC LIMIT 1").fetchone()
        if cta:
            ns = q2(D(cta["saldo"]) + monto) if tipo_mov == "ingreso" else q2(D(cta["saldo"]) - monto)
            conn.execute("UPDATE cuentas_tesoreria SET saldo = ? WHERE id = ?", (str(ns), cta["id"]))
            conn.execute(
                """
                INSERT INTO tesoreria_movimientos (cuenta_id, fecha, tipo, monto, saldo_posterior, concepto, referencia_tipo, referencia_id, usuario_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'caja', ?, ?, ?)
                """,
                (cta["id"], now, "ingreso" if tipo_mov == "ingreso" else "egreso", str(monto), str(ns), f"Caja {tipo_mov}: {concepto}", turno["id"], user["id"], now),
            )
        caja_upd = _recalc_caja_totals(conn, turno["id"])
        log_audit(conn, user, "caja", tipo_mov, "caja_turnos", turno["id"], None, {"monto": str(monto), "concepto": concepto}, get_client_ip(request))
    return {"ok": True, "caja": caja_upd}


@router.post("/caja/cerrar")
def caja_cerrar(
    body: CajaCerrarIn,
    request: Request,
    user: Dict = Depends(require_user),
    _csrf: Dict = Depends(require_csrf),
):
    now = now_iso()
    contado = q2(parse_money(body.saldo_contado, field="Efectivo contado", allow_zero=True))
    obs = clean_text(body.observaciones, field="Observaciones", max_len=300)
    tg_enabled = False
    desglose: Dict[str, str] = {}
    with atomic_tx() as conn:
        turno = conn.execute("SELECT * FROM caja_turnos WHERE estado = 'abierta' ORDER BY id DESC LIMIT 1").fetchone()
        if not turno:
            raise CajaGuardError(code="CAJA_CERRADA", detail="No hay caja abierta para cerrar.")
        calc = _recalc_caja_totals(conn, turno["id"])
        desglose = _caja_payment_breakdown(conn, turno["id"])
        teorico = q2(calc["saldo_teorico"])
        diff = q2(contado - teorico)
        nro_z = next_number(conn, "cierre_z")
        conn.execute(
            """
            UPDATE caja_turnos SET
                fecha_cierre = ?, saldo_teorico = ?, saldo_contado = ?, diferencia = ?,
                estado = 'cerrada', nro_cierre_z = ?, observaciones = ?
            WHERE id = ?
            """,
            (now, str(teorico), str(contado), str(diff), nro_z, obs, turno["id"]),
        )
        row = conn.execute("SELECT * FROM caja_turnos WHERE id = ?", (turno["id"],)).fetchone()
        cierre_dict = dict(row)
        tg_enabled = get_config_val(conn, "telegram_alerts", "1") == "1"
        log_audit(
            conn,
            user,
            "caja",
            "cierre_z",
            "caja_turnos",
            turno["id"],
            {"estado": "abierta", "fecha_apertura": turno["fecha_apertura"]},
            {
                "nro_z": nro_z,
                "fecha_apertura": turno["fecha_apertura"],
                "fecha_cierre": now,
                "monto_inicial": str(turno["monto_inicial"]),
                "teorico": str(teorico),
                "contado": str(contado),
                "diferencia": str(diff),
                "desglose_medios": desglose,
            },
            get_client_ip(request),
        )

    if TELEGRAM_BOT_TOKEN and tg_enabled and os.environ.get("FERRETERIA_TESTING") != "1":
        try:
            diff_lbl = "EXACTO" if diff == ZERO else (f"SOBRANTE +{fmt_ars(diff)}" if diff > ZERO else f"FALTANTE {fmt_ars(diff)}")
            lines = [
                f"IdentidadFerretera - Cierre Z #{nro_z}",
                f"Operador: {user['nombre']}",
                f"Apertura: {cierre_dict['fecha_apertura']} | Cierre: {now}",
                f"Inicial: {fmt_ars(cierre_dict['monto_inicial'])}",
                f"Teorico Ef.: {fmt_ars(teorico)} | Contado: {fmt_ars(contado)}",
                f"Diferencia: {diff_lbl}",
            ]
            if desglose:
                meds = ", ".join(f"{k.upper()}: {fmt_ars(v)}" for k, v in desglose.items())
                lines.append(f"Medios: {meds}")
            send_telegram("\n".join(lines))
        except Exception:
            pass

    return {"ok": True, "cierre": cierre_dict, "desglose_medios": desglose, "caja_estado": "cerrada"}


@router.get("/caja/{turno_id}/cierre-z.pdf")
def cierre_z_pdf(turno_id: int, user: Dict = Depends(require_user)):
    with get_db() as conn:
        turno = conn.execute("SELECT * FROM caja_turnos WHERE id = ?", (turno_id,)).fetchone()
        if not turno:
            raise HTTPException(status_code=404, detail="Turno de caja no encontrado")
        movs = [dict(r) for r in conn.execute("SELECT * FROM caja_movimientos WHERE caja_turno_id = ? ORDER BY id ASC", (turno_id,)).fetchall()]
        cfg = get_config_map(conn)
    pdf_bytes = generate_cierre_z_pdf(dict(turno), movs, cfg)
    nro_z = turno["nro_cierre_z"] or turno_id
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="cierre_z_{nro_z}.pdf"'},
    )
