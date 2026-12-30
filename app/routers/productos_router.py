import csv
import io
import json
import secrets
import unicodedata
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

import openpyxl
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel

from app.auth import get_client_ip, log_audit, require_csrf, require_roles, require_user
from app.config import ALLOWED_IMAGE_EXTS, ALLOWED_IMAGE_MIMES, MAX_UPLOAD_BYTES, UPLOADS_DIR
from app.db import atomic_tx, get_config_val, get_db, now_iso
from app.labels_service import generate_labels_pdf
from app.money import D, ZERO, calc_costo_ars, calc_precio_desde_costo, q2, q3, q4
from app.validators import (
    VALID_MONEDAS,
    VALID_TIPO_ITEM,
    VALID_UNIDADES,
    clean_text,
    is_csv_formula,
    parse_cost,
    parse_iva_alicuota,
    parse_money,
    parse_percent,
    parse_qty,
    parse_strict_decimal,
    validate_code,
)

router = APIRouter(prefix="/api/productos", tags=["productos"])


class PresentacionIn(BaseModel):
    nombre: str
    unidad: str = "CJA"
    factor_conversion: str = "1"
    codigo_barras: str = ""
    precio_override: str = ""


class ProductoIn(BaseModel):
    codigo: str
    codigo_barras: str = ""
    codigo_proveedor: str = ""
    tipo_item: str = "producto"  # producto | servicio
    nombre: str
    descripcion: str = ""
    categoria_id: Optional[int] = None
    marca_id: Optional[int] = None
    ubicacion_id: Optional[int] = None
    proveedor_id: Optional[int] = None
    unidad: str = "U"
    permite_decimal: int = 0
    stock: str = "0"
    stock_minimo: str = "0"
    punto_pedido: str = "0"
    moneda_costo: str = "ARS"
    costo_neto: str = "0"
    margen_l1: str = "45"
    margen_l2: str = "35"
    margen_l3: str = "25"
    precio_l1: Optional[str] = None
    precio_l2: Optional[str] = None
    precio_l3: Optional[str] = None
    iva_alicuota: str = "21"
    activo: int = 1
    presentaciones: Optional[List[PresentacionIn]] = None


class AjusteStockIn(BaseModel):
    tipo: str  # ingreso | egreso | ajuste
    cantidad: str
    motivo: str = ""


class BulkPriceIn(BaseModel):
    descripcion: str = "Actualización masiva"
    tipo_cambio: str = "porcentaje"  # porcentaje | usd
    valor: str
    categoria_id: Optional[int] = None
    marca_id: Optional[int] = None
    proveedor_id: Optional[int] = None
    solo_moneda_usd: bool = False


class LabelsRequestIn(BaseModel):
    items: List[Dict[str, Any]]
    formato: str = "a4"
    lista: int = 1


class SimpleCatalogIn(BaseModel):
    nombre: str
    descripcion: str = ""


def _validate_and_compute_producto(conn, body: ProductoIn, is_create: bool = True) -> Dict[str, Any]:
    cod = validate_code(body.codigo, field="Código interno", required=True).upper()
    bar = validate_code(body.codigo_barras, field="Código de barras", required=False)
    cprov = validate_code(body.codigo_proveedor, field="Código de proveedor", required=False)
    nombre = clean_text(body.nombre, field="Nombre del producto", max_len=160, required=True)
    desc = clean_text(body.descripcion, field="Descripción", max_len=500, required=False)

    tipo_item = clean_text(body.tipo_item or "producto", field="Tipo de ítem", max_len=15, required=True).lower()
    if tipo_item not in VALID_TIPO_ITEM:
        raise HTTPException(status_code=400, detail="Tipo de ítem inválido (solo 'producto' o 'servicio').")
    is_serv = tipo_item == "servicio"

    unidad = clean_text(body.unidad or "U", field="Unidad", max_len=10, required=True).upper()
    if unidad not in VALID_UNIDADES:
        if is_serv and unidad in ("HS", "SERV"):
            unidad = "U"
        else:
            raise HTTPException(status_code=400, detail=f"Unidad inválida: {unidad}. Permitidas: {', '.join(sorted(VALID_UNIDADES))}")

    perm_dec = True if is_serv else bool(int(body.permite_decimal or 0))
    mon = clean_text(body.moneda_costo or "ARS", field="Moneda de costo", max_len=5, required=True).upper()
    if mon not in VALID_MONEDAS:
        raise HTTPException(status_code=400, detail="Moneda de costo inválida (solo ARS o USD)")

    iva = parse_iva_alicuota(body.iva_alicuota, field="Alícuota IVA")
    c_neto = q4(parse_cost(body.costo_neto, field="Costo neto", allow_zero=True))
    m1 = q2(parse_percent(body.margen_l1, field="Margen Lista 1", min_val=ZERO, max_val=Decimal("1000"), default=Decimal("45")))
    m2 = q2(parse_percent(body.margen_l2, field="Margen Lista 2", min_val=ZERO, max_val=Decimal("1000"), default=Decimal("35")))
    m3 = q2(parse_percent(body.margen_l3, field="Margen Lista 3", min_val=ZERO, max_val=Decimal("1000"), default=Decimal("25")))

    stk = ZERO if is_serv else (q3(parse_qty(body.stock, field="Stock inicial", permite_decimal=perm_dec, allow_zero=True, default=ZERO)) if is_create else ZERO)
    smin = ZERO if is_serv else q3(parse_qty(body.stock_minimo, field="Stock mínimo", permite_decimal=True, allow_zero=True, default=ZERO))
    pped = ZERO if is_serv else q3(parse_qty(body.punto_pedido, field="Punto de pedido", permite_decimal=True, allow_zero=True, default=ZERO))

    usd = D(get_config_val(conn, "cotizacion_usd", "1200.00"))
    p1 = q2(parse_money(body.precio_l1, field="Precio Lista 1", allow_zero=True)) if body.precio_l1 not in (None, "") else calc_precio_desde_costo(c_neto, mon, usd, m1, iva, True)
    p2 = q2(parse_money(body.precio_l2, field="Precio Lista 2", allow_zero=True)) if body.precio_l2 not in (None, "") else calc_precio_desde_costo(c_neto, mon, usd, m2, iva, True)
    p3 = q2(parse_money(body.precio_l3, field="Precio Lista 3", allow_zero=True)) if body.precio_l3 not in (None, "") else calc_precio_desde_costo(c_neto, mon, usd, m3, iva, True)

    pres_clean = None
    if body.presentaciones is not None:
        pres_clean = []
        for idx, pr in enumerate(body.presentaciones, start=1):
            pnom = clean_text(pr.nombre, field=f"Presentación #{idx} nombre", max_len=80, required=False)
            if not pnom:
                continue
            puni = clean_text(pr.unidad or "CJA", field=f"Presentación #{idx} unidad", max_len=10, required=True).upper()
            if puni not in VALID_UNIDADES:
                raise HTTPException(status_code=400, detail=f"Presentación #{idx}: unidad '{puni}' inválida")
            pfac = q3(parse_qty(pr.factor_conversion, field=f"Presentación #{idx} factor", permite_decimal=True, allow_zero=False))
            pbar = validate_code(pr.codigo_barras, field=f"Presentación #{idx} código de barras", required=False)
            povr = ""
            if pr.precio_override not in (None, ""):
                povr = str(q2(parse_money(pr.precio_override, field=f"Presentación #{idx} precio", allow_zero=False)))
            pres_clean.append({
                "nombre": pnom,
                "unidad": puni,
                "factor_conversion": str(pfac),
                "codigo_barras": pbar,
                "precio_override": povr,
            })

    return {
        "codigo": cod,
        "codigo_barras": bar,
        "codigo_proveedor": cprov,
        "tipo_item": tipo_item,
        "nombre": nombre,
        "descripcion": desc,
        "ubicacion_id": None if is_serv else body.ubicacion_id,
        "unidad": unidad,
        "permite_decimal": 1 if perm_dec else 0,
        "stock": str(stk),
        "stock_minimo": str(smin),
        "punto_pedido": str(pped),
        "moneda_costo": mon,
        "costo_neto": str(c_neto),
        "margen_l1": str(m1),
        "margen_l2": str(m2),
        "margen_l3": str(m3),
        "precio_l1": str(p1),
        "precio_l2": str(p2),
        "precio_l3": str(p3),
        "iva_alicuota": str(q2(iva)),
        "presentaciones": pres_clean,
    }


@router.get("/catalogos")
def get_catalogos(user: Dict = Depends(require_user)):
    with get_db() as conn:
        cats = [dict(r) for r in conn.execute("SELECT * FROM categorias WHERE activo = 1 ORDER BY nombre").fetchall()]
        marcas = [dict(r) for r in conn.execute("SELECT * FROM marcas WHERE activo = 1 ORDER BY nombre").fetchall()]
        ubics = [dict(r) for r in conn.execute("SELECT * FROM ubicaciones WHERE activo = 1 ORDER BY codigo").fetchall()]
        provs = [dict(r) for r in conn.execute("SELECT id, razon_social, cuit FROM proveedores WHERE activo = 1 ORDER BY razon_social").fetchall()]
        usd = get_config_val(conn, "cotizacion_usd", "1200.00")
    return {"categorias": cats, "marcas": marcas, "ubicaciones": ubics, "proveedores": provs, "cotizacion_usd": usd}


@router.post("/catalogos/{kind}")
def create_catalogo(
    kind: str,
    body: SimpleCatalogIn,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    val = clean_text(body.nombre, field="Nombre", max_len=80, required=True)
    desc = clean_text(body.descripcion, field="Descripción", max_len=200, required=False)
    with atomic_tx() as conn:
        if kind == "categorias":
            conn.execute("INSERT OR IGNORE INTO categorias (nombre, descripcion, activo) VALUES (?, ?, 1)", (val, desc))
            row = conn.execute("SELECT * FROM categorias WHERE nombre = ?", (val,)).fetchone()
        elif kind == "marcas":
            conn.execute("INSERT OR IGNORE INTO marcas (nombre, activo) VALUES (?, 1)", (val,))
            row = conn.execute("SELECT * FROM marcas WHERE nombre = ?", (val,)).fetchone()
        elif kind == "ubicaciones":
            cod = validate_code(val, field="Código ubicación", required=True).upper()
            conn.execute("INSERT OR IGNORE INTO ubicaciones (codigo, descripcion, activo) VALUES (?, ?, 1)", (cod, desc))
            row = conn.execute("SELECT * FROM ubicaciones WHERE codigo = ?", (cod,)).fetchone()
        else:
            raise HTTPException(status_code=400, detail="Tipo de catálogo inválido")
    return dict(row)


@router.get("")
def list_productos(
    q: str = "",
    tipo_item: str = "",
    categoria_id: Optional[int] = None,
    marca_id: Optional[int] = None,
    proveedor_id: Optional[int] = None,
    stock_bajo: bool = False,
    solo_reposicion: bool = False,
    incluir_inactivos: bool = False,
    sort_by: str = "nombre",
    sort_dir: str = "asc",
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    user: Dict = Depends(require_user),
):
    allowed_sort = {
        "codigo": "p.codigo",
        "nombre": "p.nombre",
        "stock": "CAST(p.stock AS REAL)",
        "precio_l1": "CAST(p.precio_l1 AS REAL)",
        "costo_neto": "CAST(p.costo_neto AS REAL)",
        "categoria": "c.nombre",
    }
    order_col = allowed_sort.get(sort_by, "p.nombre")
    order_dir = "DESC" if sort_dir.lower() == "desc" else "ASC"

    where = ["1=1"]
    params: List[Any] = []
    if not incluir_inactivos:
        where.append("p.activo = 1")
    q_clean = clean_text(q, max_len=100)
    if q_clean:
        like = f"%{q_clean}%"
        where.append("(p.codigo LIKE ? OR p.codigo_barras LIKE ? OR p.codigo_proveedor LIKE ? OR p.nombre LIKE ? OR EXISTS (SELECT 1 FROM producto_presentaciones pp WHERE pp.producto_id=p.id AND pp.codigo_barras LIKE ?))")
        params.extend([like, like, like, like, like])
    if tipo_item in ("producto", "servicio"):
        where.append("COALESCE(p.tipo_item, 'producto') = ?")
        params.append(tipo_item)
    if categoria_id:
        where.append("p.categoria_id = ?")
        params.append(categoria_id)
    if marca_id:
        where.append("p.marca_id = ?")
        params.append(marca_id)
    if proveedor_id:
        where.append("p.proveedor_id = ?")
        params.append(proveedor_id)
    if stock_bajo:
        where.append("COALESCE(p.tipo_item, 'producto') != 'servicio' AND CAST(p.stock AS REAL) <= CAST(p.stock_minimo AS REAL)")
    if solo_reposicion:
        where.append("COALESCE(p.tipo_item, 'producto') != 'servicio' AND CAST(p.stock AS REAL) <= CAST(p.punto_pedido AS REAL)")

    where_sql = " AND ".join(where)
    offset = (page - 1) * page_size

    with get_db() as conn:
        usd = D(get_config_val(conn, "cotizacion_usd", "1200.00"))
        total_cnt = conn.execute(f"SELECT COUNT(*) AS c FROM productos p WHERE {where_sql}", params).fetchone()["c"]
        rows = conn.execute(
            f"""
            SELECT p.*, c.nombre AS categoria_nombre, m.nombre AS marca_nombre,
                   u.codigo AS ubicacion_codigo, pr.razon_social AS proveedor_nombre
            FROM productos p
            LEFT JOIN categorias c ON c.id = p.categoria_id
            LEFT JOIN marcas m ON m.id = p.marca_id
            LEFT JOIN ubicaciones u ON u.id = p.ubicacion_id
            LEFT JOIN proveedores pr ON pr.id = p.proveedor_id
            WHERE {where_sql}
            ORDER BY {order_col} {order_dir}
            LIMIT ? OFFSET ?
            """,
            params + [page_size, offset],
        ).fetchall()

        prod_ids = [r["id"] for r in rows]
        pres_map: Dict[int, List[Dict]] = {pid: [] for pid in prod_ids}
        if prod_ids:
            placeholders = ",".join("?" for _ in prod_ids)
            pres_rows = conn.execute(
                f"SELECT * FROM producto_presentaciones WHERE producto_id IN ({placeholders}) AND activo = 1",
                prod_ids,
            ).fetchall()
            for pr in pres_rows:
                pres_map[pr["producto_id"]].append(dict(pr))

        val_rows = conn.execute(
            "SELECT stock, moneda_costo, costo_neto, precio_l1, stock_minimo, punto_pedido, es_ejemplo, COALESCE(tipo_item, 'producto') AS tipo_item FROM productos WHERE activo = 1"
        ).fetchall()
        val_costo = ZERO
        val_venta = ZERO
        bajo_cnt = 0
        ejemplos_cnt = 0
        for vr in val_rows:
            if vr["es_ejemplo"]:
                ejemplos_cnt += 1
            if vr["tipo_item"] == "servicio":
                continue
            st = D(vr["stock"])
            if st > ZERO:
                c_ars = calc_costo_ars(vr["costo_neto"], vr["moneda_costo"], usd)
                val_costo += st * c_ars
                val_venta += st * D(vr["precio_l1"])
            if st <= D(vr["stock_minimo"]):
                bajo_cnt += 1

        items = []
        for r in rows:
            d = dict(r)
            is_s = (d.get("tipo_item") or "producto") == "servicio"
            d["tipo_item"] = "servicio" if is_s else "producto"
            st = D(d["stock"])
            pp = D(d["punto_pedido"])
            smin = D(d["stock_minimo"])
            d["presentaciones"] = pres_map.get(d["id"], [])
            d["costo_ars"] = str(q2(calc_costo_ars(d["costo_neto"], d["moneda_costo"], usd)))
            d["stock_bajo"] = False if is_s else (st <= smin)
            d["sugerencia_reposicion"] = "0" if is_s else (str(q3(max(ZERO, pp - st))) if st <= pp and pp > ZERO else "0")
            items.append(d)

    return {
        "items": items,
        "total": total_cnt,
        "page": page,
        "page_size": page_size,
        "resumen": {
            "stock_valorizado_costo": str(q2(val_costo)),
            "stock_valorizado_venta": str(q2(val_venta)),
            "stock_bajo_count": bajo_cnt,
            "ejemplos_count": ejemplos_cnt,
            "cotizacion_usd": str(q2(usd)),
        },
    }


def _norm_search(text: Any) -> str:
    """Lowercase and strip accents/diacritics for accent-insensitive search."""
    if not text:
        return ""
    s = unicodedata.normalize("NFKD", str(text))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return " ".join(s.lower().split())


@router.get("/buscar-pos")
def buscar_pos(q: str = Query("", min_length=1), user: Dict = Depends(require_user)):
    raw = clean_text(q, max_len=100)
    norm_q = _norm_search(raw)
    if not norm_q:
        return {"exact_match": False, "items": []}
    tokens = [t for t in norm_q.split(" ") if t]

    with get_db() as conn:
        # 1. Exact barcode match on producto_presentaciones
        pres_exact = conn.execute(
            """
            SELECT pp.*, p.codigo, p.nombre AS prod_nombre, p.stock, p.stock_minimo,
                   p.precio_l1, p.precio_l2, p.precio_l3, p.iva_alicuota, p.permite_decimal,
                   p.tipo_item, u.codigo AS ubicacion_codigo,
                   m.nombre AS marca_nombre, c.nombre AS categoria_nombre
            FROM producto_presentaciones pp
            JOIN productos p ON p.id = pp.producto_id
            LEFT JOIN ubicaciones u ON u.id = p.ubicacion_id
            LEFT JOIN marcas m ON m.id = p.marca_id
            LEFT JOIN categorias c ON c.id = p.categoria_id
            WHERE pp.activo = 1 AND p.activo = 1 AND UPPER(pp.codigo_barras) = UPPER(?)
            LIMIT 1
            """,
            (raw,),
        ).fetchone()
        if pres_exact:
            d = dict(pres_exact)
            fac = D(d["factor_conversion"])
            p_ovr = D(d["precio_override"]) if d["precio_override"] else ZERO
            return {
                "exact_match": True,
                "items": [{
                    "producto_id": d["producto_id"],
                    "presentacion_id": d["id"],
                    "codigo": d["codigo"],
                    "nombre": f"{d['prod_nombre']} [{d['nombre']}]",
                    "tipo_item": d.get("tipo_item") or "producto",
                    "unidad": d["unidad"],
                    "factor_conversion": str(fac),
                    "permite_decimal": 0,
                    "stock": d["stock"],
                    "stock_minimo": d["stock_minimo"],
                    "ubicacion_codigo": d["ubicacion_codigo"] or "",
                    "marca_nombre": d["marca_nombre"] or "",
                    "categoria_nombre": d["categoria_nombre"] or "",
                    "precio_l1": str(q2(p_ovr if p_ovr > ZERO else D(d["precio_l1"]) * fac)),
                    "precio_l2": str(q2(p_ovr if p_ovr > ZERO else D(d["precio_l2"]) * fac)),
                    "precio_l3": str(q2(p_ovr if p_ovr > ZERO else D(d["precio_l3"]) * fac)),
                    "iva_alicuota": d["iva_alicuota"],
                    "presentaciones": [],
                }],
            }

        # 2. Exact match on productos.codigo_barras or productos.codigo
        exact = conn.execute(
            """
            SELECT p.*, u.codigo AS ubicacion_codigo,
                   m.nombre AS marca_nombre, c.nombre AS categoria_nombre
            FROM productos p
            LEFT JOIN ubicaciones u ON u.id = p.ubicacion_id
            LEFT JOIN marcas m ON m.id = p.marca_id
            LEFT JOIN categorias c ON c.id = p.categoria_id
            WHERE p.activo = 1 AND (
                (p.codigo_barras != '' AND UPPER(p.codigo_barras) = UPPER(?))
                OR UPPER(p.codigo) = UPPER(?)
            )
            LIMIT 1
            """,
            (raw, raw),
        ).fetchone()
        if exact:
            pres = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM producto_presentaciones WHERE producto_id = ? AND activo = 1",
                    (exact["id"],),
                ).fetchall()
            ]
            item = dict(exact)
            item["producto_id"] = exact["id"]
            item["presentacion_id"] = None
            item["factor_conversion"] = "1.000"
            item["presentaciones"] = pres
            item["ubicacion_codigo"] = item.get("ubicacion_codigo") or ""
            item["marca_nombre"] = item.get("marca_nombre") or ""
            item["categoria_nombre"] = item.get("categoria_nombre") or ""
            return {"exact_match": True, "items": [item]}

        # 3. Accent-free multi-word AND search across all fields + priority ranking
        all_pres: Dict[int, List[Dict[str, Any]]] = {}
        for pr in conn.execute("SELECT * FROM producto_presentaciones WHERE activo = 1").fetchall():
            pd = dict(pr)
            all_pres.setdefault(pd["producto_id"], []).append(pd)

        rows = conn.execute(
            """
            SELECT p.*, u.codigo AS ubicacion_codigo,
                   m.nombre AS marca_nombre, c.nombre AS categoria_nombre
            FROM productos p
            LEFT JOIN ubicaciones u ON u.id = p.ubicacion_id
            LEFT JOIN marcas m ON m.id = p.marca_id
            LEFT JOIN categorias c ON c.id = p.categoria_id
            WHERE p.activo = 1
            """
        ).fetchall()

        scored = []
        for r in rows:
            d = dict(r)
            pres_list = all_pres.get(d["id"], [])
            n_cod = _norm_search(d.get("codigo"))
            n_bar = _norm_search(d.get("codigo_barras"))
            n_cprov = _norm_search(d.get("codigo_proveedor"))
            n_nom = _norm_search(d.get("nombre"))
            n_desc = _norm_search(d.get("descripcion"))
            n_marca = _norm_search(d.get("marca_nombre"))
            n_cat = _norm_search(d.get("categoria_nombre"))
            n_pres = " ".join(
                f"{_norm_search(pr.get('nombre'))} {_norm_search(pr.get('codigo_barras'))}"
                for pr in pres_list
            )
            primary_hay = f"{n_cod} {n_bar} {n_cprov} {n_nom}"
            full_hay = f"{primary_hay} {n_desc} {n_marca} {n_cat} {n_pres}"

            if not all(tok in full_hay for tok in tokens):
                continue

            # Priority: 0=exact code/barcode/cprov, 1=code prefix, 2=name prefix, 3=all tokens in primary, 4=multi-field match
            if n_cod == norm_q or (n_bar and n_bar == norm_q) or (n_cprov and n_cprov == norm_q):
                rank = 0
            elif n_cod.startswith(norm_q) or (n_bar and n_bar.startswith(norm_q)):
                rank = 1
            elif n_nom.startswith(norm_q):
                rank = 2
            elif all(tok in primary_hay for tok in tokens):
                rank = 3
            else:
                rank = 4

            d["producto_id"] = d["id"]
            d["presentacion_id"] = None
            d["factor_conversion"] = "1.000"
            d["presentaciones"] = pres_list
            d["ubicacion_codigo"] = d.get("ubicacion_codigo") or ""
            d["marca_nombre"] = d.get("marca_nombre") or ""
            d["categoria_nombre"] = d.get("categoria_nombre") or ""
            scored.append((rank, n_nom, d))

        scored.sort(key=lambda x: (x[0], x[1]))
        top_items = [x[2] for x in scored[:15]]
        exact_hit = bool(scored and scored[0][0] == 0 and len(top_items) == 1)
    return {"exact_match": exact_hit, "items": top_items}


@router.get("/historial-precios")
def historial_precios(user: Dict = Depends(require_user)):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT h.id, h.descripcion, h.tipo_cambio, h.valor_aplicado, h.cantidad_productos,
                   h.revertido, h.created_at, u.username
            FROM listas_precio_historial h
            LEFT JOIN usuarios u ON u.id = h.usuario_id
            ORDER BY h.id DESC LIMIT 30
            """
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/{prod_id}")
def get_producto(prod_id: int, user: Dict = Depends(require_user)):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM productos WHERE id = ?", (prod_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Producto no encontrado")
        pres = [dict(r) for r in conn.execute("SELECT * FROM producto_presentaciones WHERE producto_id = ? AND activo = 1", (prod_id,)).fetchall()]
        movs = [
            dict(r)
            for r in conn.execute(
                """
                SELECT m.*, u.username
                FROM movimientos_stock m
                LEFT JOIN usuarios u ON u.id = m.usuario_id
                WHERE m.producto_id = ?
                ORDER BY m.id DESC LIMIT 40
                """,
                (prod_id,),
            ).fetchall()
        ]
    d = dict(row)
    d["presentaciones"] = pres
    d["movimientos"] = movs
    return d


@router.post("")
def create_producto(
    body: ProductoIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    now = now_iso()
    with atomic_tx() as conn:
        v = _validate_and_compute_producto(conn, body, is_create=True)
        exists = conn.execute("SELECT id FROM productos WHERE UPPER(codigo) = UPPER(?)", (v["codigo"],)).fetchone()
        if exists:
            raise HTTPException(status_code=409, detail=f"Ya existe un producto con código '{v['codigo']}'.")
        if v["codigo_barras"]:
            dup_bar = conn.execute("SELECT id, codigo FROM productos WHERE UPPER(codigo_barras) = UPPER(?) AND codigo_barras != ''", (v["codigo_barras"],)).fetchone()
            if dup_bar:
                raise HTTPException(status_code=409, detail=f"El código de barras '{v['codigo_barras']}' ya pertenece al producto {dup_bar['codigo']}.")

        cur = conn.execute(
            """
            INSERT INTO productos (
                codigo, codigo_barras, codigo_proveedor, tipo_item, nombre, descripcion,
                categoria_id, marca_id, ubicacion_id, proveedor_id,
                unidad, permite_decimal, stock, stock_minimo, punto_pedido,
                moneda_costo, costo_neto, margen_l1, margen_l2, margen_l3,
                precio_l1, precio_l2, precio_l3, iva_alicuota, es_ejemplo, activo, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                v["codigo"], v["codigo_barras"], v["codigo_proveedor"], v["tipo_item"],
                v["nombre"], v["descripcion"],
                body.categoria_id, body.marca_id, v["ubicacion_id"], body.proveedor_id,
                v["unidad"], v["permite_decimal"],
                v["stock"], v["stock_minimo"], v["punto_pedido"],
                v["moneda_costo"], v["costo_neto"],
                v["margen_l1"], v["margen_l2"], v["margen_l3"],
                v["precio_l1"], v["precio_l2"], v["precio_l3"],
                v["iva_alicuota"], 1 if body.activo else 0, now, now,
            ),
        )
        pid = cur.lastrowid
        if v["tipo_item"] != "servicio" and D(v["stock"]) != ZERO:
            conn.execute(
                """
                INSERT INTO movimientos_stock (producto_id, tipo, cantidad, stock_anterior, stock_nuevo, costo_unitario, motivo, usuario_id, created_at)
                VALUES (?, 'ingreso', ?, '0.000', ?, ?, 'Stock inicial', ?, ?)
                """,
                (pid, v["stock"], v["stock"], v["costo_neto"], user["id"], now),
            )
        if v["presentaciones"]:
            for pr in v["presentaciones"]:
                if pr["codigo_barras"]:
                    dup_pb = conn.execute("SELECT id FROM producto_presentaciones WHERE UPPER(codigo_barras) = UPPER(?) AND activo = 1", (pr["codigo_barras"],)).fetchone()
                    if dup_pb:
                        raise HTTPException(status_code=409, detail=f"Código de barras de presentación duplicado: {pr['codigo_barras']}")
                conn.execute(
                    """
                    INSERT INTO producto_presentaciones (producto_id, nombre, unidad, factor_conversion, codigo_barras, precio_override, activo)
                    VALUES (?, ?, ?, ?, ?, ?, 1)
                    """,
                    (pid, pr["nombre"], pr["unidad"], pr["factor_conversion"], pr["codigo_barras"], pr["precio_override"]),
                )
        log_audit(conn, user, "productos", "create", "productos", pid, None, {"codigo": v["codigo"], "nombre": v["nombre"]}, get_client_ip(request))
        row = conn.execute("SELECT * FROM productos WHERE id = ?", (pid,)).fetchone()
    return dict(row)


@router.put("/{prod_id}")
def update_producto(
    prod_id: int,
    body: ProductoIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    now = now_iso()
    with atomic_tx() as conn:
        old = conn.execute("SELECT * FROM productos WHERE id = ?", (prod_id,)).fetchone()
        if not old:
            raise HTTPException(status_code=404, detail="Producto no encontrado")
        v = _validate_and_compute_producto(conn, body, is_create=False)
        dup = conn.execute("SELECT id FROM productos WHERE UPPER(codigo) = UPPER(?) AND id != ?", (v["codigo"], prod_id)).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail=f"El código '{v['codigo']}' ya está utilizado por otro producto.")
        if v["codigo_barras"]:
            dup_bar = conn.execute("SELECT id, codigo FROM productos WHERE UPPER(codigo_barras) = UPPER(?) AND codigo_barras != '' AND id != ?", (v["codigo_barras"], prod_id)).fetchone()
            if dup_bar:
                raise HTTPException(status_code=409, detail=f"El código de barras '{v['codigo_barras']}' ya pertenece a {dup_bar['codigo']}.")

        conn.execute(
            """
            UPDATE productos SET
                codigo=?, codigo_barras=?, codigo_proveedor=?, tipo_item=?, nombre=?, descripcion=?,
                categoria_id=?, marca_id=?, ubicacion_id=?, proveedor_id=?,
                unidad=?, permite_decimal=?, stock_minimo=?, punto_pedido=?,
                moneda_costo=?, costo_neto=?, margen_l1=?, margen_l2=?, margen_l3=?,
                precio_l1=?, precio_l2=?, precio_l3=?, iva_alicuota=?, activo=?, updated_at=?
            WHERE id=?
            """,
            (
                v["codigo"], v["codigo_barras"], v["codigo_proveedor"], v["tipo_item"],
                v["nombre"], v["descripcion"],
                body.categoria_id, body.marca_id, v["ubicacion_id"], body.proveedor_id,
                v["unidad"], v["permite_decimal"],
                v["stock_minimo"], v["punto_pedido"],
                v["moneda_costo"], v["costo_neto"],
                v["margen_l1"], v["margen_l2"], v["margen_l3"],
                v["precio_l1"], v["precio_l2"], v["precio_l3"],
                v["iva_alicuota"], 1 if body.activo else 0, now, prod_id,
            ),
        )
        if v["presentaciones"] is not None:
            conn.execute("UPDATE producto_presentaciones SET activo = 0 WHERE producto_id = ?", (prod_id,))
            for pr in v["presentaciones"]:
                if pr["codigo_barras"]:
                    dup_pb = conn.execute("SELECT id FROM producto_presentaciones WHERE UPPER(codigo_barras) = UPPER(?) AND activo = 1", (pr["codigo_barras"],)).fetchone()
                    if dup_pb:
                        raise HTTPException(status_code=409, detail=f"Código de barras de presentación duplicado: {pr['codigo_barras']}")
                conn.execute(
                    """
                    INSERT INTO producto_presentaciones (producto_id, nombre, unidad, factor_conversion, codigo_barras, precio_override, activo)
                    VALUES (?, ?, ?, ?, ?, ?, 1)
                    """,
                    (prod_id, pr["nombre"], pr["unidad"], pr["factor_conversion"], pr["codigo_barras"], pr["precio_override"]),
                )
        log_audit(conn, user, "productos", "update", "productos", prod_id, dict(old), {"codigo": v["codigo"], "precio_l1": v["precio_l1"]}, get_client_ip(request))
        row = conn.execute("SELECT * FROM productos WHERE id = ?", (prod_id,)).fetchone()
    return dict(row)


@router.post("/{prod_id}/ajuste-stock")
def ajuste_stock(
    prod_id: int,
    body: AjusteStockIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    if body.tipo not in ("ingreso", "egreso", "ajuste"):
        raise HTTPException(status_code=400, detail="Tipo de ajuste inválido (use ingreso, egreso o ajuste)")
    motivo = clean_text(body.motivo, field="Motivo", max_len=200) or "Ajuste manual"
    now = now_iso()
    with atomic_tx() as conn:
        prod = conn.execute("SELECT * FROM productos WHERE id = ?", (prod_id,)).fetchone()
        if not prod:
            raise HTTPException(status_code=404, detail="Producto no encontrado")
        if (prod["tipo_item"] or "producto") == "servicio":
            raise HTTPException(status_code=400, detail="Los servicios no manejan stock físico.")
        perm_dec = bool(prod["permite_decimal"])
        qty = q3(
            parse_qty(
                body.cantidad,
                field="Cantidad",
                permite_decimal=perm_dec,
                allow_zero=(body.tipo == "ajuste"),
            )
        )
        prev = D(prod["stock"])
        if body.tipo == "ingreso":
            nuevo = q3(prev + qty)
            delta = qty
        elif body.tipo == "egreso":
            nuevo = q3(prev - qty)
            if nuevo < ZERO:
                raise HTTPException(status_code=400, detail=f"El egreso supera el stock actual ({prev}).")
            delta = -qty
        else:
            nuevo = qty
            delta = q3(nuevo - prev)
        conn.execute("UPDATE productos SET stock = ?, updated_at = ? WHERE id = ?", (str(nuevo), now, prod_id))
        conn.execute(
            """
            INSERT INTO movimientos_stock (producto_id, tipo, cantidad, stock_anterior, stock_nuevo, costo_unitario, motivo, usuario_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (prod_id, body.tipo, str(delta), str(prev), str(nuevo), prod["costo_neto"], motivo, user["id"], now),
        )
        log_audit(conn, user, "productos", "ajuste_stock", "productos", prod_id, {"stock": str(prev)}, {"stock": str(nuevo), "motivo": motivo}, get_client_ip(request))
    return {"ok": True, "stock_anterior": str(prev), "stock_nuevo": str(nuevo)}


@router.post("/{prod_id}/imagen")
async def upload_imagen_producto(
    prod_id: int,
    request: Request,
    file: UploadFile = File(...),
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS or (file.content_type or "") not in ALLOWED_IMAGE_MIMES:
        raise HTTPException(status_code=400, detail="Formato no permitido (solo PNG/JPG/WEBP)")
    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Archivo demasiado grande (máximo 5 MB)")
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    fname = f"prod_{prod_id}_{secrets.token_hex(6)}{ext}"
    dest = UPLOADS_DIR / fname
    dest.write_bytes(content)
    url = f"/uploads/{fname}"
    with atomic_tx() as conn:
        conn.execute("UPDATE productos SET imagen_url = ?, updated_at = ? WHERE id = ?", (url, now_iso(), prod_id))
    return {"ok": True, "imagen_url": url}


@router.post("/actualizacion-masiva")
def actualizacion_masiva_precios(
    body: BulkPriceIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    if body.tipo_cambio not in ("porcentaje", "usd"):
        raise HTTPException(status_code=400, detail="Tipo de cambio inválido (porcentaje o usd)")
    desc = clean_text(body.descripcion, field="Descripción", max_len=160) or f"Cambio {body.tipo_cambio}"
    if body.tipo_cambio == "usd":
        val = parse_money(body.valor, field="Cotización USD", allow_zero=False)
    else:
        val = parse_strict_decimal(body.valor, field="Porcentaje de ajuste", min_val=Decimal("-90"), max_val=Decimal("1000"), max_decimals=2)

    now = now_iso()
    with atomic_tx() as conn:
        where = ["activo = 1"]
        params: List[Any] = []
        if body.categoria_id:
            where.append("categoria_id = ?")
            params.append(body.categoria_id)
        if body.marca_id:
            where.append("marca_id = ?")
            params.append(body.marca_id)
        if body.proveedor_id:
            where.append("proveedor_id = ?")
            params.append(body.proveedor_id)
        if body.solo_moneda_usd or body.tipo_cambio == "usd":
            where.append("moneda_costo = 'USD'")

        prods = conn.execute(f"SELECT * FROM productos WHERE {' AND '.join(where)}", params).fetchall()
        if not prods:
            raise HTTPException(status_code=400, detail="No hay productos que coincidan con los filtros")

        snapshot = []
        if body.tipo_cambio == "usd":
            conn.execute(
                "INSERT INTO configuracion (clave, valor, updated_at) VALUES ('cotizacion_usd', ?, ?) ON CONFLICT(clave) DO UPDATE SET valor=excluded.valor, updated_at=excluded.updated_at",
                (str(q2(val)), now),
            )
            usd = q2(val)
            for p in prods:
                snapshot.append({
                    "id": p["id"], "costo_neto": p["costo_neto"],
                    "precio_l1": p["precio_l1"], "precio_l2": p["precio_l2"], "precio_l3": p["precio_l3"],
                })
                p1 = calc_precio_desde_costo(p["costo_neto"], "USD", usd, p["margen_l1"], p["iva_alicuota"], True)
                p2 = calc_precio_desde_costo(p["costo_neto"], "USD", usd, p["margen_l2"], p["iva_alicuota"], True)
                p3 = calc_precio_desde_costo(p["costo_neto"], "USD", usd, p["margen_l3"], p["iva_alicuota"], True)
                conn.execute(
                    "UPDATE productos SET precio_l1=?, precio_l2=?, precio_l3=?, updated_at=? WHERE id=?",
                    (str(p1), str(p2), str(p3), now, p["id"]),
                )
        else:
            factor = Decimal("1") + (val / Decimal("100"))
            for p in prods:
                snapshot.append({
                    "id": p["id"], "costo_neto": p["costo_neto"],
                    "precio_l1": p["precio_l1"], "precio_l2": p["precio_l2"], "precio_l3": p["precio_l3"],
                })
                new_c = q4(D(p["costo_neto"]) * factor)
                p1 = q2(D(p["precio_l1"]) * factor)
                p2 = q2(D(p["precio_l2"]) * factor)
                p3 = q2(D(p["precio_l3"]) * factor)
                conn.execute(
                    "UPDATE productos SET costo_neto=?, precio_l1=?, precio_l2=?, precio_l3=?, updated_at=? WHERE id=?",
                    (str(new_c), str(p1), str(p2), str(p3), now, p["id"]),
                )

        cur = conn.execute(
            """
            INSERT INTO listas_precio_historial (descripcion, filtro_json, tipo_cambio, valor_aplicado, cantidad_productos, snapshot_json, revertido, usuario_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                desc,
                json.dumps(body.model_dump(), default=str),
                body.tipo_cambio,
                str(val),
                len(snapshot),
                json.dumps(snapshot),
                user["id"],
                now,
            ),
        )
        log_audit(conn, user, "productos", "actualizacion_masiva", "listas_precio_historial", cur.lastrowid, None, {"cantidad": len(snapshot), "valor": str(val)}, get_client_ip(request))
    return {"ok": True, "historial_id": cur.lastrowid, "actualizados": len(snapshot)}


@router.post("/historial-precios/{hist_id}/revertir")
def revertir_precios(
    hist_id: int,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    now = now_iso()
    with atomic_tx() as conn:
        h = conn.execute("SELECT * FROM listas_precio_historial WHERE id = ?", (hist_id,)).fetchone()
        if not h:
            raise HTTPException(status_code=404, detail="Registro no encontrado")
        if h["revertido"]:
            raise HTTPException(status_code=400, detail="Este cambio ya fue revertido")
        snapshot = json.loads(h["snapshot_json"])
        for row in snapshot:
            conn.execute(
                "UPDATE productos SET costo_neto=?, precio_l1=?, precio_l2=?, precio_l3=?, updated_at=? WHERE id=?",
                (row["costo_neto"], row["precio_l1"], row["precio_l2"], row["precio_l3"], now, row["id"]),
            )
        conn.execute("UPDATE listas_precio_historial SET revertido = 1 WHERE id = ?", (hist_id,))
        log_audit(conn, user, "productos", "revertir_precios", "listas_precio_historial", hist_id, None, {"revertidos": len(snapshot)}, get_client_ip(request))
    return {"ok": True, "revertidos": len(snapshot)}


@router.delete("/ejemplos")
def eliminar_ejemplos(
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    with atomic_tx() as conn:
        cur = conn.execute("DELETE FROM productos WHERE es_ejemplo = 1")
        deleted = cur.rowcount
        log_audit(conn, user, "productos", "eliminar_ejemplos", "productos", "ejemplos", None, {"eliminados": deleted}, get_client_ip(request))
    return {"ok": True, "eliminados": deleted}


def _parse_import_rows(filename: str, content: bytes) -> List[Dict[str, str]]:
    ext = Path(filename or "").suffix.lower()
    rows_out: List[Dict[str, str]] = []
    if ext == ".csv":
        if b"\x00" in content[:4096]:
            raise HTTPException(status_code=400, detail="Archivo CSV corrupto o binario no válido.")
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("latin-1", errors="replace")
        lines = text.splitlines()
        if not lines:
            raise HTTPException(status_code=400, detail="El archivo CSV está vacío.")
        first_line = lines[0]
        delim = ";" if first_line.count(";") > first_line.count(",") else ","
        try:
            reader = csv.DictReader(io.StringIO(text), delimiter=delim)
            for r in reader:
                if not r:
                    continue
                rows_out.append({(k or "").strip().lower(): (v or "").strip() for k, v in r.items() if k is not None})
        except Exception:
            raise HTTPException(status_code=400, detail="No se pudo leer el archivo CSV (estructura inválida).")
    elif ext == ".xlsx":
        try:
            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            ws = wb.active
            it = ws.iter_rows(values_only=True)
            headers = [str(c or "").strip().lower() for c in next(it, [])]
            if not any(headers):
                raise HTTPException(status_code=400, detail="La planilla Excel no tiene encabezados.")
            for row in it:
                if not any(row):
                    continue
                rows_out.append({headers[i]: str(row[i] if row[i] is not None else "").strip() for i in range(min(len(headers), len(row)))})
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=400, detail="Archivo Excel (.xlsx) corrupto o ilegible.")
    else:
        raise HTTPException(status_code=400, detail="Solo se admiten archivos .csv o .xlsx")
    return rows_out


def _validate_import_row(idx: int, r: Dict[str, Any]) -> Dict[str, Any]:
    errores: List[str] = []
    # Check CSV Formula Injection in ANY cell
    for k, val in r.items():
        if is_csv_formula(val):
            errores.append(f"Fórmula no permitida en columna '{k}'")

    raw_cod = r.get("codigo") or r.get("sku") or ""
    raw_bar = r.get("codigo_barras") or r.get("barras") or ""
    raw_nom = r.get("nombre") or r.get("descripcion") or ""
    raw_cat = r.get("categoria") or ""
    raw_mar = r.get("marca") or ""
    raw_uni = (r.get("unidad") or "U").upper()
    raw_mon = (r.get("moneda_costo") or r.get("moneda") or "ARS").upper()
    raw_costo = r.get("costo_neto") or r.get("costo") or "0"
    raw_m1 = r.get("margen_l1") or "45"
    raw_p1 = r.get("precio_l1") or r.get("precio") or ""
    raw_iva = r.get("iva_alicuota") or r.get("iva") or "21"
    raw_stk = r.get("stock") or "0"
    raw_smin = r.get("stock_minimo") or "0"

    cod, bar, nom = "", "", ""
    try:
        cod = validate_code(raw_cod, field="Código", required=True).upper()
    except HTTPException as e:
        errores.append(str(e.detail))
    try:
        bar = validate_code(raw_bar, field="Barras", required=False)
    except HTTPException as e:
        errores.append(str(e.detail))
    try:
        nom = clean_text(raw_nom, field="Nombre", max_len=160, required=True)
    except HTTPException as e:
        errores.append(str(e.detail))

    if raw_uni not in VALID_UNIDADES:
        errores.append(f"Unidad inválida '{raw_uni}'")
    if raw_mon not in VALID_MONEDAS:
        errores.append(f"Moneda inválida '{raw_mon}'")

    costo_d, m1_d, iva_d, stk_d, smin_d = ZERO, Decimal("45"), Decimal("21"), ZERO, ZERO
    p1_str = ""
    try:
        costo_d = q4(parse_cost(raw_costo, field="Costo", allow_zero=True))
    except HTTPException as e:
        errores.append(str(e.detail))
    try:
        m1_d = q2(parse_percent(raw_m1, field="Margen L1", min_val=ZERO, max_val=Decimal("1000"), default=Decimal("45")))
    except HTTPException as e:
        errores.append(str(e.detail))
    if raw_p1 not in (None, ""):
        try:
            p1_str = str(q2(parse_money(raw_p1, field="Precio L1", allow_zero=True)))
        except HTTPException as e:
            errores.append(str(e.detail))
    try:
        iva_d = q2(parse_iva_alicuota(raw_iva, field="IVA"))
    except HTTPException as e:
        errores.append(str(e.detail))
    try:
        perm_dec = raw_uni in ("M", "KG", "L")
        stk_d = q3(parse_qty(raw_stk, field="Stock", permite_decimal=perm_dec, allow_zero=True, default=ZERO))
    except HTTPException as e:
        errores.append(str(e.detail))
    try:
        smin_d = q3(parse_qty(raw_smin, field="Stock mínimo", permite_decimal=True, allow_zero=True, default=ZERO))
    except HTTPException as e:
        errores.append(str(e.detail))

    return {
        "fila": idx,
        "codigo": cod or str(raw_cod)[:40],
        "codigo_barras": bar,
        "nombre": nom or str(raw_nom)[:80],
        "categoria": clean_text(raw_cat, max_len=80),
        "marca": clean_text(raw_mar, max_len=80),
        "unidad": raw_uni,
        "moneda_costo": raw_mon,
        "costo_neto": str(costo_d),
        "margen_l1": str(m1_d),
        "precio_l1": p1_str,
        "iva_alicuota": str(iva_d),
        "stock": str(stk_d),
        "stock_minimo": str(smin_d),
        "valido": len(errores) == 0,
        "errores": errores,
    }


@router.post("/importar/preview")
async def importar_preview(
    file: UploadFile = File(...),
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Archivo demasiado grande (máximo 5 MB)")
    if not content:
        raise HTTPException(status_code=400, detail="El archivo está vacío")
    rows = _parse_import_rows(file.filename or "", content)
    preview = [_validate_import_row(idx, r) for idx, r in enumerate(rows[:300], start=1)]
    valid_cnt = sum(1 for x in preview if x["valido"])
    invalid_cnt = len(preview) - valid_cnt
    return {
        "total_filas": len(rows),
        "validas": valid_cnt,
        "invalidas": invalid_cnt,
        "preview": preview,
    }


@router.post("/importar/confirmar")
def importar_confirmar(
    payload: Dict[str, Any],
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    rows = payload.get("rows") or []
    if not rows:
        raise HTTPException(status_code=400, detail="Sin filas para importar")

    validated = [_validate_import_row(idx, r) for idx, r in enumerate(rows, start=1)]
    valid_rows = [v for v in validated if v["valido"]]
    invalid_rows = [v for v in validated if not v["valido"]]
    if not valid_rows:
        first_err = "; ".join(invalid_rows[0]["errores"]) if invalid_rows else "Filas inválidas"
        raise HTTPException(status_code=400, detail=f"No hay filas válidas para importar. Fila 1: {first_err}")

    now = now_iso()
    creados = 0
    actualizados = 0
    with atomic_tx() as conn:
        usd = D(get_config_val(conn, "cotizacion_usd", "1200.00"))
        for r in valid_rows:
            cat_id = None
            if r["categoria"]:
                conn.execute("INSERT OR IGNORE INTO categorias (nombre, activo) VALUES (?, 1)", (r["categoria"],))
                cat_id = conn.execute("SELECT id FROM categorias WHERE nombre = ?", (r["categoria"],)).fetchone()["id"]
            marca_id = None
            if r["marca"]:
                conn.execute("INSERT OR IGNORE INTO marcas (nombre, activo) VALUES (?, 1)", (r["marca"],))
                marca_id = conn.execute("SELECT id FROM marcas WHERE nombre = ?", (r["marca"],)).fetchone()["id"]

            c_neto = D(r["costo_neto"])
            m1 = D(r["margen_l1"])
            iva = D(r["iva_alicuota"])
            p1 = q2(r["precio_l1"]) if r["precio_l1"] else calc_precio_desde_costo(c_neto, r["moneda_costo"], usd, m1, iva, True)
            p2 = calc_precio_desde_costo(c_neto, r["moneda_costo"], usd, max(ZERO, m1 - Decimal("10")), iva, True)
            p3 = calc_precio_desde_costo(c_neto, r["moneda_costo"], usd, max(ZERO, m1 - Decimal("20")), iva, True)

            ex = conn.execute("SELECT id FROM productos WHERE UPPER(codigo) = UPPER(?)", (r["codigo"],)).fetchone()
            if ex:
                conn.execute(
                    """
                    UPDATE productos SET nombre=?, codigo_barras=?, categoria_id=COALESCE(?,categoria_id),
                        marca_id=COALESCE(?,marca_id), unidad=?, moneda_costo=?, costo_neto=?,
                        margen_l1=?, precio_l1=?, precio_l2=?, precio_l3=?, iva_alicuota=?, stock=?, stock_minimo=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        r["nombre"], r["codigo_barras"], cat_id, marca_id, r["unidad"], r["moneda_costo"],
                        r["costo_neto"], r["margen_l1"], str(p1), str(p2), str(p3), r["iva_alicuota"],
                        r["stock"], r["stock_minimo"], now, ex["id"],
                    ),
                )
                actualizados += 1
            else:
                conn.execute(
                    """
                    INSERT INTO productos (
                        codigo, codigo_barras, nombre, categoria_id, marca_id, unidad, permite_decimal,
                        stock, stock_minimo, punto_pedido, moneda_costo, costo_neto,
                        margen_l1, margen_l2, margen_l3, precio_l1, precio_l2, precio_l3,
                        iva_alicuota, es_ejemplo, activo, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '35.00', '25.00', ?, ?, ?, ?, 0, 1, ?, ?)
                    """,
                    (
                        r["codigo"], r["codigo_barras"], r["nombre"], cat_id, marca_id, r["unidad"],
                        1 if r["unidad"] in ("M", "KG", "L") else 0,
                        r["stock"], r["stock_minimo"], r["stock_minimo"], r["moneda_costo"], r["costo_neto"],
                        r["margen_l1"], str(p1), str(p2), str(p3), r["iva_alicuota"], now, now,
                    ),
                )
                creados += 1
        log_audit(conn, user, "productos", "importar", "productos", "bulk", None, {"creados": creados, "actualizados": actualizados, "omitidas": len(invalid_rows)}, get_client_ip(request))
    return {"ok": True, "creados": creados, "actualizados": actualizados, "omitidas_invalidas": len(invalid_rows)}


@router.post("/etiquetas/pdf")
def generar_etiquetas(
    body: LabelsRequestIn,
    user: Dict = Depends(require_user),
    _csrf: Dict = Depends(require_csrf),
):
    if not body.items:
        raise HTTPException(status_code=400, detail="Seleccioná al menos un producto")
    if body.formato not in ("a4", "58mm", "80mm"):
        raise HTTPException(status_code=400, detail="Formato de etiqueta inválido")
    items_for_pdf = []
    with get_db() as conn:
        for it in body.items:
            pid = int(it.get("producto_id", 0))
            copias = int(it.get("copias", 1))
            if copias < 1 or copias > 100:
                raise HTTPException(status_code=400, detail="Cantidad de copias debe estar entre 1 y 100")
            row = conn.execute(
                """
                SELECT p.*, u.codigo AS ubicacion_codigo
                FROM productos p
                LEFT JOIN ubicaciones u ON u.id = p.ubicacion_id
                WHERE p.id = ?
                """,
                (pid,),
            ).fetchone()
            if row:
                items_for_pdf.append({"producto": dict(row), "copias": copias})
    if not items_for_pdf:
        raise HTTPException(status_code=404, detail="Productos no encontrados")
    pdf_bytes = generate_labels_pdf(items_for_pdf, formato=body.formato, lista=body.lista)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="etiquetas_{body.formato}.pdf"'},
    )
