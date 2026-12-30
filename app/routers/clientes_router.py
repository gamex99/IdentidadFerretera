import csv
import io
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

from app.accounting import asiento_cobranza
from app.auth import get_client_ip, log_audit, require_csrf, require_roles, require_user
from app.db import RG5616_COND_IVA_MAP, atomic_tx, get_config_map, get_config_val, get_db, next_number, now_iso, require_caja_abierta_hoy, today_iso
from app.money import D, ZERO, calc_interes_mora, q2
from app.pdf_service import generate_recibo_pdf
from app.validators import (
    VALID_COND_IVA,
    clean_text,
    parse_money,
    sanitize_csv_cell,
    validate_code,
    validate_cuit_or_dni,
    validate_date_order,
    validate_email,
    validate_iso_date,
    validate_phone,
)

router = APIRouter(prefix="/api/clientes", tags=["clientes"])


class ClienteIn(BaseModel):
    codigo: str = ""
    nombre: str
    cuit_dni: str = ""
    condicion_iva: str = "CF"
    domicilio: str = ""
    localidad: str = ""
    provincia: str = ""
    whatsapp: str = ""
    email: str = ""
    lista_default: int = 1
    limite_credito: str = "0"
    dias_plazo: int = 30
    notas: str = ""
    activo: int = 1


class CobranzaMedioIn(BaseModel):
    medio: str
    monto: str
    cuenta_tesoreria_id: Optional[int] = None
    referencia: str = ""
    cheque: Optional[Dict[str, Any]] = None


class CobranzaImputacionIn(BaseModel):
    cc_cliente_id: int
    monto: str


class CobranzaIn(BaseModel):
    cliente_id: int
    medios: List[CobranzaMedioIn]
    imputaciones: Optional[List[CobranzaImputacionIn]] = None
    incluir_interes_mora: bool = False
    interes_mora_manual: Optional[str] = None
    observacion: str = ""


def _validate_cliente_body(body: ClienteIn) -> Dict[str, Any]:
    nombre = clean_text(body.nombre, field="Nombre / Razón Social", max_len=160, required=True)
    cond = clean_text(body.condicion_iva or "CF", field="Condición IVA", max_len=5, required=True).upper()
    if cond not in VALID_COND_IVA:
        raise HTTPException(status_code=400, detail="Condición IVA inválida (RI, CF, MT, EX o NR)")
    cuit_dni = validate_cuit_or_dni(body.cuit_dni, condicion_iva=cond, field="CUIT / DNI")
    codigo = validate_code(body.codigo, field="Código cliente", required=False).upper()
    domicilio = clean_text(body.domicilio, field="Domicilio", max_len=200)
    localidad = clean_text(body.localidad, field="Localidad", max_len=100)
    provincia = clean_text(body.provincia, field="Provincia", max_len=100)
    whatsapp = validate_phone(body.whatsapp, field="WhatsApp", required=False)
    email = validate_email(body.email, field="Email", required=False)
    notas = clean_text(body.notas, field="Notas", max_len=400)
    lista = int(body.lista_default)
    if lista not in (1, 2, 3):
        raise HTTPException(status_code=400, detail="Lista de precios inválida (1, 2 o 3)")
    limite = q2(parse_money(body.limite_credito, field="Límite de crédito", allow_zero=True, default=ZERO))
    plazo = int(body.dias_plazo)
    if plazo < 0 or plazo > 365:
        raise HTTPException(status_code=400, detail="Días de plazo debe estar entre 0 y 365")
    return {
        "codigo": codigo,
        "nombre": nombre,
        "cuit_dni": cuit_dni,
        "condicion_iva": cond,
        "condicion_iva_id": RG5616_COND_IVA_MAP[cond],
        "domicilio": domicilio,
        "localidad": localidad,
        "provincia": provincia,
        "whatsapp": whatsapp,
        "email": email,
        "lista_default": lista,
        "limite_credito": str(limite),
        "dias_plazo": plazo,
        "notas": notas,
        "activo": 1 if body.activo else 0,
    }


def _calc_aging_and_mora(conn, cliente_id: int, tasa_mensual: Decimal) -> Dict[str, Any]:
    today_dt = datetime.now().date()
    pendientes = conn.execute(
        """
        SELECT * FROM cc_clientes
        WHERE cliente_id = ? AND CAST(saldo_pendiente_cbte AS REAL) > 0
        ORDER BY fecha ASC, id ASC
        """,
        (cliente_id,),
    ).fetchall()
    b_0_30 = ZERO
    b_31_60 = ZERO
    b_60_plus = ZERO
    mora_total = ZERO
    vencido_total = ZERO
    items_pend = []

    for r in pendientes:
        sp = q2(r["saldo_pendiente_cbte"])
        f_base = r["fecha_vto"] or r["fecha"]
        try:
            dt_vto = datetime.strptime(str(f_base)[:10], "%Y-%m-%d").date()
            dias = (today_dt - dt_vto).days
        except Exception:
            dias = 0
        if dias <= 30:
            b_0_30 += sp
        elif dias <= 60:
            b_31_60 += sp
        else:
            b_60_plus += sp
        interes = calc_interes_mora(sp, tasa_mensual, dias) if dias > 0 else ZERO
        if dias > 0:
            vencido_total += sp
            mora_total += interes
        d = dict(r)
        d["dias_vencidos"] = max(0, dias)
        d["interes_sugerido"] = str(interes)
        items_pend.append(d)

    return {
        "tramo_0_30": str(q2(b_0_30)),
        "tramo_31_60": str(q2(b_31_60)),
        "tramo_60_plus": str(q2(b_60_plus)),
        "vencido_total": str(q2(vencido_total)),
        "interes_mora_sugerido": str(q2(mora_total)),
        "pendientes": items_pend,
    }


@router.get("")
def list_clientes(
    q: str = "",
    solo_deudores: bool = False,
    condicion_iva: str = "",
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    user: Dict = Depends(require_user),
):
    where = ["activo = 1"]
    params: List[Any] = []
    q_clean = clean_text(q, max_len=100)
    if q_clean:
        like = f"%{q_clean}%"
        where.append("(nombre LIKE ? OR cuit_dni LIKE ? OR codigo LIKE ? OR whatsapp LIKE ?)")
        params.extend([like, like, like, like])
    if solo_deudores:
        where.append("CAST(saldo_cc AS REAL) > 0")
    if condicion_iva:
        where.append("condicion_iva = ?")
        params.append(condicion_iva.upper())

    where_sql = " AND ".join(where)
    offset = (page - 1) * page_size

    with get_db() as conn:
        tasa_mora = D(get_config_val(conn, "interes_mora_mensual", "6.00"))
        total_cnt = conn.execute(f"SELECT COUNT(*) AS c FROM clientes WHERE {where_sql}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM clientes WHERE {where_sql} ORDER BY nombre ASC LIMIT ? OFFSET ?",
            params + [page_size, offset],
        ).fetchall()
        items = []
        today = today_iso()
        cli_ids = [r["id"] for r in rows]
        mora_set = set()
        if cli_ids:
            placeholders = ",".join("?" for _ in cli_ids)
            for mr in conn.execute(
                f"""
                SELECT cliente_id FROM cc_clientes
                WHERE cliente_id IN ({placeholders})
                  AND CAST(saldo_pendiente_cbte AS REAL) > 0
                  AND fecha_vto != '' AND fecha_vto < ?
                GROUP BY cliente_id
                """,
                cli_ids + [today],
            ).fetchall():
                mora_set.add(mr["cliente_id"])
        for r in rows:
            d = dict(r)
            d["en_mora"] = r["id"] in mora_set
            items.append(d)
    return {"items": items, "total": total_cnt, "page": page, "page_size": page_size, "tasa_mora_mensual": str(tasa_mora)}


@router.get("/{cliente_id}")
def get_cliente_detalle(cliente_id: int, user: Dict = Depends(require_user)):
    with get_db() as conn:
        cli = conn.execute("SELECT * FROM clientes WHERE id = ?", (cliente_id,)).fetchone()
        if not cli:
            raise HTTPException(status_code=404, detail="Cliente no encontrado")
        tasa = D(get_config_val(conn, "interes_mora_mensual", "6.00"))
        movs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM cc_clientes WHERE cliente_id = ? ORDER BY id DESC LIMIT 200",
                (cliente_id,),
            ).fetchall()
        ]
        recibos = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM recibos_cobranza WHERE cliente_id = ? ORDER BY id DESC LIMIT 50",
                (cliente_id,),
            ).fetchall()
        ]
        aging = _calc_aging_and_mora(conn, cliente_id, tasa)
    return {
        "cliente": dict(cli),
        "movimientos": movs,
        "recibos": recibos,
        "aging": aging,
        "tasa_mora_mensual": str(tasa),
    }


@router.post("")
def create_cliente(
    body: ClienteIn,
    request: Request,
    user: Dict = Depends(require_user),
    _csrf: Dict = Depends(require_csrf),
):
    v = _validate_cliente_body(body)
    now = now_iso()
    with atomic_tx() as conn:
        cod = v["codigo"] or f"CLI-{next_number(conn, 'cliente'):04d}"
        if v["codigo"]:
            dup = conn.execute("SELECT id FROM clientes WHERE UPPER(codigo) = UPPER(?)", (cod,)).fetchone()
            if dup:
                raise HTTPException(status_code=409, detail=f"Ya existe un cliente con código '{cod}'.")
        if v["cuit_dni"] and v["cuit_dni"] not in ("0", "00000000"):
            dup_c = conn.execute("SELECT id, nombre FROM clientes WHERE cuit_dni = ? AND activo = 1", (v["cuit_dni"],)).fetchone()
            if dup_c:
                raise HTTPException(status_code=409, detail=f"Ya existe el cliente '{dup_c['nombre']}' con CUIT/DNI {v['cuit_dni']}.")
        cur = conn.execute(
            """
            INSERT INTO clientes (
                codigo, nombre, cuit_dni, condicion_iva, condicion_iva_id,
                domicilio, localidad, provincia, whatsapp, email,
                lista_default, limite_credito, dias_plazo, saldo_cc, notas, activo, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '0.00', ?, ?, ?, ?)
            """,
            (
                cod, v["nombre"], v["cuit_dni"], v["condicion_iva"], v["condicion_iva_id"],
                v["domicilio"], v["localidad"], v["provincia"], v["whatsapp"], v["email"],
                v["lista_default"], v["limite_credito"], v["dias_plazo"], v["notas"], v["activo"], now, now,
            ),
        )
        cid = cur.lastrowid
        log_audit(conn, user, "clientes", "create", "clientes", cid, None, {"nombre": v["nombre"], "cuit": v["cuit_dni"]}, get_client_ip(request))
        row = conn.execute("SELECT * FROM clientes WHERE id = ?", (cid,)).fetchone()
    return dict(row)


@router.put("/{cliente_id}")
def update_cliente(
    cliente_id: int,
    body: ClienteIn,
    request: Request,
    user: Dict = Depends(require_roles("admin", "encargado")),
    _csrf: Dict = Depends(require_csrf),
):
    v = _validate_cliente_body(body)
    now = now_iso()
    with atomic_tx() as conn:
        old = conn.execute("SELECT * FROM clientes WHERE id = ?", (cliente_id,)).fetchone()
        if not old:
            raise HTTPException(status_code=404, detail="Cliente no encontrado")
        if v["cuit_dni"] and v["cuit_dni"] not in ("0", "00000000"):
            dup_c = conn.execute("SELECT id, nombre FROM clientes WHERE cuit_dni = ? AND activo = 1 AND id != ?", (v["cuit_dni"], cliente_id)).fetchone()
            if dup_c:
                raise HTTPException(status_code=409, detail=f"El CUIT/DNI {v['cuit_dni']} ya pertenece a '{dup_c['nombre']}'.")
        conn.execute(
            """
            UPDATE clientes SET
                nombre=?, cuit_dni=?, condicion_iva=?, condicion_iva_id=?,
                domicilio=?, localidad=?, provincia=?, whatsapp=?, email=?,
                lista_default=?, limite_credito=?, dias_plazo=?, notas=?, activo=?, updated_at=?
            WHERE id=?
            """,
            (
                v["nombre"], v["cuit_dni"], v["condicion_iva"], v["condicion_iva_id"],
                v["domicilio"], v["localidad"], v["provincia"], v["whatsapp"], v["email"],
                v["lista_default"], v["limite_credito"], v["dias_plazo"], v["notas"], v["activo"], now, cliente_id,
            ),
        )
        log_audit(conn, user, "clientes", "update", "clientes", cliente_id, dict(old), {"nombre": v["nombre"], "limite": v["limite_credito"]}, get_client_ip(request))
        row = conn.execute("SELECT * FROM clientes WHERE id = ?", (cliente_id,)).fetchone()
    return dict(row)


def _resolve_cuenta_for_medio(conn, medio: str, requested_id: Optional[int]) -> Optional[int]:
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


@router.post("/cobranzas")
def registrar_cobranza(
    body: CobranzaIn,
    request: Request,
    user: Dict = Depends(require_user),
    _csrf: Dict = Depends(require_csrf),
):
    if not body.medios:
        raise HTTPException(status_code=400, detail="Ingresá al menos un medio de pago")
    obs = clean_text(body.observacion, field="Observación", max_len=300)
    now = now_iso()
    today = today_iso()

    parsed_medios = []
    total_pagado = ZERO
    for idx, m in enumerate(body.medios, start=1):
        med = clean_text(m.medio, field=f"Medio #{idx}", max_len=20, required=True).lower()
        if med not in ("efectivo", "transferencia", "mp", "debito", "credito", "cheque"):
            raise HTTPException(status_code=400, detail=f"Medio de cobranza inválido: {med}")
        monto_m = q2(parse_money(m.monto, field=f"Importe medio #{idx}", allow_zero=False))
        ref = clean_text(m.referencia, field="Referencia", max_len=120)
        ch_clean = None
        if med == "cheque":
            ch = m.cheque or {}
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
        total_pagado = q2(total_pagado + monto_m)
        parsed_medios.append({
            "medio": med,
            "monto": monto_m,
            "cuenta_tesoreria_id": m.cuenta_tesoreria_id,
            "referencia": ref,
            "cheque": ch_clean,
        })

    if total_pagado <= ZERO:
        raise HTTPException(status_code=400, detail="El total cobrado debe ser mayor a 0")

    with atomic_tx() as conn:
        cli = conn.execute("SELECT * FROM clientes WHERE id = ?", (body.cliente_id,)).fetchone()
        if not cli:
            raise HTTPException(status_code=404, detail="Cliente no encontrado")

        tasa = D(get_config_val(conn, "interes_mora_mensual", "6.00"))
        aging = _calc_aging_and_mora(conn, body.cliente_id, tasa)
        interes_mora = ZERO
        if body.interes_mora_manual not in (None, ""):
            interes_mora = q2(parse_money(body.interes_mora_manual, field="Interés por mora", allow_zero=True))
        elif body.incluir_interes_mora:
            interes_mora = q2(aging["interes_mora_sugerido"])

        caja_abierta = require_caja_abierta_hoy(conn)
        caja_id = caja_abierta["id"]

        nro_rec = f"REC-{next_number(conn, 'recibo'):06d}"
        cur = conn.execute(
            """
            INSERT INTO recibos_cobranza (nro_recibo, fecha, cliente_id, total, interes_mora, observacion, estado, usuario_id, caja_turno_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'emitido', ?, ?, ?)
            """,
            (nro_rec, now, body.cliente_id, str(total_pagado), str(interes_mora), obs, user["id"], caja_id, now),
        )
        recibo_id = cur.lastrowid

        saldo_actual = q2(cli["saldo_cc"])
        if interes_mora > ZERO:
            saldo_actual = q2(saldo_actual + interes_mora)
            conn.execute(
                """
                INSERT INTO cc_clientes (cliente_id, fecha, fecha_vto, tipo, comprobante_ref, recibo_id, debe, haber, saldo_acumulado, saldo_pendiente_cbte, observacion, created_at)
                VALUES (?, ?, ?, 'nd', ?, ?, ?, '0.00', ?, '0.00', 'Interés por mora', ?)
                """,
                (body.cliente_id, now, today, f"INT-{nro_rec}", recibo_id, str(interes_mora), str(saldo_actual), now),
            )

        nuevo_saldo = q2(saldo_actual - total_pagado)
        conn.execute(
            """
            INSERT INTO cc_clientes (cliente_id, fecha, fecha_vto, tipo, comprobante_ref, recibo_id, debe, haber, saldo_acumulado, saldo_pendiente_cbte, observacion, created_at)
            VALUES (?, ?, ?, 'recibo', ?, ?, '0.00', ?, ?, '0.00', ?, ?)
            """,
            (body.cliente_id, now, today, nro_rec, recibo_id, str(total_pagado), str(nuevo_saldo), obs, now),
        )
        conn.execute("UPDATE clientes SET saldo_cc = ?, updated_at = ? WHERE id = ?", (str(nuevo_saldo), now, body.cliente_id))

        disponible_imputar = q2(max(ZERO, total_pagado - interes_mora))
        if body.imputaciones:
            seen_cc_ids = set()
            total_imputado = ZERO
            imps_clean = []
            for imp in body.imputaciones:
                if imp.cc_cliente_id in seen_cc_ids:
                    raise HTTPException(status_code=400, detail="Imputación duplicada en el recibo.")
                seen_cc_ids.add(imp.cc_cliente_id)
                m_imp = q2(parse_money(imp.monto, field="Monto imputado", allow_zero=False))
                total_imputado = q2(total_imputado + m_imp)
                imps_clean.append((imp.cc_cliente_id, m_imp))
            if total_imputado > disponible_imputar + Decimal("0.01"):
                raise HTTPException(
                    status_code=400,
                    detail=f"El total imputado ({total_imputado}) supera el importe disponible ({disponible_imputar}).",
                )
            for cc_id, m_imp in imps_clean:
                cc_row = conn.execute(
                    "SELECT * FROM cc_clientes WHERE id = ? AND cliente_id = ?",
                    (cc_id, body.cliente_id),
                ).fetchone()
                if not cc_row:
                    raise HTTPException(status_code=400, detail=f"Comprobante de cuenta corriente #{cc_id} inválido.")
                pend = q2(cc_row["saldo_pendiente_cbte"])
                aplicar = min(m_imp, pend)
                if aplicar > ZERO:
                    conn.execute(
                        "UPDATE cc_clientes SET saldo_pendiente_cbte = ? WHERE id = ?",
                        (str(q2(pend - aplicar)), cc_row["id"]),
                    )
                    conn.execute(
                        "INSERT INTO recibo_imputaciones (recibo_id, cc_cliente_id, venta_id, monto_imputado) VALUES (?, ?, ?, ?)",
                        (recibo_id, cc_row["id"], cc_row["venta_id"], str(aplicar)),
                    )
        else:
            for p_row in aging["pendientes"]:
                if disponible_imputar <= ZERO:
                    break
                pend = q2(p_row["saldo_pendiente_cbte"])
                aplicar = min(disponible_imputar, pend)
                if aplicar > ZERO:
                    conn.execute(
                        "UPDATE cc_clientes SET saldo_pendiente_cbte = ? WHERE id = ?",
                        (str(q2(pend - aplicar)), p_row["id"]),
                    )
                    conn.execute(
                        "INSERT INTO recibo_imputaciones (recibo_id, cc_cliente_id, venta_id, monto_imputado) VALUES (?, ?, ?, ?)",
                        (recibo_id, p_row["id"], p_row["venta_id"], str(aplicar)),
                    )
                    disponible_imputar = q2(disponible_imputar - aplicar)

        medios_for_acc = []
        for pm in parsed_medios:
            monto_m = pm["monto"]
            medio_str = pm["medio"]
            cheque_id = None
            cuenta_id = _resolve_cuenta_for_medio(conn, medio_str, pm["cuenta_tesoreria_id"])

            if medio_str == "cheque":
                ch = pm["cheque"]
                c_cur = conn.execute(
                    """
                    INSERT INTO cheques (origen, banco, numero, cuit_librador, librador_nombre, importe, fecha_emision, fecha_cobro, estado, cliente_id, recibo_id, observaciones, created_at, updated_at)
                    VALUES ('terceros', ?, ?, ?, ?, ?, ?, ?, 'en_cartera', ?, ?, ?, ?, ?)
                    """,
                    (
                        ch["banco"], ch["numero"],
                        ch["cuit_librador"] or cli["cuit_dni"],
                        ch["librador_nombre"] or cli["nombre"],
                        str(monto_m), ch["fecha_emision"], ch["fecha_cobro"],
                        body.cliente_id, recibo_id, f"Recibo {nro_rec}", now, now,
                    ),
                )
                cheque_id = c_cur.lastrowid
                cuenta_id = None
            elif cuenta_id:
                cta = conn.execute("SELECT saldo FROM cuentas_tesoreria WHERE id = ? AND activo = 1", (cuenta_id,)).fetchone()
                if not cta:
                    raise HTTPException(status_code=400, detail="Cuenta de tesorería inválida o inactiva.")
                new_cta_saldo = q2(D(cta["saldo"]) + monto_m)
                conn.execute("UPDATE cuentas_tesoreria SET saldo = ? WHERE id = ?", (str(new_cta_saldo), cuenta_id))
                conn.execute(
                    """
                    INSERT INTO tesoreria_movimientos (cuenta_id, fecha, tipo, monto, saldo_posterior, concepto, referencia_tipo, referencia_id, usuario_id, created_at)
                    VALUES (?, ?, 'ingreso', ?, ?, ?, 'recibo', ?, ?, ?)
                    """,
                    (cuenta_id, now, str(monto_m), str(new_cta_saldo), f"Cobranza {nro_rec} - {cli['nombre']}", recibo_id, user["id"], now),
                )

            if medio_str == "efectivo" and caja_id:
                c_cur_row = conn.execute("SELECT total_cobranzas_ef FROM caja_turnos WHERE id = ?", (caja_id,)).fetchone()
                conn.execute(
                    "UPDATE caja_turnos SET total_cobranzas_ef = ? WHERE id = ?",
                    (str(q2(D(c_cur_row["total_cobranzas_ef"]) + monto_m)), caja_id),
                )
                conn.execute(
                    """
                    INSERT INTO caja_movimientos (caja_turno_id, tipo, medio, monto, concepto, referencia_tipo, referencia_id, usuario_id, created_at)
                    VALUES (?, 'cobranza', 'efectivo', ?, ?, 'recibo', ?, ?, ?)
                    """,
                    (caja_id, str(monto_m), f"Recibo {nro_rec} - {cli['nombre']}", recibo_id, user["id"], now),
                )

            conn.execute(
                """
                INSERT INTO recibo_medios (recibo_id, medio, monto, cuenta_tesoreria_id, cheque_id, referencia)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (recibo_id, medio_str, str(monto_m), cuenta_id, cheque_id, pm["referencia"]),
            )
            medios_for_acc.append({"medio": medio_str, "monto": str(monto_m)})

        rec_dict = dict(conn.execute("SELECT * FROM recibos_cobranza WHERE id = ?", (recibo_id,)).fetchone())
        asiento_cobranza(conn, rec_dict, medios_for_acc, user["id"])
        log_audit(conn, user, "clientes", "cobranza", "recibos_cobranza", recibo_id, None, {"nro": nro_rec, "total": str(total_pagado)}, get_client_ip(request))

    return {"ok": True, "recibo": rec_dict, "nuevo_saldo_cc": str(nuevo_saldo)}


@router.get("/recibos/{recibo_id}/pdf")
def recibo_pdf(recibo_id: int, user: Dict = Depends(require_user)):
    with get_db() as conn:
        rec = conn.execute("SELECT * FROM recibos_cobranza WHERE id = ?", (recibo_id,)).fetchone()
        if not rec:
            raise HTTPException(status_code=404, detail="Recibo no encontrado")
        cli = conn.execute("SELECT * FROM clientes WHERE id = ?", (rec["cliente_id"],)).fetchone()
        imps = [
            dict(r)
            for r in conn.execute(
                """
                SELECT ri.*, cc.comprobante_ref
                FROM recibo_imputaciones ri
                LEFT JOIN cc_clientes cc ON cc.id = ri.cc_cliente_id
                WHERE ri.recibo_id = ?
                """,
                (recibo_id,),
            ).fetchall()
        ]
        medios = [dict(r) for r in conn.execute("SELECT * FROM recibo_medios WHERE recibo_id = ?", (recibo_id,)).fetchall()]
        cfg = get_config_map(conn)
    pdf_bytes = generate_recibo_pdf(dict(rec), dict(cli), imps, medios, cfg)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{rec["nro_recibo"]}.pdf"'},
    )


@router.get("/{cliente_id}/resumen.csv")
def cliente_resumen_csv(cliente_id: int, user: Dict = Depends(require_user)):
    with get_db() as conn:
        cli = conn.execute("SELECT * FROM clientes WHERE id = ?", (cliente_id,)).fetchone()
        if not cli:
            raise HTTPException(status_code=404, detail="Cliente no encontrado")
        movs = conn.execute(
            "SELECT fecha, fecha_vto, tipo, comprobante_ref, debe, haber, saldo_acumulado, saldo_pendiente_cbte, observacion FROM cc_clientes WHERE cliente_id = ? ORDER BY id ASC",
            (cliente_id,),
        ).fetchall()
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Cliente", sanitize_csv_cell(cli["nombre"]), "CUIT/DNI", sanitize_csv_cell(cli["cuit_dni"]), "Saldo Actual", cli["saldo_cc"]])
    w.writerow([])
    w.writerow(["Fecha", "Vencimiento", "Tipo", "Comprobante", "Debe", "Haber", "Saldo Acumulado", "Pendiente Cbte", "Observacion"])
    for m in movs:
        w.writerow([
            sanitize_csv_cell(m["fecha"]),
            sanitize_csv_cell(m["fecha_vto"]),
            sanitize_csv_cell(m["tipo"]),
            sanitize_csv_cell(m["comprobante_ref"]),
            m["debe"],
            m["haber"],
            m["saldo_acumulado"],
            m["saldo_pendiente_cbte"],
            sanitize_csv_cell(m["observacion"]),
        ])
    return Response(
        content=out.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="cta_cte_{cliente_id}.csv"'},
    )
