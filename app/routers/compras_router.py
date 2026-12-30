import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.accounting import asiento_compra, asiento_orden_pago
from app.auth import get_client_ip, log_audit, require_csrf, require_roles, require_user
from app.config import COMPRAS_UPLOADS_DIR, MAX_OCR_UPLOAD_BYTES
from app.db import atomic_tx, get_config_map, get_config_val, get_db, next_number, now_iso, today_iso
from app.money import D, ZERO, calc_precio_desde_costo, q2, q3, q4
from app.ocr_service import auto_match_extracted, extract_invoice_data, save_and_compress_compra_upload
from app.pdf_service import generate_op_pdf
from app.validators import (
    VALID_COND_IVA,
    VALID_MONEDAS,
    VALID_UNIDADES,
    clean_text,
    parse_cost,
    parse_iva_alicuota,
    parse_money,
    parse_qty,
    read_upload_limited,
    validate_code,
    validate_cuit_mod11,
    validate_date_order,
    validate_email,
    validate_iso_date,
    validate_phone,
)

router = APIRouter(prefix="/api", tags=["compras"])


class ProveedorIn(BaseModel):
    razon_social: str
    cuit: str = ""
    condicion_iva: str = "RI"
    domicilio: str = ""
    localidad: str = ""
    telefono: str = ""
    whatsapp: str = ""
    email: str = ""
    dias_plazo: int = 30
    notas: str = ""
    activo: int = 1


class CompraItemIn(BaseModel):
    producto_id: Optional[int] = None
    presentacion_id: Optional[int] = None
    crear_producto_nuevo: bool = False
    codigo_nuevo: str = ""
    descripcion: str = ""
    unidad: str = "U"
    factor_conversion: str = "1"
    cantidad: str
    costo_unitario: str
    moneda: str = "ARS"
    iva_alicuota: str = "21"
    actualizar_precio_venta: bool = True


class CompraCreateIn(BaseModel):
    proveedor_id: Optional[int] = None
    nuevo_proveedor: Optional[ProveedorIn] = None
    adjunto_id: Optional[int] = None
    tipo_cbte: str = "FA"
    nro_cbte: str
    fecha: Optional[str] = None
    fecha_vto: Optional[str] = None
    moneda: str = "ARS"
    cotizacion_usd: Optional[str] = None
    percepcion_iibb: str = "0"
    percepcion_iva: str = "0"
    retencion_ganancias: str = "0"
    otros_impuestos: str = "0"
    observaciones: str = ""
    items: List[CompraItemIn]


class OPMedioIn(BaseModel):
    medio: str
    monto: str
    cuenta_tesoreria_id: Optional[int] = None
    cheque_id: Optional[int] = None
    cheque_propio: Optional[Dict[str, Any]] = None
    referencia: str = ""


class OPImputacionIn(BaseModel):
    compra_id: int
    monto: str


class OPCreateIn(BaseModel):
    proveedor_id: int
    medios: List[OPMedioIn]
    imputaciones: Optional[List[OPImputacionIn]] = None
    observacion: str = ""


def _validate_proveedor(body: ProveedorIn) -> Dict[str, Any]:
    rs = clean_text(body.razon_social, field="Razón social", max_len=160, required=True)
    cond = clean_text(body.condicion_iva or "RI", field="Condición IVA", max_len=5, required=True).upper()
    if cond not in VALID_COND_IVA:
        raise HTTPException(status_code=400, detail="Condición IVA inválida.")
    cuit = validate_cuit_mod11(body.cuit, field="CUIT proveedor", required=False)
    dom = clean_text(body.domicilio, field="Domicilio", max_len=200)
    loc = clean_text(body.localidad, field="Localidad", max_len=100)
    tel = validate_phone(body.telefono, field="Teléfono", required=False)
    wa = validate_phone(body.whatsapp, field="WhatsApp", required=False)
    email = validate_email(body.email, field="Email", required=False)
    plazo = int(body.dias_plazo)
    if plazo < 0 or plazo > 365:
        raise HTTPException(status_code=400, detail="Días de plazo debe estar entre 0 y 365.")
    notas = clean_text(body.notas, field="Notas", max_len=400)
    return {
        "razon_social": rs, "cuit": cuit, "condicion_iva": cond, "domicilio": dom,
        "localidad": loc, "telefono": tel, "whatsapp": wa, "email": email,
        "dias_plazo": plazo, "notas": notas, "activo": 1 if body.activo else 0,
    }


@router.get("/proveedores")
def list_proveedores(q: str = "", user: Dict = Depends(require_roles("admin", "encargado"))):
    where = ["activo = 1"]
    params: List[Any] = []
    q_clean = clean_text(q, max_len=100)
    if q_clean:
        like = f"%{q_clean}%"
        where.append("(razon_social LIKE ? OR cuit LIKE ?)")
        params.extend([like, like])
    with get_db() as conn:
        rows = conn.execute(f"SELECT * FROM proveedores WHERE {' AND '.join(where)} ORDER BY razon_social ASC", params).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/proveedores")
def create_proveedor(
    body: ProveedorIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    v = _validate_proveedor(body)
    now = now_iso()
    with atomic_tx() as conn:
        if v["cuit"]:
            dup = conn.execute("SELECT id, razon_social FROM proveedores WHERE cuit = ? AND activo = 1", (v["cuit"],)).fetchone()
            if dup:
                raise HTTPException(status_code=409, detail=f"Ya existe el proveedor '{dup['razon_social']}' con CUIT {v['cuit']}.")
        cur = conn.execute(
            """
            INSERT INTO proveedores (razon_social, cuit, condicion_iva, domicilio, localidad, telefono, whatsapp, email, dias_plazo, saldo_cc, notas, activo, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '0.00', ?, ?, ?, ?)
            """,
            (
                v["razon_social"], v["cuit"], v["condicion_iva"], v["domicilio"], v["localidad"],
                v["telefono"], v["whatsapp"], v["email"], v["dias_plazo"], v["notas"], v["activo"], now, now,
            ),
        )
        pid = cur.lastrowid
        log_audit(conn, user, "compras", "create_proveedor", "proveedores", pid, None, {"razon_social": v["razon_social"]}, get_client_ip(request))
        row = conn.execute("SELECT * FROM proveedores WHERE id = ?", (pid,)).fetchone()
    return dict(row)


@router.put("/proveedores/{prov_id}")
def update_proveedor(
    prov_id: int,
    body: ProveedorIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    v = _validate_proveedor(body)
    now = now_iso()
    with atomic_tx() as conn:
        old = conn.execute("SELECT * FROM proveedores WHERE id = ?", (prov_id,)).fetchone()
        if not old:
            raise HTTPException(status_code=404, detail="Proveedor no encontrado")
        if v["cuit"]:
            dup = conn.execute("SELECT id, razon_social FROM proveedores WHERE cuit = ? AND activo = 1 AND id != ?", (v["cuit"], prov_id)).fetchone()
            if dup:
                raise HTTPException(status_code=409, detail=f"El CUIT {v['cuit']} ya pertenece a '{dup['razon_social']}'.")
        conn.execute(
            """
            UPDATE proveedores SET razon_social=?, cuit=?, condicion_iva=?, domicilio=?, localidad=?,
                telefono=?, whatsapp=?, email=?, dias_plazo=?, notas=?, activo=?, updated_at=?
            WHERE id=?
            """,
            (
                v["razon_social"], v["cuit"], v["condicion_iva"], v["domicilio"], v["localidad"],
                v["telefono"], v["whatsapp"], v["email"], v["dias_plazo"], v["notas"], v["activo"], now, prov_id,
            ),
        )
        log_audit(conn, user, "compras", "update_proveedor", "proveedores", prov_id, dict(old), {"razon_social": v["razon_social"]}, get_client_ip(request))
        row = conn.execute("SELECT * FROM proveedores WHERE id = ?", (prov_id,)).fetchone()
    return dict(row)


@router.get("/proveedores/{prov_id}/cta-cte")
def proveedor_cta_cte(prov_id: int, user: Dict = Depends(require_roles("admin", "encargado"))):
    with get_db() as conn:
        prov = conn.execute("SELECT * FROM proveedores WHERE id = ?", (prov_id,)).fetchone()
        if not prov:
            raise HTTPException(status_code=404, detail="Proveedor no encontrado")
        movs = [dict(r) for r in conn.execute("SELECT * FROM cc_proveedores WHERE proveedor_id = ? ORDER BY id DESC LIMIT 100", (prov_id,)).fetchall()]
        pendientes = [dict(r) for r in conn.execute("SELECT * FROM compras WHERE proveedor_id = ? AND CAST(saldo_pendiente AS REAL) > 0 ORDER BY fecha ASC", (prov_id,)).fetchall()]
        ops = [dict(r) for r in conn.execute("SELECT * FROM ordenes_pago WHERE proveedor_id = ? ORDER BY id DESC LIMIT 50", (prov_id,)).fetchall()]
    return {"proveedor": dict(prov), "movimientos": movs, "compras_pendientes": pendientes, "ordenes_pago": ops}


@router.get("/compras")
def list_compras(
    proveedor_id: Optional[int] = None,
    desde: str = "",
    hasta: str = "",
    user: Dict = Depends(require_roles("admin", "encargado")),
):
    where = ["1=1"]
    params: List[Any] = []
    if proveedor_id:
        where.append("c.proveedor_id = ?")
        params.append(proveedor_id)
    if desde:
        where.append("substr(c.fecha,1,10) >= ?")
        params.append(validate_iso_date(desde, field="Fecha desde"))
    if hasta:
        where.append("substr(c.fecha,1,10) <= ?")
        params.append(validate_iso_date(hasta, field="Fecha hasta"))
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT c.*, p.razon_social AS proveedor_nombre, p.cuit AS proveedor_cuit
            FROM compras c
            JOIN proveedores p ON p.id = c.proveedor_id
            WHERE {' AND '.join(where)}
            ORDER BY c.id DESC LIMIT 200
            """,
            params,
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/compras")
def create_compra(
    body: CompraCreateIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    if not body.items:
        raise HTTPException(status_code=400, detail="Agregá al menos un ítem a la compra.")
    tipo_cbte = clean_text(body.tipo_cbte or "FA", field="Tipo comprobante", max_len=10, required=True).upper()
    if tipo_cbte not in ("FA", "FB", "FC", "FM", "REM", "NC", "ND"):
        raise HTTPException(status_code=400, detail="Tipo de comprobante de compra inválido.")
    nro_cbte = validate_code(body.nro_cbte, field="Número de comprobante", required=True)
    mon_doc = clean_text(body.moneda or "ARS", field="Moneda", max_len=5, required=True).upper()
    if mon_doc not in VALID_MONEDAS:
        raise HTTPException(status_code=400, detail="Moneda inválida (ARS o USD).")
    obs = clean_text(body.observaciones, field="Observaciones", max_len=400)

    now = now_iso()
    fecha = validate_iso_date(body.fecha or today_iso(), field="Fecha de compra", required=True)
    if body.fecha_vto:
        fecha_vto_in = validate_iso_date(body.fecha_vto, field="Fecha de vencimiento", required=True)
        validate_date_order(fecha, fecha_vto_in, "Fecha de compra", "Fecha de vencimiento")
    else:
        fecha_vto_in = ""

    p_iibb = q2(parse_money(body.percepcion_iibb, field="Percepción IIBB", allow_zero=True, default=ZERO))
    p_iva = q2(parse_money(body.percepcion_iva, field="Percepción IVA", allow_zero=True, default=ZERO))
    r_gan = q2(parse_money(body.retencion_ganancias, field="Retención Ganancias", allow_zero=True, default=ZERO))
    otros = q2(parse_money(body.otros_impuestos, field="Otros impuestos", allow_zero=True, default=ZERO))

    with atomic_tx() as conn:
        prov_id_resolved = body.proveedor_id
        if not prov_id_resolved and body.nuevo_proveedor:
            vp = _validate_proveedor(body.nuevo_proveedor)
            p_cur = conn.execute(
                """
                INSERT INTO proveedores (razon_social, cuit, condicion_iva, domicilio, localidad, telefono, whatsapp, email, dias_plazo, saldo_cc, notas, activo, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '0.00', ?, 1, ?, ?)
                """,
                (vp["razon_social"], vp["cuit"], vp["condicion_iva"], vp["domicilio"], vp["localidad"], vp["telefono"], vp["whatsapp"], vp["email"], vp["dias_plazo"], vp["notas"], now, now),
            )
            prov_id_resolved = p_cur.lastrowid

        if not prov_id_resolved:
            raise HTTPException(status_code=400, detail="Seleccioná o creá un proveedor.")

        prov = conn.execute("SELECT * FROM proveedores WHERE id = ? AND activo = 1", (prov_id_resolved,)).fetchone()
        if not prov:
            raise HTTPException(status_code=404, detail="Proveedor no encontrado.")
        usd_cfg = D(get_config_val(conn, "cotizacion_usd", "1200.00"))
        cotiz = parse_money(body.cotizacion_usd, field="Cotización USD", allow_zero=False) if body.cotizacion_usd not in (None, "") else usd_cfg
        mult_doc = cotiz if mon_doc == "USD" else Decimal("1")

        fecha_vto = fecha_vto_in or (datetime.strptime(fecha, "%Y-%m-%d") + timedelta(days=int(prov["dias_plazo"] or 30))).strftime("%Y-%m-%d")

        neto_ars = ZERO
        iva_ars = ZERO
        items_ready = []

        for idx, raw_it in enumerate(body.items, start=1):
            factor = q3(parse_qty(raw_it.factor_conversion or "1", field=f"Factor ítem #{idx}", permite_decimal=True, allow_zero=False))
            cu = q4(parse_cost(raw_it.costo_unitario, field=f"Costo unitario ítem #{idx}", allow_zero=False))
            aliq = q2(parse_iva_alicuota(raw_it.iva_alicuota, field=f"IVA ítem #{idx}"))
            desc = clean_text(raw_it.descripcion, field=f"Descripción ítem #{idx}", max_len=160)
            uni = clean_text(raw_it.unidad or "U", max_len=10).upper()
            if uni not in VALID_UNIDADES:
                uni = "U"

            prod = None
            perm_dec = True
            prod_id_res = raw_it.producto_id
            if not prod_id_res and raw_it.crear_producto_nuevo and desc:
                cod_n = validate_code(raw_it.codigo_nuevo or f"PRD-{next_number(conn, 'prod_auto'):05d}", field=f"Código nuevo ítem #{idx}", required=True).upper()
                dup_n = conn.execute("SELECT id FROM productos WHERE UPPER(codigo) = UPPER(?)", (cod_n,)).fetchone()
                if dup_n:
                    prod_id_res = dup_n["id"]
                else:
                    p1_n = calc_precio_desde_costo(cu, mon_doc, cotiz, Decimal("45"), aliq, True)
                    p2_n = calc_precio_desde_costo(cu, mon_doc, cotiz, Decimal("35"), aliq, True)
                    p3_n = calc_precio_desde_costo(cu, mon_doc, cotiz, Decimal("25"), aliq, True)
                    np_cur = conn.execute(
                        """
                        INSERT INTO productos (
                            codigo, nombre, proveedor_id, unidad, permite_decimal, stock, stock_minimo, punto_pedido,
                            moneda_costo, costo_neto, margen_l1, margen_l2, margen_l3, precio_l1, precio_l2, precio_l3,
                            iva_alicuota, es_ejemplo, activo, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, '0.000', '2.000', '5.000', ?, ?, '45.00', '35.00', '25.00', ?, ?, ?, ?, 0, 1, ?, ?)
                        """,
                        (cod_n, desc, prov_id_resolved, uni, 1 if uni in ("M", "KG", "L") else 0, mon_doc, str(cu), str(p1_n), str(p2_n), str(p3_n), str(aliq), now, now),
                    )
                    prod_id_res = np_cur.lastrowid

            if prod_id_res:
                prod = conn.execute("SELECT * FROM productos WHERE id = ?", (prod_id_res,)).fetchone()
                if not prod:
                    raise HTTPException(status_code=404, detail=f"Producto ID {prod_id_res} no encontrado.")
                perm_dec = bool(prod["permite_decimal"])
                if not desc:
                    desc = prod["nombre"]
                if raw_it.presentacion_id:
                    pres = conn.execute(
                        "SELECT * FROM producto_presentaciones WHERE id = ? AND producto_id = ? AND activo = 1",
                        (raw_it.presentacion_id, prod_id_res),
                    ).fetchone()
                    if not pres:
                        raise HTTPException(status_code=400, detail=f"Presentación ID {raw_it.presentacion_id} inválida para este producto.")
                    factor = q3(pres["factor_conversion"])
                    uni = pres["unidad"]
                    perm_dec = False

            qty = q3(parse_qty(raw_it.cantidad, field=f"Cantidad ítem #{idx}", permite_decimal=perm_dec, allow_zero=False))
            unidades_stock = q3(qty * factor)
            sub_neto_mon = q2(qty * cu)
            sub_neto_ars = q2(sub_neto_mon * mult_doc)
            sub_iva_ars = q2(sub_neto_ars * aliq / Decimal("100"))
            sub_tot_ars = q2(sub_neto_ars + sub_iva_ars)

            neto_ars = q2(neto_ars + sub_neto_ars)
            iva_ars = q2(iva_ars + sub_iva_ars)
            items_ready.append({
                "prod": prod,
                "producto_id": prod_id_res,
                "presentacion_id": raw_it.presentacion_id,
                "descripcion": desc or "Insumo",
                "unidad": uni,
                "factor_conversion": factor,
                "cantidad": qty,
                "unidades_stock": unidades_stock,
                "costo_unitario": cu,
                "moneda": mon_doc,
                "iva_alicuota": aliq,
                "subtotal_neto": sub_neto_ars,
                "iva_monto": sub_iva_ars,
                "subtotal_total": sub_tot_ars,
                "actualizar_precio_venta": raw_it.actualizar_precio_venta,
            })

        total_ars = q2(neto_ars + iva_ars + p_iibb + p_iva + r_gan + otros)

        cur = conn.execute(
            """
            INSERT INTO compras (
                proveedor_id, tipo_cbte, nro_cbte, fecha, fecha_vto, moneda, cotizacion_usd,
                neto, iva, percepcion_iibb, percepcion_iva, retencion_ganancias, otros_impuestos,
                total, saldo_pendiente, estado, observaciones, usuario_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmada', ?, ?, ?)
            """,
            (
                prov_id_resolved, tipo_cbte, nro_cbte, fecha, fecha_vto,
                mon_doc, str(q2(cotiz)), str(neto_ars), str(iva_ars), str(p_iibb), str(p_iva),
                str(r_gan), str(otros), str(total_ars), str(total_ars), obs, user["id"], now,
            ),
        )
        compra_id = cur.lastrowid

        if body.adjunto_id:
            adj_cur = conn.execute(
                "UPDATE compra_adjuntos SET compra_id = ? WHERE id = ? AND compra_id IS NULL",
                (compra_id, body.adjunto_id),
            )
            if adj_cur.rowcount == 0:
                raise HTTPException(status_code=400, detail="Adjunto no encontrado o ya vinculado a otra compra.")

        for it in items_ready:
            conn.execute(
                """
                INSERT INTO compra_items (
                    compra_id, producto_id, presentacion_id, descripcion, unidad, factor_conversion,
                    cantidad, unidades_stock, costo_unitario, moneda, iva_alicuota, subtotal_neto, iva_monto, subtotal_total
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    compra_id, it["producto_id"], it["presentacion_id"], it["descripcion"], it["unidad"],
                    str(it["factor_conversion"]), str(it["cantidad"]), str(it["unidades_stock"]),
                    str(it["costo_unitario"]), it["moneda"], str(it["iva_alicuota"]),
                    str(it["subtotal_neto"]), str(it["iva_monto"]), str(it["subtotal_total"]),
                ),
            )
            if it["prod"]:
                p = it["prod"]
                prev_s = D(p["stock"])
                new_s = q3(prev_s + it["unidades_stock"])
                unit_cost_in_doc_mon = q4(it["costo_unitario"] / it["factor_conversion"]) if it["factor_conversion"] > ZERO else it["costo_unitario"]
                if p["moneda_costo"] == "USD" and mon_doc == "ARS" and cotiz > ZERO:
                    new_costo = q4(unit_cost_in_doc_mon / cotiz)
                elif p["moneda_costo"] == "ARS" and mon_doc == "USD":
                    new_costo = q4(unit_cost_in_doc_mon * cotiz)
                else:
                    new_costo = unit_cost_in_doc_mon

                if it["actualizar_precio_venta"]:
                    p1 = calc_precio_desde_costo(new_costo, p["moneda_costo"], cotiz, p["margen_l1"], p["iva_alicuota"], True)
                    p2 = calc_precio_desde_costo(new_costo, p["moneda_costo"], cotiz, p["margen_l2"], p["iva_alicuota"], True)
                    p3 = calc_precio_desde_costo(new_costo, p["moneda_costo"], cotiz, p["margen_l3"], p["iva_alicuota"], True)
                    conn.execute(
                        "UPDATE productos SET stock=?, costo_neto=?, precio_l1=?, precio_l2=?, precio_l3=?, updated_at=? WHERE id=?",
                        (str(new_s), str(new_costo), str(p1), str(p2), str(p3), now, p["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE productos SET stock=?, costo_neto=?, updated_at=? WHERE id=?",
                        (str(new_s), str(new_costo), now, p["id"]),
                    )

                conn.execute(
                    """
                    INSERT INTO movimientos_stock (producto_id, tipo, cantidad, stock_anterior, stock_nuevo, costo_unitario, referencia_tipo, referencia_id, motivo, usuario_id, created_at)
                    VALUES (?, 'compra', ?, ?, ?, ?, 'compra', ?, ?, ?, ?)
                    """,
                    (p["id"], str(it["unidades_stock"]), str(prev_s), str(new_s), str(new_costo), compra_id, f"Compra {tipo_cbte} {nro_cbte}", user["id"], now),
                )

        nuevo_sal_p = q2(D(prov["saldo_cc"]) + total_ars)
        conn.execute("UPDATE proveedores SET saldo_cc = ?, updated_at = ? WHERE id = ?", (str(nuevo_sal_p), now, prov_id_resolved))
        conn.execute(
            """
            INSERT INTO cc_proveedores (proveedor_id, fecha, fecha_vto, tipo, comprobante_ref, compra_id, debe, haber, saldo_acumulado, saldo_pendiente_cbte, observacion, created_at)
            VALUES (?, ?, ?, 'compra', ?, ?, ?, '0.00', ?, ?, ?, ?)
            """,
            (prov_id_resolved, fecha, fecha_vto, f"{tipo_cbte} {nro_cbte}", compra_id, str(total_ars), str(nuevo_sal_p), str(total_ars), obs, now),
        )

        compra_dict = dict(conn.execute("SELECT * FROM compras WHERE id = ?", (compra_id,)).fetchone())
        asiento_compra(conn, compra_dict, user["id"])
        log_audit(conn, user, "compras", "create", "compras", compra_id, None, {"nro": nro_cbte, "total": str(total_ars)}, get_client_ip(request))

    return {"ok": True, "compra": compra_dict}


@router.post("/ordenes-pago")
def create_orden_pago(
    body: OPCreateIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    if not body.medios:
        raise HTTPException(status_code=400, detail="Agregá al menos un medio de pago.")
    obs = clean_text(body.observacion, field="Observación", max_len=300)
    now = now_iso()
    today = today_iso()

    parsed_medios = []
    for idx, m in enumerate(body.medios, start=1):
        med = clean_text(m.medio, field=f"Medio #{idx}", max_len=30, required=True).lower()
        if med not in ("efectivo", "transferencia", "mp", "cheque_endosado", "cheque_propio"):
            raise HTTPException(status_code=400, detail=f"Medio de pago inválido en OP: {med}")
        monto_m = q2(parse_money(m.monto, field=f"Importe medio #{idx}", allow_zero=False))
        parsed_medios.append({
            "medio": med,
            "monto": monto_m,
            "cuenta_tesoreria_id": m.cuenta_tesoreria_id,
            "cheque_id": m.cheque_id,
            "cheque_propio": m.cheque_propio,
            "referencia": clean_text(m.referencia, max_len=120),
        })

    with atomic_tx() as conn:
        prov = conn.execute("SELECT * FROM proveedores WHERE id = ?", (body.proveedor_id,)).fetchone()
        if not prov:
            raise HTTPException(status_code=404, detail="Proveedor no encontrado.")

        total_op = q2(sum((pm["monto"] for pm in parsed_medios), ZERO))
        nro_op = f"OP-{next_number(conn, 'orden_pago'):06d}"
        cur = conn.execute(
            """
            INSERT INTO ordenes_pago (nro_op, fecha, proveedor_id, total, observacion, estado, usuario_id, created_at)
            VALUES (?, ?, ?, ?, ?, 'emitida', ?, ?)
            """,
            (nro_op, now, body.proveedor_id, str(total_op), obs, user["id"], now),
        )
        op_id = cur.lastrowid

        if body.imputaciones:
            seen_comp = set()
            sum_imp = ZERO
            imps_clean = []
            for imp in body.imputaciones:
                if imp.compra_id in seen_comp:
                    raise HTTPException(status_code=400, detail="Compra duplicada en las imputaciones de la OP.")
                seen_comp.add(imp.compra_id)
                m_imp = q2(parse_money(imp.monto, field="Monto imputado", allow_zero=False))
                sum_imp = q2(sum_imp + m_imp)
                imps_clean.append((imp.compra_id, m_imp))
            if sum_imp > total_op + Decimal("0.01"):
                raise HTTPException(
                    status_code=400,
                    detail=f"El total imputado ({sum_imp}) supera el total de la Orden de Pago ({total_op}).",
                )
            for comp_id, m_imp in imps_clean:
                c_row = conn.execute("SELECT * FROM compras WHERE id = ? AND proveedor_id = ?", (comp_id, body.proveedor_id)).fetchone()
                if not c_row:
                    raise HTTPException(status_code=400, detail=f"Compra #{comp_id} no encontrada para este proveedor.")
                pend = q2(c_row["saldo_pendiente"])
                aplicar = min(m_imp, pend)
                if aplicar > ZERO:
                    rem = q2(pend - aplicar)
                    st = "pagada" if rem <= ZERO else "parcial"
                    conn.execute("UPDATE compras SET saldo_pendiente = ?, estado = ? WHERE id = ?", (str(rem), st, c_row["id"]))
                    conn.execute("UPDATE cc_proveedores SET saldo_pendiente_cbte = ? WHERE compra_id = ?", (str(rem), c_row["id"]))
                    conn.execute("INSERT INTO op_imputaciones (op_id, compra_id, monto_imputado) VALUES (?, ?, ?)", (op_id, c_row["id"], str(aplicar)))
        else:
            rest = total_op
            pend_compras = conn.execute(
                "SELECT * FROM compras WHERE proveedor_id = ? AND CAST(saldo_pendiente AS REAL) > 0 ORDER BY fecha ASC, id ASC",
                (body.proveedor_id,),
            ).fetchall()
            for c_row in pend_compras:
                if rest <= ZERO:
                    break
                pend = q2(c_row["saldo_pendiente"])
                aplicar = min(rest, pend)
                rem = q2(pend - aplicar)
                st = "pagada" if rem <= ZERO else "parcial"
                conn.execute("UPDATE compras SET saldo_pendiente = ?, estado = ? WHERE id = ?", (str(rem), st, c_row["id"]))
                conn.execute("UPDATE cc_proveedores SET saldo_pendiente_cbte = ? WHERE compra_id = ?", (str(rem), c_row["id"]))
                conn.execute("INSERT INTO op_imputaciones (op_id, compra_id, monto_imputado) VALUES (?, ?, ?)", (op_id, c_row["id"], str(aplicar)))
                rest = q2(rest - aplicar)

        medios_acc = []
        for pm in parsed_medios:
            monto_m = pm["monto"]
            med = pm["medio"]
            cheque_id = pm["cheque_id"]
            cuenta_id = pm["cuenta_tesoreria_id"]

            if med == "cheque_endosado":
                if not cheque_id:
                    raise HTTPException(status_code=400, detail="Seleccioná un cheque en cartera para endosar.")
                ch = conn.execute("SELECT * FROM cheques WHERE id = ? AND estado = 'en_cartera'", (cheque_id,)).fetchone()
                if not ch:
                    raise HTTPException(status_code=400, detail="Cheque no disponible en cartera.")
                monto_m = q2(ch["importe"])
                conn.execute(
                    "UPDATE cheques SET estado = 'endosado', proveedor_id = ?, op_id = ?, updated_at = ? WHERE id = ?",
                    (body.proveedor_id, op_id, now, cheque_id),
                )
                med_acc = "cheque"
            elif med == "cheque_propio":
                cp = pm["cheque_propio"] or {}
                f_cob = validate_iso_date(cp.get("fecha_cobro") or today, field="Fecha cobro cheque propio", required=True)
                validate_date_order(today, f_cob, "Fecha emisión", "Fecha cobro cheque")
                c_cur = conn.execute(
                    """
                    INSERT INTO cheques (origen, banco, numero, cuit_librador, librador_nombre, importe, fecha_emision, fecha_cobro, estado, proveedor_id, op_id, observaciones, created_at, updated_at)
                    VALUES ('propio', ?, ?, '', 'Emisión Propia', ?, ?, ?, 'endosado', ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_text(cp.get("banco") or "Banco Propio", max_len=80, required=True),
                        validate_code(cp.get("numero") or "S/N", field="Número cheque", required=True),
                        str(monto_m), today, f_cob, body.proveedor_id, op_id, f"OP {nro_op}", now, now,
                    ),
                )
                cheque_id = c_cur.lastrowid
                med_acc = "transferencia"
            else:
                if not cuenta_id:
                    if med == "efectivo":
                        r_c = conn.execute("SELECT id FROM cuentas_tesoreria WHERE tipo = 'caja' AND activo = 1 ORDER BY id ASC LIMIT 1").fetchone()
                    elif med == "mp":
                        r_c = conn.execute("SELECT id FROM cuentas_tesoreria WHERE tipo = 'billetera' AND activo = 1 ORDER BY id ASC LIMIT 1").fetchone()
                    else:
                        r_c = conn.execute("SELECT id FROM cuentas_tesoreria WHERE tipo = 'banco' AND activo = 1 ORDER BY id ASC LIMIT 1").fetchone()
                    cuenta_id = r_c["id"] if r_c else None
                if cuenta_id:
                    cta = conn.execute("SELECT saldo FROM cuentas_tesoreria WHERE id = ? AND activo = 1", (cuenta_id,)).fetchone()
                    if not cta:
                        raise HTTPException(status_code=400, detail="Cuenta de tesorería inválida o inactiva.")
                    new_sal = q2(D(cta["saldo"]) - monto_m)
                    conn.execute("UPDATE cuentas_tesoreria SET saldo = ? WHERE id = ?", (str(new_sal), cuenta_id))
                    conn.execute(
                        """
                        INSERT INTO tesoreria_movimientos (cuenta_id, fecha, tipo, monto, saldo_posterior, concepto, referencia_tipo, referencia_id, usuario_id, created_at)
                        VALUES (?, ?, 'egreso', ?, ?, ?, 'orden_pago', ?, ?, ?)
                        """,
                        (cuenta_id, now, str(monto_m), str(new_sal), f"OP {nro_op} - {prov['razon_social']}", op_id, user["id"], now),
                    )
                med_acc = med

            conn.execute(
                "INSERT INTO op_medios (op_id, medio, monto, cuenta_tesoreria_id, cheque_id, referencia) VALUES (?, ?, ?, ?, ?, ?)",
                (op_id, med, str(monto_m), cuenta_id, cheque_id, pm["referencia"]),
            )
            medios_acc.append({"medio": med_acc, "monto": str(monto_m)})

        nuevo_sal_p = q2(D(prov["saldo_cc"]) - total_op)
        conn.execute("UPDATE proveedores SET saldo_cc = ?, updated_at = ? WHERE id = ?", (str(nuevo_sal_p), now, body.proveedor_id))
        conn.execute(
            """
            INSERT INTO cc_proveedores (proveedor_id, fecha, fecha_vto, tipo, comprobante_ref, op_id, debe, haber, saldo_acumulado, saldo_pendiente_cbte, observacion, created_at)
            VALUES (?, ?, ?, 'op', ?, ?, '0.00', ?, ?, '0.00', ?, ?)
            """,
            (body.proveedor_id, today, today, nro_op, op_id, str(total_op), str(nuevo_sal_p), obs, now),
        )

        op_dict = dict(conn.execute("SELECT * FROM ordenes_pago WHERE id = ?", (op_id,)).fetchone())
        asiento_orden_pago(conn, op_dict, medios_acc, user["id"])
        log_audit(conn, user, "compras", "orden_pago", "ordenes_pago", op_id, None, {"nro": nro_op, "total": str(total_op)}, get_client_ip(request))

    return {"ok": True, "orden_pago": op_dict, "nuevo_saldo_proveedor": str(nuevo_sal_p)}


@router.get("/ordenes-pago/{op_id}/pdf")
def op_pdf(op_id: int, user: Dict = Depends(require_roles("admin", "encargado"))):
    with get_db() as conn:
        op = conn.execute("SELECT * FROM ordenes_pago WHERE id = ?", (op_id,)).fetchone()
        if not op:
            raise HTTPException(status_code=404, detail="Orden de Pago no encontrada")
        prov = conn.execute("SELECT * FROM proveedores WHERE id = ?", (op["proveedor_id"],)).fetchone()
        imps = [
            dict(r)
            for r in conn.execute(
                """
                SELECT oi.*, c.nro_cbte
                FROM op_imputaciones oi LEFT JOIN compras c ON c.id = oi.compra_id
                WHERE oi.op_id = ?
                """,
                (op_id,),
            ).fetchall()
        ]
        medios = [dict(r) for r in conn.execute("SELECT * FROM op_medios WHERE op_id = ?", (op_id,)).fetchall()]
        cfg = get_config_map(conn)
    pdf_bytes = generate_op_pdf(dict(op), dict(prov), imps, medios, cfg)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{op["nro_op"]}.pdf"'},
    )


# ==================== ESCANEO DE FACTURAS DE COMPRA (FOTO / PDF) ====================

@router.post("/compras/escanear")
async def escanear_factura_compra(
    request: Request,
    file: UploadFile = File(...),
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    content = await read_upload_limited(file, MAX_OCR_UPLOAD_BYTES, label="Factura")
    saved = save_and_compress_compra_upload(file.filename or "factura", file.content_type or "", content)
    now = now_iso()

    with get_db() as conn:
        cfg = get_config_map(conn)
    metodo, extracted = extract_invoice_data(saved, cfg)

    with atomic_tx() as conn:
        matched = auto_match_extracted(conn, extracted)
        cur = conn.execute(
            """
            INSERT INTO compra_adjuntos (
                compra_id, archivo_uuid, nombre_original, mime_type, tamano_bytes,
                metodo_extraccion, json_extraido, creado_por, creado_en
            ) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                saved["archivo_uuid"],
                saved["nombre_original"],
                saved["mime_type"],
                saved["tamano_bytes"],
                metodo,
                json.dumps(matched, default=str, ensure_ascii=False),
                user["id"],
                now,
            ),
        )
        adj_id = cur.lastrowid
        log_audit(conn, user, "compras", "escanear_factura", "compra_adjuntos", adj_id, None, {"metodo": metodo, "bytes": saved["tamano_bytes"]}, get_client_ip(request))

    return {
        "ok": True,
        "adjunto": {
            "id": adj_id,
            "nombre_original": saved["nombre_original"],
            "mime_type": saved["mime_type"],
            "tamano_bytes": saved["tamano_bytes"],
            "metodo_extraccion": metodo,
            "preview_url": f"/api/compras/adjuntos/{adj_id}",
        },
        "extraido": matched,
    }


@router.get("/compras/adjuntos/{adj_id}")
def get_compra_adjunto(
    adj_id: int,
    user: Dict = Depends(require_roles("admin", "encargado")),
):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM compra_adjuntos WHERE id = ?", (adj_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Adjunto no encontrado.")
    target = (COMPRAS_UPLOADS_DIR / row["archivo_uuid"]).resolve()
    if target.parent != COMPRAS_UPLOADS_DIR.resolve() or not target.exists():
        raise HTTPException(status_code=404, detail="Archivo adjunto no disponible en disco.")
    return FileResponse(str(target), media_type=row["mime_type"], filename=row["nombre_original"])
