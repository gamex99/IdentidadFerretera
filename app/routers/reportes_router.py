import csv
import io
from datetime import datetime
from decimal import Decimal
from typing import Dict

import openpyxl
from fastapi import APIRouter, Depends, Response

from app.auth import require_roles
from app.db import get_config_val, get_db
from app.money import D, ZERO, q2
from app.validators import sanitize_csv_cell, validate_date_order, validate_iso_date

router = APIRouter(prefix="/api/reportes", tags=["reportes"])


def _default_dates(desde: str, hasta: str):
    now = datetime.now()
    d = validate_iso_date(desde, field="Fecha desde") if desde else now.strftime("%Y-%m-01")
    h = validate_iso_date(hasta, field="Fecha hasta") if hasta else now.strftime("%Y-%m-%d")
    validate_date_order(d, h, "Fecha desde", "Fecha hasta")
    return d, h


@router.get("/rentabilidad")
def reporte_rentabilidad(
    desde: str = "",
    hasta: str = "",
    agrupar: str = "categoria",
    user: Dict = Depends(require_roles("admin", "encargado")),
):
    d, h = _default_dates(desde, hasta)
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT v.tipo, v.vendedor_nombre, vi.cantidad, vi.factor_conversion,
                   vi.subtotal_neto, vi.subtotal_total, vi.costo_unitario_hist,
                   COALESCE(c.nombre, 'Sin Categoría') AS categoria_nombre,
                   COALESCE(m.nombre, 'Sin Marca') AS marca_nombre
            FROM venta_items vi
            JOIN ventas v ON v.id = vi.venta_id
            LEFT JOIN productos p ON p.id = vi.producto_id
            LEFT JOIN categorias c ON c.id = p.categoria_id
            LEFT JOIN marcas m ON m.id = p.marca_id
            WHERE substr(v.fecha,1,10) BETWEEN ? AND ?
              AND v.estado = 'confirmada'
              AND v.tipo IN ('A','B','C','X','NC')
            """,
            (d, h),
        ).fetchall()

    agg: Dict[str, Dict[str, Decimal]] = {}
    for r in rows:
        if agrupar == "marca":
            key = r["marca_nombre"]
        elif agrupar == "vendedor":
            key = r["vendedor_nombre"] or "Sin Vendedor"
        else:
            key = r["categoria_nombre"]
        if key not in agg:
            agg[key] = {"ventas_neto": ZERO, "ventas_total": ZERO, "costo": ZERO, "unidades": ZERO}
        sign = Decimal("-1") if r["tipo"] == "NC" else Decimal("1")
        agg[key]["ventas_neto"] += sign * D(r["subtotal_neto"])
        agg[key]["ventas_total"] += sign * D(r["subtotal_total"])
        agg[key]["costo"] += sign * D(r["cantidad"]) * D(r["factor_conversion"]) * D(r["costo_unitario_hist"])
        agg[key]["unidades"] += sign * D(r["cantidad"])

    items = []
    tot_v = ZERO
    tot_c = ZERO
    for k, v in agg.items():
        vn = q2(v["ventas_neto"])
        vt = q2(v["ventas_total"])
        co = q2(v["costo"])
        gan = q2(vn - co)
        pct = q2((gan / vn) * Decimal("100")) if vn > ZERO else ZERO
        tot_v += vn
        tot_c += co
        items.append({
            "grupo": k,
            "unidades": str(q2(v["unidades"])),
            "ventas_neto": str(vn),
            "ventas_total": str(vt),
            "costo": str(co),
            "ganancia": str(gan),
            "margen_pct": str(pct),
        })
    items.sort(key=lambda x: float(x["ventas_total"]), reverse=True)
    return {
        "desde": d,
        "hasta": h,
        "agrupar": agrupar,
        "items": items,
        "totales": {
            "ventas_neto": str(q2(tot_v)),
            "costo": str(q2(tot_c)),
            "ganancia": str(q2(tot_v - tot_c)),
        },
    }


@router.get("/libro-iva-ventas")
def libro_iva_ventas(
    desde: str = "",
    hasta: str = "",
    formato: str = "json",
    user: Dict = Depends(require_roles("admin", "encargado")),
):
    d, h = _default_dates(desde, hasta)
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT fecha, tipo, pto_vta, nro_cbte, numero_completo, cliente_nombre, cliente_cuit,
                   cliente_cond_iva, neto, iva, percepcion_iibb, total, cae, arca_estado
            FROM ventas
            WHERE substr(fecha,1,10) BETWEEN ? AND ?
              AND estado = 'confirmada'
              AND tipo IN ('A','B','C','NC','ND')
            ORDER BY fecha ASC, id ASC
            """,
            (d, h),
        ).fetchall()

    data = []
    tot_neto = ZERO
    tot_iva = ZERO
    tot_perc = ZERO
    tot_final = ZERO
    for r in rows:
        sign = Decimal("-1") if r["tipo"] == "NC" else Decimal("1")
        n = q2(D(r["neto"]) * sign)
        iv = q2(D(r["iva"]) * sign)
        pe = q2(D(r["percepcion_iibb"]) * sign)
        to = q2(D(r["total"]) * sign)
        tot_neto += n
        tot_iva += iv
        tot_perc += pe
        tot_final += to
        data.append({
            "fecha": r["fecha"][:10],
            "tipo": r["tipo"],
            "numero": r["numero_completo"],
            "cliente": r["cliente_nombre"],
            "cuit": r["cliente_cuit"],
            "cond_iva": r["cliente_cond_iva"],
            "neto": str(n),
            "iva": str(iv),
            "percepcion_iibb": str(pe),
            "total": str(to),
            "cae": r["cae"] or "",
        })

    if formato == "csv":
        out = io.StringIO()
        w = csv.writer(out, delimiter=";")
        w.writerow(["Fecha", "Tipo", "Comprobante", "Cliente", "CUIT", "Cond IVA", "Neto", "IVA", "Percep IIBB", "Total", "CAE"])
        for r in data:
            w.writerow([
                sanitize_csv_cell(r["fecha"]),
                sanitize_csv_cell(r["tipo"]),
                sanitize_csv_cell(r["numero"]),
                sanitize_csv_cell(r["cliente"]),
                sanitize_csv_cell(r["cuit"]),
                sanitize_csv_cell(r["cond_iva"]),
                r["neto"], r["iva"], r["percepcion_iibb"], r["total"],
                sanitize_csv_cell(r["cae"]),
            ])
        w.writerow(["TOTALES", "", "", "", "", "", str(q2(tot_neto)), str(q2(tot_iva)), str(q2(tot_perc)), str(q2(tot_final)), ""])
        return Response(
            content=out.getvalue().encode("utf-8-sig"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="libro_iva_ventas_{d}_{h}.csv"'},
        )

    if formato == "xlsx":
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Libro IVA Ventas"
        ws.append(["Fecha", "Tipo", "Comprobante", "Cliente", "CUIT", "Cond IVA", "Neto", "IVA", "Percep IIBB", "Total", "CAE"])
        for r in data:
            ws.append([
                sanitize_csv_cell(r["fecha"]), sanitize_csv_cell(r["tipo"]), sanitize_csv_cell(r["numero"]),
                sanitize_csv_cell(r["cliente"]), sanitize_csv_cell(r["cuit"]), sanitize_csv_cell(r["cond_iva"]),
                float(r["neto"]), float(r["iva"]), float(r["percepcion_iibb"]), float(r["total"]), sanitize_csv_cell(r["cae"]),
            ])
        ws.append(["TOTALES", "", "", "", "", "", float(q2(tot_neto)), float(q2(tot_iva)), float(q2(tot_perc)), float(q2(tot_final)), ""])
        buf = io.BytesIO()
        wb.save(buf)
        return Response(
            content=buf.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="libro_iva_ventas_{d}_{h}.xlsx"'},
        )

    return {
        "desde": d, "hasta": h, "items": data,
        "totales": {"neto": str(q2(tot_neto)), "iva": str(q2(tot_iva)), "percepcion_iibb": str(q2(tot_perc)), "total": str(q2(tot_final))},
    }


@router.get("/libro-iva-compras")
def libro_iva_compras(
    desde: str = "",
    hasta: str = "",
    formato: str = "json",
    user: Dict = Depends(require_roles("admin", "encargado")),
):
    d, h = _default_dates(desde, hasta)
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT c.fecha, c.tipo_cbte, c.nro_cbte, p.razon_social, p.cuit, p.condicion_iva,
                   c.neto, c.iva, c.percepcion_iibb, c.percepcion_iva, c.retencion_ganancias, c.total
            FROM compras c
            JOIN proveedores p ON p.id = c.proveedor_id
            WHERE substr(c.fecha,1,10) BETWEEN ? AND ? AND c.estado != 'anulada'
            ORDER BY c.fecha ASC, c.id ASC
            """,
            (d, h),
        ).fetchall()

    data = []
    tot_neto = ZERO
    tot_iva = ZERO
    tot_perc = ZERO
    tot_final = ZERO
    for r in rows:
        n = q2(r["neto"])
        iv = q2(r["iva"])
        pe = q2(D(r["percepcion_iibb"]) + D(r["percepcion_iva"]) + D(r["retencion_ganancias"]))
        to = q2(r["total"])
        tot_neto += n
        tot_iva += iv
        tot_perc += pe
        tot_final += to
        data.append({
            "fecha": r["fecha"][:10],
            "tipo": r["tipo_cbte"],
            "numero": r["nro_cbte"],
            "proveedor": r["razon_social"],
            "cuit": r["cuit"],
            "cond_iva": r["condicion_iva"],
            "neto": str(n),
            "iva": str(iv),
            "percepciones": str(pe),
            "total": str(to),
        })

    if formato == "csv":
        out = io.StringIO()
        w = csv.writer(out, delimiter=";")
        w.writerow(["Fecha", "Tipo", "Comprobante", "Proveedor", "CUIT", "Cond IVA", "Neto", "IVA", "Percep/Ret", "Total"])
        for r in data:
            w.writerow([
                sanitize_csv_cell(r["fecha"]), sanitize_csv_cell(r["tipo"]), sanitize_csv_cell(r["numero"]),
                sanitize_csv_cell(r["proveedor"]), sanitize_csv_cell(r["cuit"]), sanitize_csv_cell(r["cond_iva"]),
                r["neto"], r["iva"], r["percepciones"], r["total"],
            ])
        w.writerow(["TOTALES", "", "", "", "", "", str(q2(tot_neto)), str(q2(tot_iva)), str(q2(tot_perc)), str(q2(tot_final))])
        return Response(
            content=out.getvalue().encode("utf-8-sig"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="libro_iva_compras_{d}_{h}.csv"'},
        )

    if formato == "xlsx":
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Libro IVA Compras"
        ws.append(["Fecha", "Tipo", "Comprobante", "Proveedor", "CUIT", "Cond IVA", "Neto", "IVA", "Percep/Ret", "Total"])
        for r in data:
            ws.append([
                sanitize_csv_cell(r["fecha"]), sanitize_csv_cell(r["tipo"]), sanitize_csv_cell(r["numero"]),
                sanitize_csv_cell(r["proveedor"]), sanitize_csv_cell(r["cuit"]), sanitize_csv_cell(r["cond_iva"]),
                float(r["neto"]), float(r["iva"]), float(r["percepciones"]), float(r["total"]),
            ])
        buf = io.BytesIO()
        wb.save(buf)
        return Response(
            content=buf.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="libro_iva_compras_{d}_{h}.xlsx"'},
        )

    return {
        "desde": d, "hasta": h, "items": data,
        "totales": {"neto": str(q2(tot_neto)), "iva": str(q2(tot_iva)), "percepciones": str(q2(tot_perc)), "total": str(q2(tot_final))},
    }


@router.get("/contabilidad")
def reporte_contabilidad(
    desde: str = "",
    hasta: str = "",
    user: Dict = Depends(require_roles("admin", "encargado")),
):
    d, h = _default_dates(desde, hasta)
    with get_db() as conn:
        activa = get_config_val(conn, "contabilidad_activa", "0") == "1"
        asientos_rows = conn.execute(
            "SELECT * FROM asientos WHERE fecha BETWEEN ? AND ? ORDER BY numero DESC LIMIT 200",
            (d, h),
        ).fetchall()
        diario = []
        for a in asientos_rows:
            lineas = [
                dict(l)
                for l in conn.execute(
                    """
                    SELECT ai.*, pc.codigo AS cuenta_codigo, pc.nombre AS cuenta_nombre
                    FROM asiento_items ai
                    JOIN plan_cuentas pc ON pc.id = ai.cuenta_id
                    WHERE ai.asiento_id = ?
                    """,
                    (a["id"],),
                ).fetchall()
            ]
            da = dict(a)
            da["lineas"] = lineas
            diario.append(da)

        bal_rows = conn.execute(
            """
            SELECT pc.codigo, pc.nombre, pc.tipo,
                   COALESCE(SUM(CAST(ai.debe AS REAL)), 0) AS sum_debe,
                   COALESCE(SUM(CAST(ai.haber AS REAL)), 0) AS sum_haber
            FROM plan_cuentas pc
            LEFT JOIN asiento_items ai ON ai.cuenta_id = pc.id
            LEFT JOIN asientos a ON a.id = ai.asiento_id AND a.fecha BETWEEN ? AND ?
            WHERE a.id IS NOT NULL
            GROUP BY pc.id
            ORDER BY pc.codigo ASC
            """,
            (d, h),
        ).fetchall()
        balance = []
        tot_debe = ZERO
        tot_haber = ZERO
        ingresos = ZERO
        egresos = ZERO
        for r in bal_rows:
            sd = q2(r["sum_debe"])
            sh = q2(r["sum_haber"])
            tot_debe += sd
            tot_haber += sh
            saldo_deudor = q2(sd - sh) if sd > sh else ZERO
            saldo_acreedor = q2(sh - sd) if sh > sd else ZERO
            if r["tipo"] == "ingreso":
                ingresos += (sh - sd)
            elif r["tipo"] == "egreso":
                egresos += (sd - sh)
            balance.append({
                "codigo": r["codigo"],
                "nombre": r["nombre"],
                "tipo": r["tipo"],
                "debe": str(sd),
                "haber": str(sh),
                "saldo_deudor": str(saldo_deudor),
                "saldo_acreedor": str(saldo_acreedor),
            })

    return {
        "contabilidad_activa": activa,
        "desde": d,
        "hasta": h,
        "libro_diario": diario,
        "balance": balance,
        "totales_balance": {
            "debe": str(q2(tot_debe)),
            "haber": str(q2(tot_haber)),
            "cuadrado": q2(tot_debe) == q2(tot_haber),
        },
        "estado_resultados": {
            "ingresos": str(q2(ingresos)),
            "egresos": str(q2(egresos)),
            "resultado_neto": str(q2(ingresos - egresos)),
        },
    }
