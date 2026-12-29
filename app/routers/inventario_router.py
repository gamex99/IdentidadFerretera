import csv
import io
from decimal import Decimal
from typing import Any, Dict, List, Optional

import openpyxl
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app.auth import get_client_ip, log_audit, require_csrf, require_roles, require_user
from app.db import atomic_tx, get_config_map, get_config_val, get_db, now_iso
from app.money import D, ZERO, calc_costo_ars, q2, q3
from app.pdf_service import generate_inventario_pdf
from app.validators import clean_text, parse_qty, sanitize_csv_cell

router = APIRouter(prefix="/api/inventario", tags=["inventario"])


class SesionCreateIn(BaseModel):
    nombre: str
    alcance: str = "total"  # total | categoria | ubicacion | proveedor
    filtro_id: Optional[int] = None
    observaciones: str = ""


class ContarIn(BaseModel):
    producto_id: int
    cantidad: str
    modo_carga: str = "reemplazar"  # reemplazar | sumar


class ConciliarIn(BaseModel):
    observaciones: str = ""


def _scope_where(alcance: str, filtro_id: Optional[int]):
    where = ["p.activo = 1", "COALESCE(p.tipo_item, 'producto') != 'servicio'"]
    params: List[Any] = []
    if alcance == "categoria" and filtro_id:
        where.append("p.categoria_id = ?")
        params.append(filtro_id)
    elif alcance == "ubicacion" and filtro_id:
        where.append("p.ubicacion_id = ?")
        params.append(filtro_id)
    elif alcance == "proveedor" and filtro_id:
        where.append("p.proveedor_id = ?")
        params.append(filtro_id)
    return " AND ".join(where), params


@router.get("/sesiones")
def list_sesiones(user: Dict = Depends(require_user)):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT s.*,
                   (SELECT COUNT(*) FROM inventario_conteos ic WHERE ic.sesion_id = s.id) AS total_contados,
                   (SELECT COUNT(*) FROM inventario_conteos ic WHERE ic.sesion_id = s.id AND CAST(ic.diferencia AS REAL) != 0) AS con_diferencias,
                   (SELECT COALESCE(SUM(CAST(ic.impacto_valorizado AS REAL)), 0) FROM inventario_conteos ic WHERE ic.sesion_id = s.id) AS impacto_neto
            FROM inventario_sesiones s
            ORDER BY s.id DESC LIMIT 50
            """
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/sesiones")
def create_sesion(
    body: SesionCreateIn,
    request: Request,
    user: Dict = Depends(require_user),
    _csrf: Dict = Depends(require_csrf),
):
    nombre = clean_text(body.nombre, field="Nombre de sesión", max_len=140, required=True)
    alcance = clean_text(body.alcance or "total", max_len=20).lower()
    if alcance not in ("total", "categoria", "ubicacion", "proveedor"):
        raise HTTPException(status_code=400, detail="Alcance inválido (total, categoria, ubicacion o proveedor).")
    obs = clean_text(body.observaciones, field="Observaciones", max_len=300)
    now = now_iso()

    with atomic_tx() as conn:
        cur = conn.execute(
            """
            INSERT INTO inventario_sesiones (nombre, alcance, filtro_id, estado, creada_por, creada_por_nombre, creada_en, observaciones)
            VALUES (?, ?, ?, 'abierta', ?, ?, ?, ?)
            """,
            (nombre, alcance, body.filtro_id, user["id"], user["nombre"], now, obs),
        )
        sid = cur.lastrowid
        log_audit(conn, user, "inventario", "crear_sesion", "inventario_sesiones", sid, None, {"nombre": nombre, "alcance": alcance}, get_client_ip(request))
        row = conn.execute("SELECT * FROM inventario_sesiones WHERE id = ?", (sid,)).fetchone()
    return {"ok": True, "sesion": dict(row)}


@router.get("/sesiones/{sesion_id}")
def get_sesion_detalle(
    sesion_id: int,
    filtro: str = "todos",  # todos | pendientes | contados | diferencias
    q: str = "",
    user: Dict = Depends(require_user),
):
    with get_db() as conn:
        ses = conn.execute("SELECT * FROM inventario_sesiones WHERE id = ?", (sesion_id,)).fetchone()
        if not ses:
            raise HTTPException(status_code=404, detail="Sesión de inventario no encontrada.")

        where_sql, params = _scope_where(ses["alcance"], ses["filtro_id"])
        q_clean = clean_text(q, max_len=100)
        if q_clean:
            like = f"%{q_clean}%"
            where_sql += " AND (p.codigo LIKE ? OR p.codigo_barras LIKE ? OR p.nombre LIKE ?)"
            params.extend([like, like, like])

        prods = conn.execute(
            f"""
            SELECT p.id, p.codigo, p.codigo_barras, p.nombre, p.unidad, p.permite_decimal,
                   p.stock, p.moneda_costo, p.costo_neto, u.codigo AS ubicacion_codigo,
                   ic.id AS conteo_id, ic.stock_teorico_snapshot, ic.cantidad_contada,
                   ic.diferencia, ic.costo_unitario_snapshot, ic.impacto_valorizado,
                   ic.modo_carga, ic.contado_por_nombre, ic.actualizado_en
            FROM productos p
            LEFT JOIN ubicaciones u ON u.id = p.ubicacion_id
            LEFT JOIN inventario_conteos ic ON ic.producto_id = p.id AND ic.sesion_id = ?
            WHERE {where_sql}
            ORDER BY COALESCE(u.codigo, 'ZZZ') ASC, p.nombre ASC
            LIMIT 500
            """,
            [sesion_id] + params,
        ).fetchall()

        all_conteos = conn.execute(
            "SELECT * FROM inventario_conteos WHERE sesion_id = ?", (sesion_id,)
        ).fetchall()

        sobrantes = 0
        faltantes = 0
        exactos = 0
        impacto_neto = ZERO
        impacto_sobrantes = ZERO
        impacto_faltantes = ZERO
        for c in all_conteos:
            diff = D(c["diferencia"])
            imp = D(c["impacto_valorizado"])
            impacto_neto += imp
            if diff > ZERO:
                sobrantes += 1
                impacto_sobrantes += imp
            elif diff < ZERO:
                faltantes += 1
                impacto_faltantes += imp
            else:
                exactos += 1

        items = []
        for r in prods:
            d = dict(r)
            contado = d["conteo_id"] is not None
            diff = D(d["diferencia"]) if contado else ZERO
            if filtro == "pendientes" and contado:
                continue
            if filtro == "contados" and not contado:
                continue
            if filtro == "diferencias" and (not contado or diff == ZERO):
                continue
            d["ya_contado"] = contado
            items.append(d)

    return {
        "sesion": dict(ses),
        "items": items,
        "resumen": {
            "total_alcance": len(prods),
            "contados": len(all_conteos),
            "pendientes": max(0, len(prods) - len(all_conteos)),
            "exactos": exactos,
            "sobrantes": sobrantes,
            "faltantes": faltantes,
            "impacto_sobrantes": str(q2(impacto_sobrantes)),
            "impacto_faltantes": str(q2(impacto_faltantes)),
            "impacto_neto": str(q2(impacto_neto)),
        },
    }


@router.post("/sesiones/{sesion_id}/contar")
def registrar_conteo(
    sesion_id: int,
    body: ContarIn,
    user: Dict = Depends(require_user),
    _csrf: Dict = Depends(require_csrf),
):
    modo = (body.modo_carga or "reemplazar").lower()
    if modo not in ("reemplazar", "sumar"):
        raise HTTPException(status_code=400, detail="Modo de carga inválido (reemplazar o sumar).")
    now = now_iso()

    with atomic_tx() as conn:
        ses = conn.execute("SELECT * FROM inventario_sesiones WHERE id = ?", (sesion_id,)).fetchone()
        if not ses:
            raise HTTPException(status_code=404, detail="Sesión de inventario no encontrada.")
        if ses["estado"] != "abierta":
            raise HTTPException(status_code=400, detail="No se pueden cargar conteos en una sesión cerrada o cancelada.")

        prod = conn.execute("SELECT * FROM productos WHERE id = ? AND activo = 1", (body.producto_id,)).fetchone()
        if not prod:
            raise HTTPException(status_code=404, detail="Producto no encontrado.")

        perm_dec = bool(prod["permite_decimal"])
        qty_in = q3(parse_qty(body.cantidad, field=f"Cantidad contada ({prod['nombre']})", permite_decimal=perm_dec, allow_zero=True))

        usd = D(get_config_val(conn, "cotizacion_usd", "1200.00"))
        costo_ars = calc_costo_ars(prod["costo_neto"], prod["moneda_costo"], usd)

        prev = conn.execute(
            "SELECT * FROM inventario_conteos WHERE sesion_id = ? AND producto_id = ?",
            (sesion_id, body.producto_id),
        ).fetchone()

        if prev:
            teorico = D(prev["stock_teorico_snapshot"])
            nueva_cant = q3(D(prev["cantidad_contada"]) + qty_in) if modo == "sumar" else qty_in
            diff = q3(nueva_cant - teorico)
            imp = q2(diff * D(prev["costo_unitario_snapshot"]))
            conn.execute(
                """
                UPDATE inventario_conteos
                SET cantidad_contada=?, diferencia=?, impacto_valorizado=?, modo_carga=?,
                    contado_por=?, contado_por_nombre=?, actualizado_en=?
                WHERE id=?
                """,
                (str(nueva_cant), str(diff), str(imp), modo, user["id"], user["nombre"], now, prev["id"]),
            )
            cid = prev["id"]
        else:
            teorico = q3(D(prod["stock"]))
            nueva_cant = qty_in
            diff = q3(nueva_cant - teorico)
            imp = q2(diff * costo_ars)
            cur = conn.execute(
                """
                INSERT INTO inventario_conteos (
                    sesion_id, producto_id, stock_teorico_snapshot, cantidad_contada, diferencia,
                    costo_unitario_snapshot, impacto_valorizado, modo_carga, contado_por, contado_por_nombre, actualizado_en
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sesion_id, body.producto_id, str(teorico), str(nueva_cant), str(diff), str(costo_ars), str(imp), modo, user["id"], user["nombre"], now),
            )
            cid = cur.lastrowid

        row = conn.execute("SELECT * FROM inventario_conteos WHERE id = ?", (cid,)).fetchone()
    return {"ok": True, "conteo": dict(row)}


@router.post("/sesiones/{sesion_id}/conciliar")
def conciliar_sesion(
    sesion_id: int,
    body: ConciliarIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    obs = clean_text(body.observaciones, field="Observaciones", max_len=300)
    now = now_iso()

    with atomic_tx() as conn:
        ses = conn.execute("SELECT * FROM inventario_sesiones WHERE id = ?", (sesion_id,)).fetchone()
        if not ses:
            raise HTTPException(status_code=404, detail="Sesión de inventario no encontrada.")
        if ses["estado"] != "abierta":
            raise HTTPException(status_code=400, detail="La sesión ya fue conciliada o cancelada.")

        conteos = conn.execute("SELECT * FROM inventario_conteos WHERE sesion_id = ?", (sesion_id,)).fetchall()
        if not conteos:
            raise HTTPException(status_code=400, detail="No hay artículos contados para conciliar.")

        ajustados = 0
        impacto_total = ZERO
        for c in conteos:
            prod = conn.execute("SELECT id, stock, costo_neto FROM productos WHERE id = ?", (c["producto_id"],)).fetchone()
            if not prod:
                continue
            stock_actual = q3(D(prod["stock"]))
            contado = q3(D(c["cantidad_contada"]))
            delta = q3(contado - stock_actual)
            imp = q2(delta * D(c["costo_unitario_snapshot"]))
            impacto_total = q2(impacto_total + imp)

            # Sync snapshot to exact stock at reconciliation moment
            conn.execute(
                "UPDATE inventario_conteos SET stock_teorico_snapshot=?, diferencia=?, impacto_valorizado=? WHERE id=?",
                (str(stock_actual), str(delta), str(imp), c["id"]),
            )

            if delta != ZERO:
                conn.execute("UPDATE productos SET stock = ?, updated_at = ? WHERE id = ?", (str(contado), now, prod["id"]))
                conn.execute(
                    """
                    INSERT INTO movimientos_stock (
                        producto_id, tipo, cantidad, stock_anterior, stock_nuevo, costo_unitario,
                        referencia_tipo, referencia_id, motivo, usuario_id, created_at
                    ) VALUES (?, 'inventario', ?, ?, ?, ?, 'inventario_sesion', ?, ?, ?, ?)
                    """,
                    (
                        prod["id"], str(delta), str(stock_actual), str(contado),
                        c["costo_unitario_snapshot"], sesion_id,
                        f"Inventario #{sesion_id}: {ses['nombre']}", user["id"], now,
                    ),
                )
                ajustados += 1

        conn.execute(
            """
            UPDATE inventario_sesiones
            SET estado='conciliada', cerrada_por=?, cerrada_por_nombre=?, cerrada_en=?,
                observaciones=COALESCE(NULLIF(?,''), observaciones)
            WHERE id=?
            """,
            (user["id"], user["nombre"], now, obs, sesion_id),
        )
        log_audit(
            conn, user, "inventario", "conciliar_sesion", "inventario_sesiones", sesion_id,
            {"estado": "abierta"},
            {"estado": "conciliada", "contados": len(conteos), "ajustados": ajustados, "impacto_neto": str(impacto_total)},
            get_client_ip(request),
        )
    return {"ok": True, "contados": len(conteos), "ajustados": ajustados, "impacto_neto": str(impacto_total)}


@router.post("/sesiones/{sesion_id}/cancelar")
def cancelar_sesion(
    sesion_id: int,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    now = now_iso()
    with atomic_tx() as conn:
        ses = conn.execute("SELECT * FROM inventario_sesiones WHERE id = ?", (sesion_id,)).fetchone()
        if not ses:
            raise HTTPException(status_code=404, detail="Sesión no encontrada.")
        if ses["estado"] != "abierta":
            raise HTTPException(status_code=400, detail="Solo se pueden cancelar sesiones abiertas.")
        conn.execute(
            "UPDATE inventario_sesiones SET estado='cancelada', cerrada_por=?, cerrada_por_nombre=?, cerrada_en=? WHERE id=?",
            (user["id"], user["nombre"], now, sesion_id),
        )
        log_audit(conn, user, "inventario", "cancelar_sesion", "inventario_sesiones", sesion_id, {"estado": "abierta"}, {"estado": "cancelada"}, get_client_ip(request))
    return {"ok": True}


@router.get("/sesiones/{sesion_id}/export/{formato}")
def export_sesion(sesion_id: int, formato: str, user: Dict = Depends(require_user)):
    with get_db() as conn:
        ses = conn.execute("SELECT * FROM inventario_sesiones WHERE id = ?", (sesion_id,)).fetchone()
        if not ses:
            raise HTTPException(status_code=404, detail="Sesión no encontrada.")
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT ic.*, p.codigo, p.nombre, p.unidad, u.codigo AS ubicacion_codigo
                FROM inventario_conteos ic
                JOIN productos p ON p.id = ic.producto_id
                LEFT JOIN ubicaciones u ON u.id = p.ubicacion_id
                WHERE ic.sesion_id = ?
                ORDER BY COALESCE(u.codigo, 'ZZZ'), p.nombre
                """,
                (sesion_id,),
            ).fetchall()
        ]
        cfg = get_config_map(conn)

    sobr = sum(1 for r in rows if D(r["diferencia"]) > ZERO)
    falt = sum(1 for r in rows if D(r["diferencia"]) < ZERO)
    imp_neto = q2(sum((D(r["impacto_valorizado"]) for r in rows), ZERO))
    resumen = {"contados": len(rows), "sobrantes": sobr, "faltantes": falt, "impacto_neto": str(imp_neto)}

    if formato == "pdf":
        pdf_bytes = generate_inventario_pdf(dict(ses), rows, resumen, cfg)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="inventario_{sesion_id}.pdf"'},
        )
    if formato == "csv":
        out = io.StringIO()
        w = csv.writer(out, delimiter=";")
        w.writerow(["Codigo", "Producto", "Ubicacion", "Unidad", "Teorico", "Contado", "Diferencia", "Costo Unit", "Impacto $", "Contado Por"])
        for r in rows:
            w.writerow([
                sanitize_csv_cell(r["codigo"]),
                sanitize_csv_cell(r["nombre"]),
                sanitize_csv_cell(r["ubicacion_codigo"] or ""),
                sanitize_csv_cell(r["unidad"]),
                r["stock_teorico_snapshot"],
                r["cantidad_contada"],
                r["diferencia"],
                r["costo_unitario_snapshot"],
                r["impacto_valorizado"],
                sanitize_csv_cell(r["contado_por_nombre"] or ""),
            ])
        return Response(
            content=out.getvalue().encode("utf-8-sig"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="inventario_{sesion_id}.csv"'},
        )
    if formato == "xlsx":
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = f"Inventario #{sesion_id}"
        ws.append(["Codigo", "Producto", "Ubicacion", "Unidad", "Teorico", "Contado", "Diferencia", "Costo Unit", "Impacto $", "Contado Por"])
        for r in rows:
            ws.append([
                sanitize_csv_cell(r["codigo"]), sanitize_csv_cell(r["nombre"]),
                sanitize_csv_cell(r["ubicacion_codigo"] or ""), sanitize_csv_cell(r["unidad"]),
                float(r["stock_teorico_snapshot"]), float(r["cantidad_contada"]),
                float(r["diferencia"]), float(r["costo_unitario_snapshot"]),
                float(r["impacto_valorizado"]), sanitize_csv_cell(r["contado_por_nombre"] or ""),
            ])
        buf = io.BytesIO()
        wb.save(buf)
        return Response(
            content=buf.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="inventario_{sesion_id}.xlsx"'},
        )
    raise HTTPException(status_code=400, detail="Formato inválido (pdf, csv o xlsx)")
