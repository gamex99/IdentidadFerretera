import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Generator, List, Optional, Tuple

import bcrypt

from app.config import (
    ADMIN_DEFAULT_PASS,
    ADMIN_DEFAULT_USER,
    DATA_DIR,
    DB_PATH,
)
from app.money import D, q2

TZ_AR = timezone(timedelta(hours=-3))  # America/Argentina/Buenos_Aires (UTC-3, sin DST)

RG5616_COND_IVA_MAP = {
    "RI": 1,   # IVA Responsable Inscripto
    "EX": 4,   # IVA Sujeto Exento
    "CF": 5,   # Consumidor Final
    "MT": 6,   # Responsable Monotributo
    "NR": 7,   # Sujeto No Categorizado
}


def now_iso() -> str:
    return datetime.now(TZ_AR).strftime("%Y-%m-%d %H:%M:%S")


def today_iso() -> str:
    return datetime.now(TZ_AR).strftime("%Y-%m-%d")


def format_date_ar(iso_str: str) -> str:
    s = str(iso_str or "")[:10]
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return f"{s[8:10]}/{s[5:7]}/{s[0:4]}"
    return s


class CajaGuardError(Exception):
    """HTTP 409 business conflict when caja is closed, stale (previous day), or already open."""

    def __init__(self, code: str, detail: str, fecha_apertura: str = "", status_code: int = 409):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.fecha_apertura = fecha_apertura
        self.status_code = status_code


def get_caja_status(conn: sqlite3.Connection) -> Dict[str, Any]:
    hoy = today_iso()
    turno = conn.execute(
        "SELECT * FROM caja_turnos WHERE estado = 'abierta' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not turno:
        return {
            "estado": "cerrada",
            "caja": None,
            "es_dia_anterior": False,
            "fecha_apertura_ar": "",
            "hoy": hoy,
            "hoy_ar": format_date_ar(hoy),
        }
    t_dict = dict(turno)
    f_ap = str(t_dict.get("fecha_apertura") or "")[:10]
    f_ap_ar = format_date_ar(f_ap)
    if f_ap and f_ap < hoy:
        return {
            "estado": "dia_anterior",
            "caja": t_dict,
            "es_dia_anterior": True,
            "fecha_apertura_ar": f_ap_ar,
            "hoy": hoy,
            "hoy_ar": format_date_ar(hoy),
        }
    return {
        "estado": "abierta",
        "caja": t_dict,
        "es_dia_anterior": False,
        "fecha_apertura_ar": f_ap_ar,
        "hoy": hoy,
        "hoy_ar": format_date_ar(hoy),
    }


def require_caja_abierta_hoy(conn: sqlite3.Connection) -> Dict[str, Any]:
    st = get_caja_status(conn)
    if st["estado"] == "cerrada":
        raise CajaGuardError(
            code="CAJA_CERRADA",
            detail="La caja está cerrada. Debés realizar la Apertura de Caja del día antes de operar.",
        )
    if st["estado"] == "dia_anterior":
        f_ar = st["fecha_apertura_ar"]
        raise CajaGuardError(
            code="CAJA_DIA_ANTERIOR",
            detail=f"Tenés una caja abierta del {f_ar}. Debés realizar el Cierre Z para poder abrir la caja de hoy.",
            fecha_apertura=f_ar,
        )
    return st["caja"]


_DB_WRITE_VERSION: int = 1


def bump_db_version() -> int:
    global _DB_WRITE_VERSION
    _DB_WRITE_VERSION += 1
    return _DB_WRITE_VERSION


def get_db_version() -> Tuple[int, int, int]:
    """Fast coherency token combining in-process write counter + SQLite file/WAL mtime_ns."""
    try:
        st = os.stat(str(DB_PATH))
        wal_path = str(DB_PATH) + "-wal"
        wal_mt = os.stat(wal_path).st_mtime_ns if os.path.exists(wal_path) else 0
        return (_DB_WRITE_VERSION, st.st_mtime_ns, wal_mt)
    except OSError:
        return (_DB_WRITE_VERSION, 0, 0)


def _configure_conn(conn: sqlite3.Connection) -> sqlite3.Connection:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA cache_size=-16000;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA mmap_size=67108864;")
    return conn


def connect_db(isolation_level: Optional[str] = "") -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15.0, isolation_level=isolation_level)
    return _configure_conn(conn)


@contextmanager
def get_db() -> Generator[sqlite3.Connection, None, None]:
    conn = connect_db(isolation_level="")
    try:
        yield conn
        changed = conn.total_changes > 0
        conn.commit()
        if changed:
            bump_db_version()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def atomic_tx() -> Generator[sqlite3.Connection, None, None]:
    """Explicit BEGIN IMMEDIATE ... COMMIT / ROLLBACK transaction for financial & stock safety."""
    conn = connect_db(isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
        bump_db_version()
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def next_number(conn: sqlite3.Connection, clave: str) -> int:
    conn.execute(
        "INSERT OR IGNORE INTO numeradores (clave, ultimo_numero) VALUES (?, 0)",
        (clave,),
    )
    conn.execute(
        "UPDATE numeradores SET ultimo_numero = ultimo_numero + 1 WHERE clave = ?",
        (clave,),
    )
    row = conn.execute(
        "SELECT ultimo_numero FROM numeradores WHERE clave = ?", (clave,)
    ).fetchone()
    return int(row["ultimo_numero"])


def get_config_map(conn: sqlite3.Connection) -> Dict[str, str]:
    rows = conn.execute("SELECT clave, valor FROM configuracion").fetchall()
    return {r["clave"]: r["valor"] for r in rows}


def get_config_val(conn: sqlite3.Connection, clave: str, default: str = "") -> str:
    row = conn.execute(
        "SELECT valor FROM configuracion WHERE clave = ?", (clave,)
    ).fetchone()
    return row["valor"] if row and row["valor"] is not None else default


def set_config_val(conn: sqlite3.Connection, clave: str, valor: str) -> None:
    conn.execute(
        """
        INSERT INTO configuracion (clave, valor, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(clave) DO UPDATE SET valor=excluded.valor, updated_at=excluded.updated_at
        """,
        (clave, str(valor), now_iso()),
    )


SCHEMA_SQL = """
-- 1. SISTEMA Y SEGURIDAD
CREATE TABLE IF NOT EXISTS usuarios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    nombre TEXT NOT NULL,
    email TEXT DEFAULT '',
    password_hash TEXT NOT NULL,
    rol TEXT NOT NULL CHECK(rol IN ('admin','encargado','cajero')),
    activo INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sesiones_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    usuario_id INTEGER,
    username TEXT NOT NULL,
    ip TEXT DEFAULT '',
    user_agent TEXT DEFAULT '',
    evento TEXT NOT NULL,
    detalle TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_sesiones_fecha ON sesiones_log(created_at);

CREATE TABLE IF NOT EXISTS auditoria (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    usuario_id INTEGER,
    username TEXT NOT NULL,
    modulo TEXT NOT NULL,
    accion TEXT NOT NULL,
    entidad TEXT NOT NULL,
    entidad_id TEXT DEFAULT '',
    antes_json TEXT DEFAULT '',
    despues_json TEXT DEFAULT '',
    ip TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_auditoria_fecha ON auditoria(created_at);
CREATE INDEX IF NOT EXISTS idx_auditoria_modulo ON auditoria(modulo);

CREATE TABLE IF NOT EXISTS configuracion (
    clave TEXT PRIMARY KEY,
    valor TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS numeradores (
    clave TEXT PRIMARY KEY,
    ultimo_numero INTEGER NOT NULL DEFAULT 0
);

-- 2. CATALOGO, STOCK Y FERRETERIA
CREATE TABLE IF NOT EXISTS categorias (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL UNIQUE,
    descripcion TEXT DEFAULT '',
    activo INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS marcas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL UNIQUE,
    activo INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS ubicaciones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo TEXT NOT NULL UNIQUE,
    descripcion TEXT DEFAULT '',
    activo INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS proveedores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    razon_social TEXT NOT NULL,
    cuit TEXT DEFAULT '',
    condicion_iva TEXT NOT NULL DEFAULT 'RI',
    domicilio TEXT DEFAULT '',
    localidad TEXT DEFAULT '',
    telefono TEXT DEFAULT '',
    whatsapp TEXT DEFAULT '',
    email TEXT DEFAULT '',
    dias_plazo INTEGER NOT NULL DEFAULT 30,
    saldo_cc TEXT NOT NULL DEFAULT '0.00',
    notas TEXT DEFAULT '',
    activo INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_proveedores_cuit ON proveedores(cuit);

CREATE TABLE IF NOT EXISTS productos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo TEXT NOT NULL UNIQUE,
    codigo_barras TEXT DEFAULT '',
    codigo_proveedor TEXT DEFAULT '',
    nombre TEXT NOT NULL,
    descripcion TEXT DEFAULT '',
    categoria_id INTEGER,
    marca_id INTEGER,
    ubicacion_id INTEGER,
    proveedor_id INTEGER,
    unidad TEXT NOT NULL DEFAULT 'U' CHECK(unidad IN ('U','M','KG','L','CJA','BOL','PAQ')),
    permite_decimal INTEGER NOT NULL DEFAULT 0,
    stock TEXT NOT NULL DEFAULT '0.000',
    stock_minimo TEXT NOT NULL DEFAULT '0.000',
    punto_pedido TEXT NOT NULL DEFAULT '0.000',
    moneda_costo TEXT NOT NULL DEFAULT 'ARS' CHECK(moneda_costo IN ('ARS','USD')),
    costo_neto TEXT NOT NULL DEFAULT '0.0000',
    margen_l1 TEXT NOT NULL DEFAULT '45.00',
    margen_l2 TEXT NOT NULL DEFAULT '35.00',
    margen_l3 TEXT NOT NULL DEFAULT '25.00',
    precio_l1 TEXT NOT NULL DEFAULT '0.00',
    precio_l2 TEXT NOT NULL DEFAULT '0.00',
    precio_l3 TEXT NOT NULL DEFAULT '0.00',
    iva_alicuota TEXT NOT NULL DEFAULT '21.00',
    imagen_url TEXT DEFAULT '',
    es_ejemplo INTEGER NOT NULL DEFAULT 0,
    activo INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (categoria_id) REFERENCES categorias(id) ON DELETE SET NULL,
    FOREIGN KEY (marca_id) REFERENCES marcas(id) ON DELETE SET NULL,
    FOREIGN KEY (ubicacion_id) REFERENCES ubicaciones(id) ON DELETE SET NULL,
    FOREIGN KEY (proveedor_id) REFERENCES proveedores(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_productos_codigo ON productos(codigo);
CREATE INDEX IF NOT EXISTS idx_productos_barras ON productos(codigo_barras);
CREATE INDEX IF NOT EXISTS idx_productos_nombre ON productos(nombre);
CREATE INDEX IF NOT EXISTS idx_productos_cat ON productos(categoria_id);

CREATE TABLE IF NOT EXISTS producto_presentaciones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    producto_id INTEGER NOT NULL,
    nombre TEXT NOT NULL,
    unidad TEXT NOT NULL DEFAULT 'CJA',
    factor_conversion TEXT NOT NULL DEFAULT '1.000',
    codigo_barras TEXT DEFAULT '',
    precio_override TEXT DEFAULT '',
    activo INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (producto_id) REFERENCES productos(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_pres_producto ON producto_presentaciones(producto_id);
CREATE INDEX IF NOT EXISTS idx_pres_barras ON producto_presentaciones(codigo_barras);

CREATE TABLE IF NOT EXISTS movimientos_stock (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    producto_id INTEGER NOT NULL,
    tipo TEXT NOT NULL,
    cantidad TEXT NOT NULL,
    stock_anterior TEXT NOT NULL,
    stock_nuevo TEXT NOT NULL,
    costo_unitario TEXT NOT NULL DEFAULT '0.0000',
    referencia_tipo TEXT DEFAULT '',
    referencia_id INTEGER,
    motivo TEXT DEFAULT '',
    usuario_id INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (producto_id) REFERENCES productos(id) ON DELETE CASCADE,
    FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_movstock_prod ON movimientos_stock(producto_id);
CREATE INDEX IF NOT EXISTS idx_movstock_fecha ON movimientos_stock(created_at);

CREATE TABLE IF NOT EXISTS listas_precio_historial (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    descripcion TEXT NOT NULL,
    filtro_json TEXT NOT NULL DEFAULT '{}',
    tipo_cambio TEXT NOT NULL,
    valor_aplicado TEXT NOT NULL,
    cantidad_productos INTEGER NOT NULL DEFAULT 0,
    snapshot_json TEXT NOT NULL,
    revertido INTEGER NOT NULL DEFAULT 0,
    usuario_id INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE SET NULL
);

-- 3. CLIENTES Y CUENTAS CORRIENTES
CREATE TABLE IF NOT EXISTS clientes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo TEXT DEFAULT '',
    nombre TEXT NOT NULL,
    cuit_dni TEXT DEFAULT '',
    condicion_iva TEXT NOT NULL DEFAULT 'CF' CHECK(condicion_iva IN ('RI','CF','MT','EX','NR')),
    condicion_iva_id INTEGER NOT NULL DEFAULT 5,
    domicilio TEXT DEFAULT '',
    localidad TEXT DEFAULT '',
    provincia TEXT DEFAULT '',
    whatsapp TEXT DEFAULT '',
    email TEXT DEFAULT '',
    lista_default INTEGER NOT NULL DEFAULT 1 CHECK(lista_default IN (1,2,3)),
    limite_credito TEXT NOT NULL DEFAULT '0.00',
    dias_plazo INTEGER NOT NULL DEFAULT 30,
    saldo_cc TEXT NOT NULL DEFAULT '0.00',
    notas TEXT DEFAULT '',
    activo INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_clientes_nombre ON clientes(nombre);
CREATE INDEX IF NOT EXISTS idx_clientes_cuit ON clientes(cuit_dni);

-- 6. CAJA Y TESORERIA (created before ventas/recibos FKs)
CREATE TABLE IF NOT EXISTS caja_turnos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    usuario_id INTEGER,
    usuario_nombre TEXT NOT NULL,
    fecha_apertura TEXT NOT NULL,
    fecha_cierre TEXT DEFAULT '',
    monto_inicial TEXT NOT NULL DEFAULT '0.00',
    total_ventas_efectivo TEXT NOT NULL DEFAULT '0.00',
    total_ventas_otros TEXT NOT NULL DEFAULT '0.00',
    total_ingresos TEXT NOT NULL DEFAULT '0.00',
    total_retiros TEXT NOT NULL DEFAULT '0.00',
    total_cobranzas_ef TEXT NOT NULL DEFAULT '0.00',
    saldo_teorico TEXT NOT NULL DEFAULT '0.00',
    saldo_contado TEXT NOT NULL DEFAULT '0.00',
    diferencia TEXT NOT NULL DEFAULT '0.00',
    estado TEXT NOT NULL DEFAULT 'abierta' CHECK(estado IN ('abierta','cerrada')),
    nro_cierre_z INTEGER,
    observaciones TEXT DEFAULT '',
    FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_caja_estado ON caja_turnos(estado);

CREATE TABLE IF NOT EXISTS cuentas_tesoreria (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL UNIQUE,
    tipo TEXT NOT NULL CHECK(tipo IN ('caja','banco','billetera')),
    moneda TEXT NOT NULL DEFAULT 'ARS',
    cbu_alias TEXT DEFAULT '',
    saldo TEXT NOT NULL DEFAULT '0.00',
    activo INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cheques (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    origen TEXT NOT NULL DEFAULT 'terceros' CHECK(origen IN ('terceros','propio')),
    banco TEXT NOT NULL,
    numero TEXT NOT NULL,
    cuit_librador TEXT DEFAULT '',
    librador_nombre TEXT DEFAULT '',
    importe TEXT NOT NULL,
    fecha_emision TEXT NOT NULL,
    fecha_cobro TEXT NOT NULL,
    estado TEXT NOT NULL DEFAULT 'en_cartera' CHECK(estado IN ('en_cartera','depositado','endosado','cobrado','rechazado')),
    cliente_id INTEGER,
    proveedor_id INTEGER,
    cuenta_destino_id INTEGER,
    venta_id INTEGER,
    recibo_id INTEGER,
    op_id INTEGER,
    observaciones TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE SET NULL,
    FOREIGN KEY (proveedor_id) REFERENCES proveedores(id) ON DELETE SET NULL,
    FOREIGN KEY (cuenta_destino_id) REFERENCES cuentas_tesoreria(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_cheques_estado ON cheques(estado);
CREATE INDEX IF NOT EXISTS idx_cheques_cobro ON cheques(fecha_cobro);

CREATE TABLE IF NOT EXISTS vouchers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo TEXT NOT NULL UNIQUE,
    cliente_id INTEGER,
    monto_original TEXT NOT NULL,
    saldo_disponible TEXT NOT NULL,
    origen_venta_id INTEGER,
    fecha_emision TEXT NOT NULL,
    fecha_vto TEXT DEFAULT '',
    estado TEXT NOT NULL DEFAULT 'activo' CHECK(estado IN ('activo','usado','anulado')),
    observaciones TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE SET NULL
);

-- 4. VENTAS, MOSTRADOR, PRESUPUESTOS Y REMITOS
CREATE TABLE IF NOT EXISTS ventas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tipo TEXT NOT NULL CHECK(tipo IN ('A','B','C','X','PRESUP','REMITO','NC','ND')),
    pto_vta INTEGER NOT NULL DEFAULT 1,
    nro_cbte INTEGER NOT NULL DEFAULT 0,
    numero_completo TEXT NOT NULL,
    fecha TEXT NOT NULL,
    fecha_vto TEXT DEFAULT '',
    cliente_id INTEGER,
    cliente_nombre TEXT NOT NULL,
    cliente_cuit TEXT DEFAULT '',
    cliente_cond_iva TEXT NOT NULL DEFAULT 'CF',
    vendedor_id INTEGER,
    vendedor_nombre TEXT DEFAULT '',
    lista_precio INTEGER NOT NULL DEFAULT 1,
    transporte TEXT DEFAULT '',
    subtotal TEXT NOT NULL DEFAULT '0.00',
    desc_global_pct TEXT NOT NULL DEFAULT '0.00',
    desc_global_monto TEXT NOT NULL DEFAULT '0.00',
    recargo_financiero TEXT NOT NULL DEFAULT '0.00',
    voucher_id INTEGER,
    voucher_monto TEXT NOT NULL DEFAULT '0.00',
    neto TEXT NOT NULL DEFAULT '0.00',
    iva TEXT NOT NULL DEFAULT '0.00',
    iva_contenido TEXT NOT NULL DEFAULT '0.00',
    percepcion_iibb TEXT NOT NULL DEFAULT '0.00',
    total TEXT NOT NULL DEFAULT '0.00',
    estado TEXT NOT NULL DEFAULT 'confirmada' CHECK(estado IN ('confirmada','pendiente','anulada','convertida','reservada')),
    cbte_asociado_id INTEGER,
    cae TEXT DEFAULT '',
    cae_vto TEXT DEFAULT '',
    arca_estado TEXT NOT NULL DEFAULT 'interno',
    external_ref TEXT UNIQUE,
    caja_turno_id INTEGER,
    observaciones TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE SET NULL,
    FOREIGN KEY (vendedor_id) REFERENCES usuarios(id) ON DELETE SET NULL,
    FOREIGN KEY (cbte_asociado_id) REFERENCES ventas(id) ON DELETE SET NULL,
    FOREIGN KEY (caja_turno_id) REFERENCES caja_turnos(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_ventas_fecha ON ventas(fecha);
CREATE INDEX IF NOT EXISTS idx_ventas_cliente ON ventas(cliente_id);
CREATE INDEX IF NOT EXISTS idx_ventas_tipo ON ventas(tipo, estado);
CREATE INDEX IF NOT EXISTS idx_ventas_num ON ventas(numero_completo);

CREATE TABLE IF NOT EXISTS venta_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venta_id INTEGER NOT NULL,
    producto_id INTEGER,
    presentacion_id INTEGER,
    codigo TEXT DEFAULT '',
    descripcion TEXT NOT NULL,
    unidad TEXT NOT NULL DEFAULT 'U',
    factor_conversion TEXT NOT NULL DEFAULT '1.000',
    cantidad TEXT NOT NULL,
    cant_devuelta TEXT NOT NULL DEFAULT '0.000',
    precio_unitario TEXT NOT NULL,
    costo_unitario_hist TEXT NOT NULL DEFAULT '0.0000',
    desc_pct TEXT NOT NULL DEFAULT '0.00',
    desc_monto TEXT NOT NULL DEFAULT '0.00',
    iva_alicuota TEXT NOT NULL DEFAULT '21.00',
    subtotal_neto TEXT NOT NULL DEFAULT '0.00',
    iva_monto TEXT NOT NULL DEFAULT '0.00',
    subtotal_total TEXT NOT NULL DEFAULT '0.00',
    FOREIGN KEY (venta_id) REFERENCES ventas(id) ON DELETE CASCADE,
    FOREIGN KEY (producto_id) REFERENCES productos(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_vitems_venta ON venta_items(venta_id);

CREATE TABLE IF NOT EXISTS venta_pagos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venta_id INTEGER NOT NULL,
    medio TEXT NOT NULL CHECK(medio IN ('efectivo','debito','credito','transferencia','mp','cta_cte','cheque','voucher')),
    monto TEXT NOT NULL,
    recargo_pct TEXT NOT NULL DEFAULT '0.00',
    recargo_monto TEXT NOT NULL DEFAULT '0.00',
    cuenta_tesoreria_id INTEGER,
    cheque_id INTEGER,
    voucher_id INTEGER,
    referencia TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (venta_id) REFERENCES ventas(id) ON DELETE CASCADE,
    FOREIGN KEY (cuenta_tesoreria_id) REFERENCES cuentas_tesoreria(id) ON DELETE SET NULL,
    FOREIGN KEY (cheque_id) REFERENCES cheques(id) ON DELETE SET NULL,
    FOREIGN KEY (voucher_id) REFERENCES vouchers(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_vpagos_venta ON venta_pagos(venta_id);

CREATE TABLE IF NOT EXISTS recibos_cobranza (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nro_recibo TEXT NOT NULL UNIQUE,
    fecha TEXT NOT NULL,
    cliente_id INTEGER NOT NULL,
    total TEXT NOT NULL,
    interes_mora TEXT NOT NULL DEFAULT '0.00',
    observacion TEXT DEFAULT '',
    estado TEXT NOT NULL DEFAULT 'emitido' CHECK(estado IN ('emitido','anulado')),
    usuario_id INTEGER,
    caja_turno_id INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE RESTRICT,
    FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE SET NULL,
    FOREIGN KEY (caja_turno_id) REFERENCES caja_turnos(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_recibos_cliente ON recibos_cobranza(cliente_id);
CREATE INDEX IF NOT EXISTS idx_recibos_fecha ON recibos_cobranza(fecha);

CREATE TABLE IF NOT EXISTS cc_clientes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cliente_id INTEGER NOT NULL,
    fecha TEXT NOT NULL,
    fecha_vto TEXT DEFAULT '',
    tipo TEXT NOT NULL,
    comprobante_ref TEXT DEFAULT '',
    venta_id INTEGER,
    recibo_id INTEGER,
    debe TEXT NOT NULL DEFAULT '0.00',
    haber TEXT NOT NULL DEFAULT '0.00',
    saldo_acumulado TEXT NOT NULL DEFAULT '0.00',
    saldo_pendiente_cbte TEXT NOT NULL DEFAULT '0.00',
    observacion TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE CASCADE,
    FOREIGN KEY (venta_id) REFERENCES ventas(id) ON DELETE SET NULL,
    FOREIGN KEY (recibo_id) REFERENCES recibos_cobranza(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_ccc_cliente ON cc_clientes(cliente_id);
CREATE INDEX IF NOT EXISTS idx_ccc_fecha ON cc_clientes(fecha);

CREATE TABLE IF NOT EXISTS recibo_imputaciones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recibo_id INTEGER NOT NULL,
    cc_cliente_id INTEGER NOT NULL,
    venta_id INTEGER,
    monto_imputado TEXT NOT NULL,
    FOREIGN KEY (recibo_id) REFERENCES recibos_cobranza(id) ON DELETE CASCADE,
    FOREIGN KEY (cc_cliente_id) REFERENCES cc_clientes(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS recibo_medios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recibo_id INTEGER NOT NULL,
    medio TEXT NOT NULL,
    monto TEXT NOT NULL,
    cuenta_tesoreria_id INTEGER,
    cheque_id INTEGER,
    referencia TEXT DEFAULT '',
    FOREIGN KEY (recibo_id) REFERENCES recibos_cobranza(id) ON DELETE CASCADE,
    FOREIGN KEY (cuenta_tesoreria_id) REFERENCES cuentas_tesoreria(id) ON DELETE SET NULL,
    FOREIGN KEY (cheque_id) REFERENCES cheques(id) ON DELETE SET NULL
);

-- 5. PROVEEDORES Y COMPRAS
CREATE TABLE IF NOT EXISTS compras (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proveedor_id INTEGER NOT NULL,
    tipo_cbte TEXT NOT NULL DEFAULT 'FA',
    nro_cbte TEXT NOT NULL,
    fecha TEXT NOT NULL,
    fecha_vto TEXT DEFAULT '',
    moneda TEXT NOT NULL DEFAULT 'ARS',
    cotizacion_usd TEXT NOT NULL DEFAULT '1.00',
    neto TEXT NOT NULL DEFAULT '0.00',
    iva TEXT NOT NULL DEFAULT '0.00',
    percepcion_iibb TEXT NOT NULL DEFAULT '0.00',
    percepcion_iva TEXT NOT NULL DEFAULT '0.00',
    retencion_ganancias TEXT NOT NULL DEFAULT '0.00',
    otros_impuestos TEXT NOT NULL DEFAULT '0.00',
    total TEXT NOT NULL DEFAULT '0.00',
    saldo_pendiente TEXT NOT NULL DEFAULT '0.00',
    estado TEXT NOT NULL DEFAULT 'confirmada' CHECK(estado IN ('confirmada','pagada','parcial','anulada')),
    observaciones TEXT DEFAULT '',
    usuario_id INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (proveedor_id) REFERENCES proveedores(id) ON DELETE RESTRICT,
    FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_compras_prov ON compras(proveedor_id);
CREATE INDEX IF NOT EXISTS idx_compras_fecha ON compras(fecha);

CREATE TABLE IF NOT EXISTS compra_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    compra_id INTEGER NOT NULL,
    producto_id INTEGER,
    presentacion_id INTEGER,
    descripcion TEXT NOT NULL,
    unidad TEXT NOT NULL DEFAULT 'U',
    factor_conversion TEXT NOT NULL DEFAULT '1.000',
    cantidad TEXT NOT NULL,
    unidades_stock TEXT NOT NULL,
    costo_unitario TEXT NOT NULL,
    moneda TEXT NOT NULL DEFAULT 'ARS',
    iva_alicuota TEXT NOT NULL DEFAULT '21.00',
    subtotal_neto TEXT NOT NULL DEFAULT '0.00',
    iva_monto TEXT NOT NULL DEFAULT '0.00',
    subtotal_total TEXT NOT NULL DEFAULT '0.00',
    FOREIGN KEY (compra_id) REFERENCES compras(id) ON DELETE CASCADE,
    FOREIGN KEY (producto_id) REFERENCES productos(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS ordenes_pago (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nro_op TEXT NOT NULL UNIQUE,
    fecha TEXT NOT NULL,
    proveedor_id INTEGER NOT NULL,
    total TEXT NOT NULL,
    observacion TEXT DEFAULT '',
    estado TEXT NOT NULL DEFAULT 'emitida' CHECK(estado IN ('emitida','anulada')),
    usuario_id INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (proveedor_id) REFERENCES proveedores(id) ON DELETE RESTRICT,
    FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_op_prov ON ordenes_pago(proveedor_id);

CREATE TABLE IF NOT EXISTS cc_proveedores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proveedor_id INTEGER NOT NULL,
    fecha TEXT NOT NULL,
    fecha_vto TEXT DEFAULT '',
    tipo TEXT NOT NULL,
    comprobante_ref TEXT DEFAULT '',
    compra_id INTEGER,
    op_id INTEGER,
    debe TEXT NOT NULL DEFAULT '0.00',
    haber TEXT NOT NULL DEFAULT '0.00',
    saldo_acumulado TEXT NOT NULL DEFAULT '0.00',
    saldo_pendiente_cbte TEXT NOT NULL DEFAULT '0.00',
    observacion TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (proveedor_id) REFERENCES proveedores(id) ON DELETE CASCADE,
    FOREIGN KEY (compra_id) REFERENCES compras(id) ON DELETE SET NULL,
    FOREIGN KEY (op_id) REFERENCES ordenes_pago(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_ccp_prov ON cc_proveedores(proveedor_id);

CREATE TABLE IF NOT EXISTS op_imputaciones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id INTEGER NOT NULL,
    compra_id INTEGER NOT NULL,
    cc_proveedor_id INTEGER,
    monto_imputado TEXT NOT NULL,
    FOREIGN KEY (op_id) REFERENCES ordenes_pago(id) ON DELETE CASCADE,
    FOREIGN KEY (compra_id) REFERENCES compras(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS op_medios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id INTEGER NOT NULL,
    medio TEXT NOT NULL,
    monto TEXT NOT NULL,
    cuenta_tesoreria_id INTEGER,
    cheque_id INTEGER,
    referencia TEXT DEFAULT '',
    FOREIGN KEY (op_id) REFERENCES ordenes_pago(id) ON DELETE CASCADE,
    FOREIGN KEY (cuenta_tesoreria_id) REFERENCES cuentas_tesoreria(id) ON DELETE SET NULL,
    FOREIGN KEY (cheque_id) REFERENCES cheques(id) ON DELETE SET NULL
);

-- CAJA MOVIMIENTOS Y TESORERIA MOVIMIENTOS
CREATE TABLE IF NOT EXISTS caja_movimientos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    caja_turno_id INTEGER NOT NULL,
    tipo TEXT NOT NULL,
    medio TEXT NOT NULL DEFAULT 'efectivo',
    monto TEXT NOT NULL,
    concepto TEXT DEFAULT '',
    referencia_tipo TEXT DEFAULT '',
    referencia_id INTEGER,
    usuario_id INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (caja_turno_id) REFERENCES caja_turnos(id) ON DELETE CASCADE,
    FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_cajamov_turno ON caja_movimientos(caja_turno_id);

CREATE TABLE IF NOT EXISTS tesoreria_movimientos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cuenta_id INTEGER NOT NULL,
    fecha TEXT NOT NULL,
    tipo TEXT NOT NULL,
    monto TEXT NOT NULL,
    saldo_posterior TEXT NOT NULL,
    concepto TEXT DEFAULT '',
    referencia_tipo TEXT DEFAULT '',
    referencia_id INTEGER,
    conciliado INTEGER NOT NULL DEFAULT 0,
    fecha_conciliacion TEXT DEFAULT '',
    usuario_id INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (cuenta_id) REFERENCES cuentas_tesoreria(id) ON DELETE CASCADE,
    FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_tesmov_cuenta ON tesoreria_movimientos(cuenta_id);
CREATE INDEX IF NOT EXISTS idx_tesmov_fecha ON tesoreria_movimientos(fecha);

-- 7. FISCAL Y CONTABLE (MODULAR)
CREATE TABLE IF NOT EXISTS plan_cuentas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo TEXT NOT NULL UNIQUE,
    nombre TEXT NOT NULL,
    tipo TEXT NOT NULL CHECK(tipo IN ('activo','pasivo','patrimonio','ingreso','egreso')),
    imputable INTEGER NOT NULL DEFAULT 1,
    activo INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS asientos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    numero INTEGER NOT NULL UNIQUE,
    fecha TEXT NOT NULL,
    concepto TEXT NOT NULL,
    referencia_tipo TEXT DEFAULT '',
    referencia_id INTEGER,
    total_debe TEXT NOT NULL,
    total_haber TEXT NOT NULL,
    usuario_id INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_asientos_fecha ON asientos(fecha);

CREATE TABLE IF NOT EXISTS asiento_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asiento_id INTEGER NOT NULL,
    cuenta_id INTEGER NOT NULL,
    debe TEXT NOT NULL DEFAULT '0.00',
    haber TEXT NOT NULL DEFAULT '0.00',
    detalle TEXT DEFAULT '',
    FOREIGN KEY (asiento_id) REFERENCES asientos(id) ON DELETE CASCADE,
    FOREIGN KEY (cuenta_id) REFERENCES plan_cuentas(id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS arca_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venta_id INTEGER,
    external_ref TEXT DEFAULT '',
    modo TEXT NOT NULL,
    tipo_cbte_arca INTEGER DEFAULT 0,
    pto_vta INTEGER DEFAULT 1,
    nro_cbte INTEGER DEFAULT 0,
    request_json TEXT DEFAULT '',
    response_json TEXT DEFAULT '',
    cae TEXT DEFAULT '',
    cae_vto TEXT DEFAULT '',
    resultado TEXT DEFAULT '',
    observaciones TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (venta_id) REFERENCES ventas(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_arcalog_venta ON arca_log(venta_id);

-- 8. TOMA DE INVENTARIO FISICO
CREATE TABLE IF NOT EXISTS inventario_sesiones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL,
    alcance TEXT NOT NULL DEFAULT 'total' CHECK(alcance IN ('total','categoria','ubicacion','proveedor')),
    filtro_id INTEGER,
    estado TEXT NOT NULL DEFAULT 'abierta' CHECK(estado IN ('abierta','conciliada','cancelada')),
    creada_por INTEGER,
    creada_por_nombre TEXT DEFAULT '',
    creada_en TEXT NOT NULL,
    cerrada_por INTEGER,
    cerrada_por_nombre TEXT DEFAULT '',
    cerrada_en TEXT DEFAULT '',
    observaciones TEXT DEFAULT '',
    FOREIGN KEY (creada_por) REFERENCES usuarios(id) ON DELETE SET NULL,
    FOREIGN KEY (cerrada_por) REFERENCES usuarios(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_inv_ses_estado ON inventario_sesiones(estado);

CREATE TABLE IF NOT EXISTS inventario_conteos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sesion_id INTEGER NOT NULL,
    producto_id INTEGER NOT NULL,
    stock_teorico_snapshot TEXT NOT NULL DEFAULT '0.000',
    cantidad_contada TEXT NOT NULL DEFAULT '0.000',
    diferencia TEXT NOT NULL DEFAULT '0.000',
    costo_unitario_snapshot TEXT NOT NULL DEFAULT '0.0000',
    impacto_valorizado TEXT NOT NULL DEFAULT '0.00',
    modo_carga TEXT NOT NULL DEFAULT 'reemplazar' CHECK(modo_carga IN ('reemplazar','sumar')),
    contado_por INTEGER,
    contado_por_nombre TEXT DEFAULT '',
    actualizado_en TEXT NOT NULL,
    UNIQUE(sesion_id, producto_id),
    FOREIGN KEY (sesion_id) REFERENCES inventario_sesiones(id) ON DELETE CASCADE,
    FOREIGN KEY (producto_id) REFERENCES productos(id) ON DELETE CASCADE,
    FOREIGN KEY (contado_por) REFERENCES usuarios(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_inv_cnt_ses ON inventario_conteos(sesion_id);

-- 9. ADJUNTOS DE FACTURAS DE COMPRA (FOTO / PDF + OCR)
CREATE TABLE IF NOT EXISTS compra_adjuntos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    compra_id INTEGER,
    archivo_uuid TEXT NOT NULL UNIQUE,
    nombre_original TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    tamano_bytes INTEGER NOT NULL DEFAULT 0,
    metodo_extraccion TEXT NOT NULL DEFAULT 'manual' CHECK(metodo_extraccion IN ('vision_api','pdf_texto','tesseract_local','manual')),
    json_extraido TEXT DEFAULT '',
    creado_por INTEGER,
    creado_en TEXT NOT NULL,
    FOREIGN KEY (compra_id) REFERENCES compras(id) ON DELETE SET NULL,
    FOREIGN KEY (creado_por) REFERENCES usuarios(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_comp_adj_compra ON compra_adjuntos(compra_id);
"""


def _run_additive_migrations(conn: sqlite3.Connection) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(usuarios)").fetchall()}
    if "token_version" not in cols:
        conn.execute("ALTER TABLE usuarios ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1")
    p_cols = {r["name"] for r in conn.execute("PRAGMA table_info(productos)").fetchall()}
    if "tipo_item" not in p_cols:
        conn.execute("ALTER TABLE productos ADD COLUMN tipo_item TEXT NOT NULL DEFAULT 'producto'")
    v_cols = {r["name"] for r in conn.execute("PRAGMA table_info(ventas)").fetchall()}
    if "concepto_arca" not in v_cols:
        conn.execute("ALTER TABLE ventas ADD COLUMN concepto_arca INTEGER NOT NULL DEFAULT 1")
    vi_cols = {r["name"] for r in conn.execute("PRAGMA table_info(venta_items)").fetchall()}
    if "es_servicio" not in vi_cols:
        conn.execute("ALTER TABLE venta_items ADD COLUMN es_servicio INTEGER NOT NULL DEFAULT 0")
    # Fix legacy placeholder CUIT if unmodified
    row_cuit = conn.execute("SELECT valor FROM configuracion WHERE clave = 'cuit'").fetchone()
    if row_cuit and row_cuit["valor"] == "30-71234567-9":
        conn.execute("UPDATE configuracion SET valor = '30-71234567-1', updated_at = ? WHERE clave = 'cuit'", (now_iso(),))
    # Upgrade legacy default brand name only if unmodified by the user
    row_nf = conn.execute("SELECT valor FROM configuracion WHERE clave = 'nombre_fantasia'").fetchone()
    if row_nf and row_nf["valor"] == "Ferretería ERP & POS":
        conn.execute("UPDATE configuracion SET valor = 'IdentidadFerretera', updated_at = ? WHERE clave = 'nombre_fantasia'", (now_iso(),))
    # Performance & concurrency indexes (idempotent)
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_arcalog_extref ON arca_log(external_ref, resultado);
        CREATE INDEX IF NOT EXISTS idx_ventas_estado_fecha ON ventas(estado, fecha, tipo);
        CREATE INDEX IF NOT EXISTS idx_productos_activo_nombre ON productos(activo, nombre);
        CREATE INDEX IF NOT EXISTS idx_productos_cod_nocase ON productos(codigo COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS idx_productos_barras_nocase ON productos(codigo_barras COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS idx_pres_barras_nocase ON producto_presentaciones(codigo_barras COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS idx_cc_clientes_mora ON cc_clientes(cliente_id, fecha_vto);
        """
    )


def init_db() -> None:
    conn = connect_db(isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.executescript(SCHEMA_SQL)
        _run_additive_migrations(conn)
    finally:
        conn.close()
    seed_db()
    bump_db_version()


def seed_db() -> None:
    now = now_iso()
    with atomic_tx() as conn:
        # 1. Default Config
        default_recargos = json.dumps({
            "efectivo": 0,
            "debito": 0,
            "transferencia": 0,
            "mp": 3.5,
            "credito": 10.0,
            "cheque": 0,
            "cta_cte": 0,
        })
        defaults = {
            "razon_social": "Ferretería Industrial del Sur S.R.L.",
            "nombre_fantasia": "IdentidadFerretera",
            "cuit": "30-71234567-1",
            "ingresos_brutos": "901-123456-7",
            "inicio_actividades": "01/03/2020",
            "condicion_iva_emisor": "RI",
            "domicilio_comercial": "Av. San Martín 1450",
            "localidad": "Buenos Aires, Argentina",
            "telefono": "+54 9 11 5555-0100",
            "email": "ventas@ferreteriaerp.local",
            "logo_url": "",
            "pto_vta": "1",
            "cotizacion_usd": "1200.00",
            "recargos_medios_pago": default_recargos,
            "interes_mora_mensual": "6.00",
            "telegram_alerts": "1",
            "contabilidad_activa": "0",
            "arca_modo": "interno",
            "stock_negativo_permitido": "0",
            "pie_comprobante": "Gracias por su compra. Cambios dentro de los 15 días con comprobante.",
            "session_idle_minutes": "60",
            "pdf_duplicado": "0",
            "ocr_provider": "local",
            "cajero_edita_precio_servicio": "1",
        }
        for k, v in defaults.items():
            conn.execute(
                "INSERT OR IGNORE INTO configuracion (clave, valor, updated_at) VALUES (?, ?, ?)",
                (k, v, now),
            )

        # 2. Admin user
        admin_exists = conn.execute(
            "SELECT id FROM usuarios WHERE username = ?", (ADMIN_DEFAULT_USER,)
        ).fetchone()
        if not admin_exists:
            raw_pass = ADMIN_DEFAULT_PASS or secrets.token_urlsafe(12)
            pw_hash = bcrypt.hashpw(raw_pass.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
            conn.execute(
                """
                INSERT INTO usuarios (username, nombre, email, password_hash, rol, activo, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'admin', 1, ?, ?)
                """,
                (ADMIN_DEFAULT_USER, "Administrador General", "admin@ferreteriaerp.local", pw_hash, now, now),
            )

        # 3. Cliente Consumidor Final
        cf = conn.execute(
            "SELECT id FROM clientes WHERE nombre = 'Consumidor Final'"
        ).fetchone()
        if not cf:
            conn.execute(
                """
                INSERT INTO clientes (codigo, nombre, cuit_dni, condicion_iva, condicion_iva_id,
                    domicilio, localidad, provincia, lista_default, limite_credito, dias_plazo, saldo_cc, activo, created_at, updated_at)
                VALUES ('CLI-0001', 'Consumidor Final', '00000000', 'CF', 5, '-', '-', '-', 1, '0.00', 0, '0.00', 1, ?, ?)
                """,
                (now, now),
            )

        # 4. Cuentas de Tesorería
        cuentas = [
            ("Caja Mostrador", "caja", "ARS", "Efectivo en mostrador"),
            ("Banco Nación CC", "banco", "ARS", "ferreteria.nacion.cc"),
            ("Mercado Pago", "billetera", "ARS", "ferreteria.mp"),
        ]
        for nombre, tipo, moneda, alias in cuentas:
            conn.execute(
                """
                INSERT OR IGNORE INTO cuentas_tesoreria (nombre, tipo, moneda, cbu_alias, saldo, activo, created_at)
                VALUES (?, ?, ?, ?, '0.00', 1, ?)
                """,
                (nombre, tipo, moneda, alias, now),
            )

        # 5. Plan de Cuentas Base
        plan = [
            ("1.1.01", "Caja", "activo"),
            ("1.1.02", "Bancos y Billeteras", "activo"),
            ("1.1.03", "Valores a Depositar (Cheques)", "activo"),
            ("1.1.04", "Deudores por Ventas (Cta. Cte.)", "activo"),
            ("1.1.05", "Mercaderías", "activo"),
            ("1.1.06", "IVA Crédito Fiscal", "activo"),
            ("1.1.07", "Percepciones y Retenciones a Favor", "activo"),
            ("2.1.01", "Proveedores", "pasivo"),
            ("2.1.02", "IVA Débito Fiscal", "pasivo"),
            ("2.1.03", "Percepciones IIBB a Pagar", "pasivo"),
            ("2.1.04", "Vouchers / Anticipos de Clientes", "pasivo"),
            ("3.1.01", "Capital Social", "patrimonio"),
            ("4.1.01", "Ventas de Mercaderías", "ingreso"),
            ("4.1.02", "Intereses y Recargos Ganados", "ingreso"),
            ("5.1.01", "Costo de Mercadería Vendida (CMV)", "egreso"),
            ("5.1.02", "Descuentos Otorgados", "egreso"),
            ("5.1.03", "Gastos Generales y Diferencias de Caja", "egreso"),
        ]
        for cod, nom, tipo in plan:
            conn.execute(
                "INSERT OR IGNORE INTO plan_cuentas (codigo, nombre, tipo, imputable, activo) VALUES (?, ?, ?, 1, 1)",
                (cod, nom, tipo),
            )

        # 6. Categorias, Marcas, Ubicaciones
        cats = ["Bulonería", "Herramientas Manuales", "Herramientas Eléctricas", "Electricidad", "Plomería", "Pinturería", "Construcción"]
        for c in cats:
            conn.execute("INSERT OR IGNORE INTO categorias (nombre, activo) VALUES (?, 1)", (c,))
        marcas = ["Bahco", "Stanley", "Bosch", "Alba", "Tigre", "Genérica"]
        for m in marcas:
            conn.execute("INSERT OR IGNORE INTO marcas (nombre, activo) VALUES (?, 1)", (m,))
        ubics = [("A1-01", "Pasillo A - Bulonería"), ("A1-02", "Pasillo A - Fijaciones"), ("B2-01", "Pasillo B - Herramientas"), ("C1-01", "Pasillo C - Electricidad"), ("D1-01", "Pasillo D - Plomería/Pintura")]
        for u_cod, u_desc in ubics:
            conn.execute("INSERT OR IGNORE INTO ubicaciones (codigo, descripcion, activo) VALUES (?, ?, 1)", (u_cod, u_desc))

        # 7. Seed 10 example hardware products only if products table is completely empty
        cnt = conn.execute("SELECT COUNT(*) AS c FROM productos").fetchone()["c"]
        if cnt == 0:
            cat_map = {r["nombre"]: r["id"] for r in conn.execute("SELECT id, nombre FROM categorias").fetchall()}
            marca_map = {r["nombre"]: r["id"] for r in conn.execute("SELECT id, nombre FROM marcas").fetchall()}
            ubic_map = {r["codigo"]: r["id"] for r in conn.execute("SELECT id, codigo FROM ubicaciones").fetchall()}
            usd = D(get_config_val(conn, "cotizacion_usd", "1200.00"))

            ejemplos = [
                ("BUL-001", "7790001000011", "Tornillo Autoperforante T2 6x1\" (x Unid)", "Bulonería", "Genérica", "A1-01", "U", 0, "500", "100", "200", "ARS", "18.00", "60", "45", "30", "21"),
                ("BUL-002", "7790001000028", "Clavo Punta París 2\" (x Kg)", "Bulonería", "Genérica", "A1-02", "KG", 1, "42.500", "10.000", "20.000", "ARS", "2900.00", "50", "40", "30", "21"),
                ("HER-001", "7790001000035", "Martillo Galponero Mango Fibra 20oz", "Herramientas Manuales", "Stanley", "B2-01", "U", 0, "14", "5", "8", "ARS", "12500.00", "45", "35", "25", "21"),
                ("HER-002", "7790001000042", "Llave Francesa Ajustable 10\"", "Herramientas Manuales", "Bahco", "B2-01", "U", 0, "4", "6", "10", "USD", "16.50", "45", "35", "25", "21"),
                ("ELE-001", "7790001000059", "Taladro Percutor 650W 13mm GSB 13 RE", "Herramientas Eléctricas", "Bosch", "B2-01", "U", 0, "6", "3", "5", "USD", "78.00", "40", "30", "22", "10.5"),
                ("CAB-001", "7790001000066", "Cable Unipolar 2.5mm Normalizado (x Metro)", "Electricidad", "Genérica", "C1-01", "M", 1, "280.000", "50.000", "100.000", "ARS", "520.00", "55", "45", "35", "21"),
                ("CAB-002", "7790001000073", "Cinta Aisladora PVC Negra 20m", "Electricidad", "Genérica", "C1-01", "U", 0, "35", "15", "25", "ARS", "950.00", "65", "50", "35", "21"),
                ("PLO-001", "7790001000080", "Caño Termofusión Agua 20mm x 4m", "Plomería", "Tigre", "D1-01", "U", 0, "24", "10", "20", "ARS", "3100.00", "45", "35", "25", "21"),
                ("PIN-001", "7790001000097", "Látex Interior Mate Blanco x 20L", "Pinturería", "Alba", "D1-01", "L", 0, "3", "5", "8", "ARS", "54000.00", "38", "30", "22", "21"),
                ("CON-001", "7790001000103", "Cemento Portland Bolsa 50kg", "Construcción", "Genérica", "D1-01", "BOL", 0, "18", "20", "40", "ARS", "7900.00", "28", "22", "18", "21"),
            ]
            for (cod, bar, nom, cat, mar, ubi, uni, dec, stk, smin, pped, mon, cneto, m1, m2, m3, iva) in ejemplos:
                c_ars = D(cneto) * usd if mon == "USD" else D(cneto)
                iva_mult = Decimal("1") + D(iva) / Decimal("100")
                p1 = q2(c_ars * (Decimal("1") + D(m1) / Decimal("100")) * iva_mult)
                p2 = q2(c_ars * (Decimal("1") + D(m2) / Decimal("100")) * iva_mult)
                p3 = q2(c_ars * (Decimal("1") + D(m3) / Decimal("100")) * iva_mult)
                conn.execute(
                    """
                    INSERT INTO productos (
                        codigo, codigo_barras, nombre, categoria_id, marca_id, ubicacion_id,
                        unidad, permite_decimal, stock, stock_minimo, punto_pedido,
                        moneda_costo, costo_neto, margen_l1, margen_l2, margen_l3,
                        precio_l1, precio_l2, precio_l3, iva_alicuota, es_ejemplo, activo, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?)
                    """,
                    (
                        cod, bar, nom, cat_map.get(cat), marca_map.get(mar), ubic_map.get(ubi),
                        uni, dec, stk, smin, pped, mon, cneto, m1, m2, m3,
                        str(p1), str(p2), str(p3), iva, now, now
                    ),
                )
            # Add example presentation (Caja x 1000 for BUL-001)
            bul = conn.execute("SELECT id FROM productos WHERE codigo='BUL-001'").fetchone()
            if bul:
                conn.execute(
                    """
                    INSERT INTO producto_presentaciones (producto_id, nombre, unidad, factor_conversion, codigo_barras, activo)
                    VALUES (?, 'Caja x 1000 u.', 'CJA', '1000.000', '7790001999011', 1)
                    """,
                    (bul["id"],),
                )
