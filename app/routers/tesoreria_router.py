from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.auth import get_client_ip, log_audit, require_csrf, require_roles
from app.db import atomic_tx, get_db, now_iso, today_iso
from app.money import D, ZERO, q2
from app.validators import (
    VALID_MONEDAS,
    clean_text,
    parse_money,
    validate_code,
    validate_cuit_mod11,
    validate_date_order,
    validate_iso_date,
)

router = APIRouter(prefix="/api/tesoreria", tags=["tesoreria"])


class CuentaCreateIn(BaseModel):
    nombre: str
    tipo: str = "banco"
    moneda: str = "ARS"
    cbu_alias: str = ""
    saldo_inicial: str = "0"


class TransferenciaIn(BaseModel):
    origen_id: int
    destino_id: int
    monto: str
    concepto: str = "Transferencia interna"


class ChequeCreateIn(BaseModel):
    origen: str = "terceros"
    banco: str
    numero: str
    cuit_librador: str = ""
    librador_nombre: str = ""
    importe: str
    fecha_emision: Optional[str] = None
    fecha_cobro: str
    observaciones: str = ""


class ChequeEstadoIn(BaseModel):
    estado: str
    cuenta_destino_id: Optional[int] = None
    observaciones: str = ""


@router.get("/resumen")
def tesoreria_resumen(
    cuenta_id: Optional[int] = None,
    user: Dict = Depends(require_roles("admin", "encargado")),
):
    d48h = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")
    with get_db() as conn:
        cuentas = [dict(r) for r in conn.execute("SELECT * FROM cuentas_tesoreria WHERE activo = 1 ORDER BY id").fetchall()]
        where_m = ["1=1"]
        params_m: List[Any] = []
        if cuenta_id:
            where_m.append("m.cuenta_id = ?")
            params_m.append(cuenta_id)
        movs = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT m.*, c.nombre AS cuenta_nombre
                FROM tesoreria_movimientos m
                JOIN cuentas_tesoreria c ON c.id = m.cuenta_id
                WHERE {' AND '.join(where_m)}
                ORDER BY m.id DESC LIMIT 120
                """,
                params_m,
            ).fetchall()
        ]
        cheques_vencer = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM cheques WHERE estado = 'en_cartera' AND fecha_cobro <= ? ORDER BY fecha_cobro ASC",
                (d48h,),
            ).fetchall()
        ]
    return {"cuentas": cuentas, "movimientos": movs, "cheques_por_vencer": cheques_vencer}


@router.post("/cuentas")
def create_cuenta(
    body: CuentaCreateIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    nombre = clean_text(body.nombre, field="Nombre de cuenta", max_len=100, required=True)
    if body.tipo not in ("caja", "banco", "billetera"):
        raise HTTPException(status_code=400, detail="Tipo de cuenta inválido.")
    mon = clean_text(body.moneda or "ARS", max_len=5).upper()
    if mon not in VALID_MONEDAS:
        raise HTTPException(status_code=400, detail="Moneda inválida (ARS o USD).")
    alias = clean_text(body.cbu_alias, field="CBU / Alias", max_len=100)
    sal = q2(parse_money(body.saldo_inicial, field="Saldo inicial", allow_zero=True, default=ZERO))
    now = now_iso()
    with atomic_tx() as conn:
        dup = conn.execute("SELECT id FROM cuentas_tesoreria WHERE UPPER(nombre) = UPPER(?)", (nombre,)).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail=f"Ya existe una cuenta llamada '{nombre}'.")
        cur = conn.execute(
            """
            INSERT INTO cuentas_tesoreria (nombre, tipo, moneda, cbu_alias, saldo, activo, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (nombre, body.tipo, mon, alias, str(sal), now),
        )
        cid = cur.lastrowid
        if sal != ZERO:
            conn.execute(
                """
                INSERT INTO tesoreria_movimientos (cuenta_id, fecha, tipo, monto, saldo_posterior, concepto, usuario_id, created_at)
                VALUES (?, ?, 'ingreso', ?, ?, 'Saldo inicial', ?, ?)
                """,
                (cid, now, str(sal), str(sal), user["id"], now),
            )
        log_audit(conn, user, "tesoreria", "create_cuenta", "cuentas_tesoreria", cid, None, {"nombre": nombre}, get_client_ip(request))
        row = conn.execute("SELECT * FROM cuentas_tesoreria WHERE id = ?", (cid,)).fetchone()
    return dict(row)


@router.post("/transferencias")
def transferir(
    body: TransferenciaIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    if body.origen_id == body.destino_id:
        raise HTTPException(status_code=400, detail="Las cuentas origen y destino deben ser distintas.")
    monto = q2(parse_money(body.monto, field="Monto transferencia", allow_zero=False))
    concepto = clean_text(body.concepto, field="Concepto", max_len=200) or "Transferencia interna"
    now = now_iso()
    with atomic_tx() as conn:
        orig = conn.execute("SELECT * FROM cuentas_tesoreria WHERE id = ?", (body.origen_id,)).fetchone()
        dest = conn.execute("SELECT * FROM cuentas_tesoreria WHERE id = ?", (body.destino_id,)).fetchone()
        if not orig or not dest:
            raise HTTPException(status_code=404, detail="Cuenta no encontrada.")
        ns_o = q2(D(orig["saldo"]) - monto)
        ns_d = q2(D(dest["saldo"]) + monto)
        conn.execute("UPDATE cuentas_tesoreria SET saldo = ? WHERE id = ?", (str(ns_o), orig["id"]))
        conn.execute("UPDATE cuentas_tesoreria SET saldo = ? WHERE id = ?", (str(ns_d), dest["id"]))
        conn.execute(
            """
            INSERT INTO tesoreria_movimientos (cuenta_id, fecha, tipo, monto, saldo_posterior, concepto, usuario_id, created_at)
            VALUES (?, ?, 'transferencia_out', ?, ?, ?, ?, ?)
            """,
            (orig["id"], now, str(monto), str(ns_o), f"Transferencia a {dest['nombre']}: {concepto}", user["id"], now),
        )
        conn.execute(
            """
            INSERT INTO tesoreria_movimientos (cuenta_id, fecha, tipo, monto, saldo_posterior, concepto, usuario_id, created_at)
            VALUES (?, ?, 'transferencia_in', ?, ?, ?, ?, ?)
            """,
            (dest["id"], now, str(monto), str(ns_d), f"Transferencia desde {orig['nombre']}: {concepto}", user["id"], now),
        )
        log_audit(conn, user, "tesoreria", "transferencia", "cuentas_tesoreria", f"{orig['id']}->{dest['id']}", None, {"monto": str(monto)}, get_client_ip(request))
    return {"ok": True, "saldo_origen": str(ns_o), "saldo_destino": str(ns_d)}


@router.post("/movimientos/{mov_id}/conciliar")
def toggle_conciliar(
    mov_id: int,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    now = now_iso()
    with atomic_tx() as conn:
        m = conn.execute("SELECT * FROM tesoreria_movimientos WHERE id = ?", (mov_id,)).fetchone()
        if not m:
            raise HTTPException(status_code=404, detail="Movimiento no encontrado")
        nuevo = 0 if m["conciliado"] else 1
        conn.execute(
            "UPDATE tesoreria_movimientos SET conciliado = ?, fecha_conciliacion = ? WHERE id = ?",
            (nuevo, now if nuevo else "", mov_id),
        )
    return {"ok": True, "conciliado": bool(nuevo)}


@router.get("/cheques")
def list_cheques(
    estado: str = "",
    q: str = "",
    user: Dict = Depends(require_roles("admin", "encargado")),
):
    where = ["1=1"]
    params: List[Any] = []
    if estado:
        where.append("ch.estado = ?")
        params.append(estado)
    q_clean = clean_text(q, max_len=100)
    if q_clean:
        like = f"%{q_clean}%"
        where.append("(ch.banco LIKE ? OR ch.numero LIKE ? OR ch.librador_nombre LIKE ?)")
        params.extend([like, like, like])
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT ch.*, c.nombre AS cliente_nombre, p.razon_social AS proveedor_nombre
            FROM cheques ch
            LEFT JOIN clientes c ON c.id = ch.cliente_id
            LEFT JOIN proveedores p ON p.id = ch.proveedor_id
            WHERE {' AND '.join(where)}
            ORDER BY ch.fecha_cobro ASC, ch.id DESC
            """,
            params,
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/cheques")
def create_cheque(
    body: ChequeCreateIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    banco = clean_text(body.banco, field="Banco", max_len=80, required=True)
    numero = validate_code(body.numero, field="Número de cheque", required=True)
    cuit_lib = validate_cuit_mod11(body.cuit_librador, field="CUIT librador", required=False)
    lib_nom = clean_text(body.librador_nombre, field="Librador", max_len=120)
    imp = q2(parse_money(body.importe, field="Importe cheque", allow_zero=False))
    f_em = validate_iso_date(body.fecha_emision or today_iso(), field="Fecha emisión cheque", required=True)
    f_cob = validate_iso_date(body.fecha_cobro, field="Fecha cobro cheque", required=True)
    validate_date_order(f_em, f_cob, "Fecha emisión cheque", "Fecha cobro cheque")
    obs = clean_text(body.observaciones, field="Observaciones", max_len=250)

    now = now_iso()
    with atomic_tx() as conn:
        cur = conn.execute(
            """
            INSERT INTO cheques (origen, banco, numero, cuit_librador, librador_nombre, importe, fecha_emision, fecha_cobro, estado, observaciones, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'en_cartera', ?, ?, ?)
            """,
            (
                body.origen if body.origen in ("terceros", "propio") else "terceros",
                banco, numero, cuit_lib, lib_nom, str(imp), f_em, f_cob, obs, now, now,
            ),
        )
        cid = cur.lastrowid
        log_audit(conn, user, "tesoreria", "create_cheque", "cheques", cid, None, {"numero": numero, "importe": str(imp)}, get_client_ip(request))
        row = conn.execute("SELECT * FROM cheques WHERE id = ?", (cid,)).fetchone()
    return dict(row)


@router.post("/cheques/{cheque_id}/estado")
def cambiar_estado_cheque(
    cheque_id: int,
    body: ChequeEstadoIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    if body.estado not in ("en_cartera", "depositado", "endosado", "cobrado", "rechazado"):
        raise HTTPException(status_code=400, detail="Estado de cheque inválido.")
    obs = clean_text(body.observaciones, field="Observaciones", max_len=250)
    now = now_iso()
    with atomic_tx() as conn:
        ch = conn.execute("SELECT * FROM cheques WHERE id = ?", (cheque_id,)).fetchone()
        if not ch:
            raise HTTPException(status_code=404, detail="Cheque no encontrado.")
        prev_estado = ch["estado"]
        cuenta_id = body.cuenta_destino_id or ch["cuenta_destino_id"]

        if body.estado == "cobrado" and prev_estado != "cobrado":
            if not cuenta_id:
                r_b = conn.execute("SELECT id FROM cuentas_tesoreria WHERE tipo = 'banco' AND activo = 1 ORDER BY id ASC LIMIT 1").fetchone()
                cuenta_id = r_b["id"] if r_b else None
            if cuenta_id:
                cta = conn.execute("SELECT saldo FROM cuentas_tesoreria WHERE id = ? AND activo = 1", (cuenta_id,)).fetchone()
                if not cta:
                    raise HTTPException(status_code=400, detail="Cuenta de tesorería destino inválida o inactiva.")
                imp = q2(ch["importe"])
                ns = q2(D(cta["saldo"]) + imp)
                conn.execute("UPDATE cuentas_tesoreria SET saldo = ? WHERE id = ?", (str(ns), cuenta_id))
                conn.execute(
                    """
                    INSERT INTO tesoreria_movimientos (cuenta_id, fecha, tipo, monto, saldo_posterior, concepto, referencia_tipo, referencia_id, usuario_id, created_at)
                    VALUES (?, ?, 'ingreso', ?, ?, ?, 'cheque', ?, ?, ?)
                    """,
                    (cuenta_id, now, str(imp), str(ns), f"Cobro cheque {ch['banco']} #{ch['numero']}", cheque_id, user["id"], now),
                )

        conn.execute(
            "UPDATE cheques SET estado = ?, cuenta_destino_id = ?, observaciones = COALESCE(NULLIF(?,''), observaciones), updated_at = ? WHERE id = ?",
            (body.estado, cuenta_id, obs, now, cheque_id),
        )
        log_audit(conn, user, "tesoreria", "estado_cheque", "cheques", cheque_id, {"estado": prev_estado}, {"estado": body.estado}, get_client_ip(request))
        row = conn.execute("SELECT * FROM cheques WHERE id = ?", (cheque_id,)).fetchone()
    return {"ok": True, "cheque": dict(row)}
