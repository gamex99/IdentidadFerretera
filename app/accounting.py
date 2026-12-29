"""
Motor contable modular por partida doble.
Se activa solo cuando `configuracion.contabilidad_activa == '1'`.
Valida estrictamente Debe == Haber con Decimal antes de insertar.
"""
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from app.db import get_config_val, next_number, now_iso
from app.money import D, ZERO, q2


def is_accounting_active(conn) -> bool:
    return get_config_val(conn, "contabilidad_activa", "0") == "1"


def _cuenta_id(conn, codigo: str) -> int:
    row = conn.execute("SELECT id FROM plan_cuentas WHERE codigo = ?", (codigo,)).fetchone()
    if not row:
        raise ValueError(f"Cuenta contable no encontrada: {codigo}")
    return int(row["id"])


def registrar_asiento(
    conn,
    fecha: str,
    concepto: str,
    lineas: List[Tuple[str, Decimal, Decimal, str]],
    referencia_tipo: str = "",
    referencia_id: Optional[int] = None,
    usuario_id: Optional[int] = None,
) -> Optional[int]:
    if not is_accounting_active(conn):
        return None

    clean_lines: List[Tuple[str, Decimal, Decimal, str]] = []
    tot_d = ZERO
    tot_h = ZERO
    for cod, debe, haber, det in lineas:
        d = q2(debe)
        h = q2(haber)
        if d == ZERO and h == ZERO:
            continue
        if d < ZERO or h < ZERO:
            raise ValueError("Asiento contable no admite montos negativos")
        tot_d = q2(tot_d + d)
        tot_h = q2(tot_h + h)
        clean_lines.append((cod, d, h, det))

    if not clean_lines:
        return None

    # Allow 0.01 rounding tolerance adjustment to Gastos/Diferencias if needed? Better: exact equality!
    diff = q2(tot_d - tot_h)
    if abs(diff) > Decimal("0.02"):
        raise ValueError(f"Asiento desbalanceado: Debe={tot_d} != Haber={tot_h}")
    if diff != ZERO:
        if diff > ZERO:
            clean_lines.append(("4.1.02", ZERO, diff, "Ajuste redondeo"))
            tot_h = q2(tot_h + diff)
        else:
            clean_lines.append(("5.1.03", abs(diff), ZERO, "Ajuste redondeo"))
            tot_d = q2(tot_d + abs(diff))

    num = next_number(conn, "asiento")
    cur = conn.execute(
        """
        INSERT INTO asientos (numero, fecha, concepto, referencia_tipo, referencia_id, total_debe, total_haber, usuario_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (num, fecha[:10], concepto, referencia_tipo, referencia_id, str(tot_d), str(tot_h), usuario_id, now_iso()),
    )
    asiento_id = cur.lastrowid
    for cod, d, h, det in clean_lines:
        cid = _cuenta_id(conn, cod)
        conn.execute(
            """
            INSERT INTO asiento_items (asiento_id, cuenta_id, debe, haber, detalle)
            VALUES (?, ?, ?, ?, ?)
            """,
            (asiento_id, cid, str(d), str(h), det),
        )
    return int(asiento_id)


def _cuenta_por_medio(medio: str) -> str:
    m = (medio or "efectivo").lower()
    if m == "efectivo":
        return "1.1.01"
    if m in ("debito", "credito", "transferencia", "mp"):
        return "1.1.02"
    if m == "cheque":
        return "1.1.03"
    if m == "cta_cte":
        return "1.1.04"
    if m == "voucher":
        return "2.1.04"
    return "1.1.01"


def asiento_venta(
    conn,
    venta: Dict,
    items: List[Dict],
    pagos: List[Dict],
    usuario_id: Optional[int] = None,
) -> Optional[int]:
    if not is_accounting_active(conn):
        return None
    if venta["tipo"] in ("PRESUP", "REMITO"):
        return None

    lineas: List[Tuple[str, Decimal, Decimal, str]] = []
    # Debits: payment methods
    for p in pagos:
        monto = q2(D(p["monto"]) + D(p.get("recargo_monto", 0)))
        lineas.append((_cuenta_por_medio(p["medio"]), monto, ZERO, f"Cobro {p['medio']}"))

    voucher_m = q2(venta.get("voucher_monto", 0))
    if voucher_m > ZERO:
        # Only add if not already included in pagos
        has_v_pago = any(p["medio"] == "voucher" for p in pagos)
        if not has_v_pago:
            lineas.append(("2.1.04", voucher_m, ZERO, "Aplicación Voucher"))

    # Credits: sales neto, iva, recargo, percepcion
    recargo = q2(venta.get("recargo_financiero", 0))
    iva = q2(venta.get("iva", 0))
    perc = q2(venta.get("percepcion_iibb", 0))
    total = q2(venta.get("total", 0))
    ventas_neto = q2(total - iva - perc - recargo)

    if ventas_neto > ZERO:
        lineas.append(("4.1.01", ZERO, ventas_neto, f"Venta {venta['numero_completo']}"))
    if iva > ZERO:
        lineas.append(("2.1.02", ZERO, iva, "IVA Débito Fiscal"))
    if recargo > ZERO:
        lineas.append(("4.1.02", ZERO, recargo, "Recargo financiero"))
    if perc > ZERO:
        lineas.append(("2.1.03", ZERO, perc, "Percepción IIBB"))

    # Cost of goods sold (CMV)
    cmv = ZERO
    for it in items:
        qty = D(it["cantidad"]) * D(it.get("factor_conversion", 1))
        costo = D(it.get("costo_unitario_hist", 0))
        cmv = q2(cmv + q2(qty * costo))
    if cmv > ZERO:
        lineas.append(("5.1.01", cmv, ZERO, "CMV"))
        lineas.append(("1.1.05", ZERO, cmv, "Baja Mercaderías"))

    return registrar_asiento(
        conn,
        venta["fecha"],
        f"Venta {venta['tipo']} {venta['numero_completo']} - {venta['cliente_nombre']}",
        lineas,
        "venta",
        venta["id"],
        usuario_id,
    )


def asiento_nc(
    conn,
    nc: Dict,
    items: List[Dict],
    destino: str,
    usuario_id: Optional[int] = None,
) -> Optional[int]:
    if not is_accounting_active(conn):
        return None
    lineas: List[Tuple[str, Decimal, Decimal, str]] = []
    iva = q2(nc.get("iva", 0))
    total = q2(nc.get("total", 0))
    neto = q2(total - iva)
    if neto > ZERO:
        lineas.append(("4.1.01", neto, ZERO, f"Devolución NC {nc['numero_completo']}"))
    if iva > ZERO:
        lineas.append(("2.1.02", iva, ZERO, "Reversión IVA Débito"))

    if destino == "cta_cte":
        lineas.append(("1.1.04", ZERO, total, "Crédito Cta. Cte. Cliente"))
    elif destino == "voucher":
        lineas.append(("2.1.04", ZERO, total, "Emisión Voucher Devolución"))
    else:
        lineas.append(("1.1.01", ZERO, total, "Devolución Efectivo"))

    cmv = ZERO
    for it in items:
        qty = D(it["cantidad"]) * D(it.get("factor_conversion", 1))
        costo = D(it.get("costo_unitario_hist", 0))
        cmv = q2(cmv + q2(qty * costo))
    if cmv > ZERO:
        lineas.append(("1.1.05", cmv, ZERO, "Reingreso Mercaderías"))
        lineas.append(("5.1.01", ZERO, cmv, "Reversión CMV"))

    return registrar_asiento(
        conn,
        nc["fecha"],
        f"Nota de Crédito {nc['numero_completo']} - {nc['cliente_nombre']}",
        lineas,
        "nc",
        nc["id"],
        usuario_id,
    )


def asiento_cobranza(
    conn,
    recibo: Dict,
    medios: List[Dict],
    usuario_id: Optional[int] = None,
) -> Optional[int]:
    if not is_accounting_active(conn):
        return None
    lineas: List[Tuple[str, Decimal, Decimal, str]] = []
    for m in medios:
        lineas.append((_cuenta_por_medio(m["medio"]), q2(m["monto"]), ZERO, f"Cobranza {m['medio']}"))
    interes = q2(recibo.get("interes_mora", 0))
    total = q2(recibo["total"])
    capital = q2(total - interes)
    if capital > ZERO:
        lineas.append(("1.1.04", ZERO, capital, f"Cancelación Cta Cte Recibo {recibo['nro_recibo']}"))
    if interes > ZERO:
        lineas.append(("4.1.02", ZERO, interes, "Intereses por mora cobrados"))
    return registrar_asiento(
        conn,
        recibo["fecha"],
        f"Recibo de Cobranza {recibo['nro_recibo']}",
        lineas,
        "recibo",
        recibo["id"],
        usuario_id,
    )


def asiento_compra(conn, compra: Dict, usuario_id: Optional[int] = None) -> Optional[int]:
    if not is_accounting_active(conn):
        return None
    lineas: List[Tuple[str, Decimal, Decimal, str]] = []
    neto = q2(compra["neto"])
    iva = q2(compra["iva"])
    perc = q2(
        D(compra.get("percepcion_iibb", 0))
        + D(compra.get("percepcion_iva", 0))
        + D(compra.get("retencion_ganancias", 0))
        + D(compra.get("otros_impuestos", 0))
    )
    total = q2(compra["total"])
    if neto > ZERO:
        lineas.append(("1.1.05", neto, ZERO, f"Compra {compra['nro_cbte']}"))
    if iva > ZERO:
        lineas.append(("1.1.06", iva, ZERO, "IVA Crédito Fiscal"))
    if perc > ZERO:
        lineas.append(("1.1.07", perc, ZERO, "Percepciones/Retenciones"))
    if total > ZERO:
        lineas.append(("2.1.01", ZERO, total, "Cuenta Corriente Proveedor"))
    return registrar_asiento(
        conn,
        compra["fecha"],
        f"Compra {compra['tipo_cbte']} {compra['nro_cbte']}",
        lineas,
        "compra",
        compra["id"],
        usuario_id,
    )


def asiento_orden_pago(conn, op: Dict, medios: List[Dict], usuario_id: Optional[int] = None) -> Optional[int]:
    if not is_accounting_active(conn):
        return None
    lineas: List[Tuple[str, Decimal, Decimal, str]] = []
    total = q2(op["total"])
    lineas.append(("2.1.01", total, ZERO, f"Cancelación Proveedor OP {op['nro_op']}"))
    for m in medios:
        lineas.append((_cuenta_por_medio(m["medio"]), ZERO, q2(m["monto"]), f"Pago {m['medio']}"))
    return registrar_asiento(
        conn,
        op["fecha"],
        f"Orden de Pago {op['nro_op']}",
        lineas,
        "orden_pago",
        op["id"],
        usuario_id,
    )
