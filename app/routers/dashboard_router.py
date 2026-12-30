from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, Tuple

from fastapi import APIRouter, Depends, Query

from app.auth import require_user
from app.db import TZ_AR, get_db, get_db_version
from app.money import D, ZERO, q2

router = APIRouter(prefix="/api", tags=["dashboard"])

_DASH_CACHE: Dict[Tuple[Any, ...], Dict[str, Any]] = {}


@router.get("/dashboard/summary")
def dashboard_summary(user: Dict = Depends(require_user)):
    now_ar = datetime.now(TZ_AR)
    today = now_ar.strftime("%Y-%m-%d")
    tomorrow = (now_ar + timedelta(days=1)).strftime("%Y-%m-%d")
    month_start = now_ar.strftime("%Y-%m-01")
    d30_start = (now_ar - timedelta(days=29)).strftime("%Y-%m-%d")
    d48h_end = (now_ar + timedelta(days=2)).strftime("%Y-%m-%d")

    is_cajero = user["rol"] == "cajero"
    cache_key = (get_db_version(), today, is_cajero)
    cached = _DASH_CACHE.get(cache_key)
    if cached is not None:
        return cached

    with get_db() as conn:
        # Ventas hoy (SARGable date range using idx_ventas_estado_fecha)
        v_hoy_rows = conn.execute(
            """
            SELECT tipo, total FROM ventas
            WHERE estado = 'confirmada' AND fecha >= ? AND fecha < ? AND tipo IN ('A','B','C','X','ND','NC')
            """,
            (today, tomorrow),
        ).fetchall()
        ventas_hoy = ZERO
        cant_hoy = 0
        for r in v_hoy_rows:
            if r["tipo"] == "NC":
                ventas_hoy -= D(r["total"])
            else:
                ventas_hoy += D(r["total"])
                cant_hoy += 1

        # Ventas mes + margen real mes (SARGable)
        v_mes_rows = conn.execute(
            """
            SELECT id, tipo, total, iva FROM ventas
            WHERE estado = 'confirmada' AND fecha >= ? AND tipo IN ('A','B','C','X','ND','NC')
            """,
            (month_start,),
        ).fetchall()
        ventas_mes = ZERO
        ventas_mes_neto = ZERO
        for r in v_mes_rows:
            sign = Decimal("-1") if r["tipo"] == "NC" else Decimal("1")
            ventas_mes += sign * D(r["total"])
            ventas_mes_neto += sign * (D(r["total"]) - D(r["iva"]))

        cmv_rows = conn.execute(
            """
            SELECT v.tipo, vi.cantidad, vi.factor_conversion, vi.costo_unitario_hist
            FROM venta_items vi
            JOIN ventas v ON v.id = vi.venta_id
            WHERE v.estado = 'confirmada' AND v.fecha >= ? AND v.tipo IN ('A','B','C','X','NC')
            """,
            (month_start,),
        ).fetchall()
        costo_mes = ZERO
        for r in cmv_rows:
            sign = Decimal("-1") if r["tipo"] == "NC" else Decimal("1")
            costo_mes += sign * D(r["cantidad"]) * D(r["factor_conversion"]) * D(r["costo_unitario_hist"])

        margen_real_mes = q2(ventas_mes_neto - costo_mes)
        margen_pct_mes = q2((margen_real_mes / ventas_mes_neto) * Decimal("100")) if ventas_mes_neto > ZERO else ZERO

        # Efectivo en caja (caja abierta o cuenta Caja Mostrador)
        caja_abierta = conn.execute(
            "SELECT * FROM caja_turnos WHERE estado = 'abierta' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if caja_abierta:
            efectivo_caja = q2(
                D(caja_abierta["monto_inicial"])
                + D(caja_abierta["total_ventas_efectivo"])
                + D(caja_abierta["total_cobranzas_ef"])
                + D(caja_abierta["total_ingresos"])
                - D(caja_abierta["total_retiros"])
            )
        else:
            c_row = conn.execute(
                "SELECT saldo FROM cuentas_tesoreria WHERE tipo = 'caja' AND activo = 1 ORDER BY id ASC LIMIT 1"
            ).fetchone()
            efectivo_caja = q2(c_row["saldo"]) if c_row else ZERO

        # Deuda Cta Cte total
        cc_rows = conn.execute("SELECT saldo_cc FROM clientes WHERE activo = 1").fetchall()
        deuda_cta_cte = q2(sum((D(r["saldo_cc"]) for r in cc_rows if D(r["saldo_cc"]) > ZERO), ZERO))
        deudores_count = sum(1 for r in cc_rows if D(r["saldo_cc"]) > ZERO)

        # Stock critico (excluye servicios)
        prod_rows = conn.execute(
            "SELECT id, codigo, nombre, stock, stock_minimo, punto_pedido, unidad FROM productos WHERE activo = 1 AND COALESCE(tipo_item, 'producto') != 'servicio'"
        ).fetchall()
        stock_critico_list = []
        for p in prod_rows:
            if D(p["stock"]) <= D(p["stock_minimo"]):
                stock_critico_list.append({
                    "id": p["id"],
                    "codigo": p["codigo"],
                    "nombre": p["nombre"],
                    "stock": str(D(p["stock"])),
                    "stock_minimo": str(D(p["stock_minimo"])),
                    "unidad": p["unidad"],
                })

        # Cheques por vencer 48h
        ch_rows = conn.execute(
            """
            SELECT id, banco, numero, librador_nombre, importe, fecha_cobro, estado
            FROM cheques
            WHERE estado = 'en_cartera' AND fecha_cobro <= ?
            ORDER BY fecha_cobro ASC
            """,
            (d48h_end,),
        ).fetchall()
        cheques_48h = [dict(r) for r in ch_rows]
        cheques_48h_total = q2(sum((D(r["importe"]) for r in ch_rows), ZERO))

        # Chart: Ventas ultimos 30 dias (SARGable)
        v30_rows = conn.execute(
            """
            SELECT substr(fecha,1,10) AS dia, tipo, total
            FROM ventas
            WHERE estado = 'confirmada' AND fecha >= ? AND tipo IN ('A','B','C','X','ND','NC')
            """,
            (d30_start,),
        ).fetchall()
        by_day: Dict[str, Decimal] = {}
        for i in range(30):
            day_str = (now_ar - timedelta(days=29 - i)).strftime("%Y-%m-%d")
            by_day[day_str] = ZERO
        for r in v30_rows:
            d_key = r["dia"]
            if d_key in by_day:
                by_day[d_key] += (-D(r["total"]) if r["tipo"] == "NC" else D(r["total"]))

        chart_30d = {
            "labels": [k[5:] for k in by_day.keys()],
            "values": [float(q2(v)) for v in by_day.values()],
        }

        # Donut: Medios de pago del mes (SARGable)
        mp_rows = conn.execute(
            """
            SELECT vp.medio, vp.monto, vp.recargo_monto
            FROM venta_pagos vp
            JOIN ventas v ON v.id = vp.venta_id
            WHERE v.estado = 'confirmada' AND v.fecha >= ? AND v.tipo IN ('A','B','C','X','ND')
            """,
            (month_start,),
        ).fetchall()
        mp_totals: Dict[str, Decimal] = {}
        for r in mp_rows:
            m = r["medio"]
            mp_totals[m] = mp_totals.get(m, ZERO) + D(r["monto"]) + D(r["recargo_monto"])
        chart_medios = {
            "labels": list(mp_totals.keys()),
            "values": [float(q2(v)) for v in mp_totals.values()],
        }

        # Top 10 productos (ultimos 30 dias, SARGable)
        top_rows = conn.execute(
            """
            SELECT vi.codigo, vi.descripcion,
                   SUM(CAST(vi.cantidad AS REAL)) AS cant,
                   SUM(CAST(vi.subtotal_total AS REAL)) AS total
            FROM venta_items vi
            JOIN ventas v ON v.id = vi.venta_id
            WHERE v.estado = 'confirmada' AND v.fecha >= ? AND v.tipo IN ('A','B','C','X')
            GROUP BY vi.codigo, vi.descripcion
            ORDER BY total DESC
            LIMIT 10
            """,
            (d30_start,),
        ).fetchall()
        top_productos = [
            {
                "codigo": r["codigo"],
                "descripcion": r["descripcion"],
                "cantidad": str(q2(r["cant"])),
                "total": str(q2(r["total"])),
            }
            for r in top_rows
        ]

        # Top deudores
        deudores_top = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, nombre, cuit_dni, whatsapp, saldo_cc, limite_credito
                FROM clientes
                WHERE activo = 1 AND CAST(saldo_cc AS REAL) > 0
                ORDER BY CAST(saldo_cc AS REAL) DESC
                LIMIT 8
                """
            ).fetchall()
        ]

    result = {
        "kpis": {
            "ventas_hoy": str(q2(ventas_hoy)),
            "cant_ventas_hoy": cant_hoy,
            "ventas_mes": "0.00" if is_cajero else str(q2(ventas_mes)),
            "margen_real_mes": "0.00" if is_cajero else str(margen_real_mes),
            "margen_pct_mes": "0.00" if is_cajero else str(margen_pct_mes),
            "efectivo_caja": str(efectivo_caja),
            "caja_abierta": bool(caja_abierta),
            "deuda_cta_cte": str(deuda_cta_cte),
            "deudores_count": deudores_count,
            "stock_critico_count": len(stock_critico_list),
            "cheques_48h_count": 0 if is_cajero else len(cheques_48h),
            "cheques_48h_total": "0.00" if is_cajero else str(cheques_48h_total),
        },
        "chart_30d": chart_30d,
        "chart_medios": chart_medios,
        "top_productos": top_productos,
        "stock_critico": stock_critico_list[:10],
        "deudores_top": deudores_top,
        "cheques_48h": [] if is_cajero else cheques_48h[:8],
    }
    if len(_DASH_CACHE) > 8:
        _DASH_CACHE.clear()
    _DASH_CACHE[cache_key] = result
    return result


@router.get("/global-search")
def global_search(q: str = Query("", min_length=1), user: Dict = Depends(require_user)):
    term = f"%{q.strip()}%"
    with get_db() as conn:
        prods = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, codigo, codigo_barras, nombre, stock, precio_l1, unidad
                FROM productos
                WHERE activo = 1 AND (codigo LIKE ? OR codigo_barras LIKE ? OR nombre LIKE ?)
                ORDER BY nombre ASC LIMIT 8
                """,
                (term, term, term),
            ).fetchall()
        ]
        clis = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, nombre, cuit_dni, condicion_iva, saldo_cc
                FROM clientes
                WHERE activo = 1 AND (nombre LIKE ? OR cuit_dni LIKE ? OR codigo LIKE ?)
                ORDER BY nombre ASC LIMIT 8
                """,
                (term, term, term),
            ).fetchall()
        ]
        cbtes = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, tipo, numero_completo, fecha, cliente_nombre, total, estado
                FROM ventas
                WHERE numero_completo LIKE ? OR cliente_nombre LIKE ?
                ORDER BY id DESC LIMIT 8
                """,
                (term, term),
            ).fetchall()
        ]
    return {"productos": prods, "clientes": clis, "comprobantes": cbtes}
