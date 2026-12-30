import json
import os
import secrets
import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel

from app.arca_adapter import get_arca_status, get_ta_cache_info, wsfe_dummy
from app.auth import clear_auth_caches, get_client_ip, hash_password, log_audit, require_csrf, require_roles
from app.config import ALLOWED_IMAGE_EXTS, ALLOWED_IMAGE_MIMES, ARCA_PROD, BACKUPS_DIR, DB_PATH, MAX_UPLOAD_BYTES, PROD, UPLOADS_DIR
from app.db import atomic_tx, bump_db_version, get_config_map, get_db, init_db, now_iso, set_config_val
from app.money import ZERO, q2
from app.ocr_service import validate_and_reencode_image
from app.telegram_notify import send_telegram
from app.validators import (
    VALID_COND_IVA,
    clean_text,
    parse_money,
    parse_percent,
    read_upload_limited,
    validate_code,
    validate_cuit_mod11,
    validate_email,
    validate_iso_date,
    validate_phone,
)

router = APIRouter(prefix="/api/admin", tags=["admin"])


class UserCreateIn(BaseModel):
    username: str
    nombre: str
    email: str = ""
    password: str
    rol: str = "cajero"
    activo: int = 1


class UserUpdateIn(BaseModel):
    nombre: str
    email: str = ""
    rol: str
    activo: int = 1
    password: Optional[str] = None


@router.get("/config")
def get_admin_config(user: Dict = Depends(require_roles("admin"))):
    with get_db() as conn:
        cfg = get_config_map(conn)
    return {"config": cfg, "arca_status": get_arca_status(cfg)}


@router.put("/config")
def update_admin_config(
    payload: Dict[str, Any],
    request: Request,
    user: Dict = Depends(require_roles("admin")),
    _csrf: Dict = Depends(require_csrf),
):
    allowed_keys = {
        "razon_social", "nombre_fantasia", "cuit", "ingresos_brutos", "inicio_actividades",
        "condicion_iva_emisor", "domicilio_comercial", "localidad", "telefono", "email",
        "pto_vta", "cotizacion_usd", "recargos_medios_pago", "interes_mora_mensual",
        "telegram_alerts", "contabilidad_activa", "arca_modo", "stock_negativo_permitido",
        "pie_comprobante", "session_idle_minutes", "pdf_duplicado", "ocr_provider",
        "cajero_edita_precio_servicio",
    }
    validated: Dict[str, str] = {}
    for k, v in payload.items():
        if k not in allowed_keys:
            continue
        if k == "cuit":
            validated[k] = validate_cuit_mod11(v, field="CUIT del emisor", required=False)
        elif k == "email":
            validated[k] = validate_email(v, field="Email", required=False)
        elif k == "telefono":
            validated[k] = validate_phone(v, field="Teléfono", required=False)
        elif k == "condicion_iva_emisor":
            val = clean_text(v, max_len=5).upper()
            if val not in VALID_COND_IVA:
                raise HTTPException(status_code=400, detail="Condición IVA del emisor inválida.")
            validated[k] = val
        elif k == "pto_vta":
            try:
                pv = int(str(v).strip())
            except ValueError:
                raise HTTPException(status_code=400, detail="Punto de venta debe ser un número entero.")
            if pv < 1 or pv > 99999:
                raise HTTPException(status_code=400, detail="Punto de venta debe estar entre 1 y 99999.")
            validated[k] = str(pv)
        elif k == "cotizacion_usd":
            validated[k] = str(q2(parse_money(v, field="Cotización USD", allow_zero=False)))
        elif k == "interes_mora_mensual":
            validated[k] = str(q2(parse_percent(v, field="Interés mora mensual (%)", min_val=ZERO, max_val=Decimal("100"))))
        elif k == "recargos_medios_pago":
            rec_obj = v
            if isinstance(rec_obj, str):
                try:
                    rec_obj = json.loads(rec_obj)
                except Exception:
                    raise HTTPException(status_code=400, detail="Formato JSON inválido en recargos.")
            if not isinstance(rec_obj, dict):
                raise HTTPException(status_code=400, detail="Recargos debe ser un objeto.")
            clean_rec = {}
            for mk, mv in rec_obj.items():
                clean_rec[clean_text(mk, max_len=25)] = float(
                    q2(parse_percent(mv, field=f"Recargo {mk} (%)", min_val=ZERO, max_val=Decimal("100")))
                )
            validated[k] = json.dumps(clean_rec)
        elif k == "arca_modo":
            val = clean_text(v, max_len=20).lower()
            if val == "produccion" and not (PROD and ARCA_PROD):
                raise HTTPException(
                    status_code=400,
                    detail="El modo producción ARCA está bloqueado mientras PROD=False. Usá interno, mock u homologacion.",
                )
            if val not in ("interno", "mock", "homologacion"):
                raise HTTPException(status_code=400, detail="Modo ARCA inválido (interno, mock u homologacion).")
            validated[k] = val
        elif k == "ocr_provider":
            val = clean_text(v, max_len=20).lower()
            validated[k] = val if val in ("local", "openai", "openrouter", "gemini") else "local"
        elif k == "session_idle_minutes":
            try:
                mins = int(str(v).strip())
            except ValueError:
                raise HTTPException(status_code=400, detail="Minutos de inactividad debe ser entero.")
            if mins < 0 or mins > 1440:
                raise HTTPException(status_code=400, detail="Minutos de inactividad debe estar entre 0 y 1440.")
            validated[k] = str(mins)
        elif k in ("telegram_alerts", "contabilidad_activa", "stock_negativo_permitido", "pdf_duplicado", "cajero_edita_precio_servicio"):
            validated[k] = "1" if str(v) in ("1", "true", "True") else "0"
        else:
            validated[k] = clean_text(v, field=k, max_len=300)

    with atomic_tx() as conn:
        old_cfg = get_config_map(conn)
        for k, val in validated.items():
            set_config_val(conn, k, val)
        log_audit(conn, user, "admin", "update_config", "configuracion", "global", old_cfg, validated, get_client_ip(request))
        new_cfg = get_config_map(conn)
    return {"ok": True, "config": new_cfg, "arca_status": get_arca_status(new_cfg)}


@router.post("/logo")
async def upload_logo(
    request: Request,
    file: UploadFile = File(...),
    user: Dict = Depends(require_roles("admin")),
    _csrf: Dict = Depends(require_csrf),
):
    content = await read_upload_limited(file, MAX_UPLOAD_BYTES, label="Logo")
    clean_bytes, clean_ext = validate_and_reencode_image(
        file.filename or "",
        file.content_type or "",
        content,
        max_bytes=MAX_UPLOAD_BYTES,
        max_side=1200,
    )
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    fname = f"logo_{secrets.token_hex(8)}{clean_ext}"
    dest = UPLOADS_DIR / fname
    dest.write_bytes(clean_bytes)
    try:
        os.chmod(str(dest), 0o600)
    except Exception:
        pass
    url = f"/uploads/{fname}"
    with atomic_tx() as conn:
        set_config_val(conn, "logo_url", url)
        log_audit(conn, user, "admin", "upload_logo", "configuracion", "logo_url", None, {"logo_url": url}, get_client_ip(request))
    return {"ok": True, "logo_url": url}


@router.get("/usuarios")
def list_usuarios(user: Dict = Depends(require_roles("admin"))):
    with get_db() as conn:
        rows = conn.execute("SELECT id, username, nombre, email, rol, activo, created_at, updated_at FROM usuarios ORDER BY id ASC").fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/usuarios")
def create_usuario(
    body: UserCreateIn,
    request: Request,
    user: Dict = Depends(require_roles("admin")),
    _csrf: Dict = Depends(require_csrf),
):
    if body.rol not in ("admin", "encargado", "cajero"):
        raise HTTPException(status_code=400, detail="Rol inválido.")
    if len(body.password or "") < 6 or len((body.password or "").encode("utf-8")) > 72:
        raise HTTPException(status_code=400, detail="Contraseña debe tener entre 6 y 72 caracteres.")
    uname = validate_code(body.username, field="Usuario", required=True).lower()
    nombre = clean_text(body.nombre, field="Nombre completo", max_len=120, required=True)
    email = validate_email(body.email, field="Email", required=False)
    now = now_iso()
    with atomic_tx() as conn:
        ex = conn.execute("SELECT id FROM usuarios WHERE LOWER(username) = LOWER(?)", (uname,)).fetchone()
        if ex:
            raise HTTPException(status_code=409, detail="El nombre de usuario ya existe.")
        pw_hash = hash_password(body.password)
        cur = conn.execute(
            """
            INSERT INTO usuarios (username, nombre, email, password_hash, rol, activo, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (uname, nombre, email, pw_hash, body.rol, 1 if body.activo else 0, now, now),
        )
        uid = cur.lastrowid
        log_audit(conn, user, "admin", "create_usuario", "usuarios", uid, None, {"username": uname, "rol": body.rol}, get_client_ip(request))
        row = conn.execute("SELECT id, username, nombre, email, rol, activo, created_at FROM usuarios WHERE id = ?", (uid,)).fetchone()
    return dict(row)


@router.put("/usuarios/{uid}")
def update_usuario(
    uid: int,
    body: UserUpdateIn,
    request: Request,
    user: Dict = Depends(require_roles("admin")),
    _csrf: Dict = Depends(require_csrf),
):
    if body.rol not in ("admin", "encargado", "cajero"):
        raise HTTPException(status_code=400, detail="Rol inválido.")
    nombre = clean_text(body.nombre, field="Nombre completo", max_len=120, required=True)
    email = validate_email(body.email, field="Email", required=False)
    now = now_iso()
    with atomic_tx() as conn:
        old = conn.execute("SELECT id, username, nombre, rol, activo FROM usuarios WHERE id = ?", (uid,)).fetchone()
        if not old:
            raise HTTPException(status_code=404, detail="Usuario no encontrado.")
        if uid == user["id"] and not body.activo:
            raise HTTPException(status_code=400, detail="No podés desactivar tu propio usuario.")
        if old["rol"] == "admin" and (body.rol != "admin" or not body.activo):
            admins_left = conn.execute(
                "SELECT COUNT(*) AS c FROM usuarios WHERE rol = 'admin' AND activo = 1 AND id != ?",
                (uid,),
            ).fetchone()["c"]
            if admins_left < 1:
                raise HTTPException(status_code=400, detail="Debe permanecer al menos un administrador activo.")
        if body.password:
            if len(body.password) < 6 or len(body.password.encode("utf-8")) > 72:
                raise HTTPException(status_code=400, detail="Contraseña debe tener entre 6 y 72 caracteres.")
            conn.execute(
                "UPDATE usuarios SET nombre=?, email=?, rol=?, activo=?, password_hash=?, token_version = token_version + 1, updated_at=? WHERE id=?",
                (nombre, email, body.rol, 1 if body.activo else 0, hash_password(body.password), now, uid),
            )
        else:
            conn.execute(
                "UPDATE usuarios SET nombre=?, email=?, rol=?, activo=?, updated_at=? WHERE id=?",
                (nombre, email, body.rol, 1 if body.activo else 0, now, uid),
            )
        log_audit(conn, user, "admin", "update_usuario", "usuarios", uid, dict(old), {"rol": body.rol, "activo": body.activo}, get_client_ip(request))
    return {"ok": True}


@router.get("/auditoria")
def get_auditoria(
    modulo: str = "",
    usuario: str = "",
    desde: str = "",
    limit: int = Query(100, ge=1, le=500),
    user: Dict = Depends(require_roles("admin")),
):
    where = ["1=1"]
    params: List[Any] = []
    if modulo:
        where.append("modulo = ?")
        params.append(clean_text(modulo, max_len=40))
    if usuario:
        where.append("username LIKE ?")
        params.append(f"%{clean_text(usuario, max_len=60)}%")
    if desde:
        where.append("substr(created_at,1,10) >= ?")
        params.append(validate_iso_date(desde, field="Fecha desde"))
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT * FROM auditoria WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",
            params + [limit],
        ).fetchall()
        sesiones = conn.execute("SELECT * FROM sesiones_log ORDER BY id DESC LIMIT 50").fetchall()
        arca_logs = conn.execute("SELECT * FROM arca_log ORDER BY id DESC LIMIT 50").fetchall()
    return {
        "auditoria": [dict(r) for r in rows],
        "sesiones": [dict(r) for r in sesiones],
        "arca_log": [dict(r) for r in arca_logs],
    }


@router.post("/backup")
def download_backup(
    request: Request,
    user: Dict = Depends(require_roles("admin")),
    _csrf: Dict = Depends(require_csrf),
):
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = BACKUPS_DIR / f"ferreteria_manual_{ts}_{secrets.token_hex(4)}.db"
    src_conn = sqlite3.connect(str(DB_PATH))
    dst_conn = sqlite3.connect(str(dest))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    try:
        os.chmod(str(dest), 0o600)
    except Exception:
        pass
    data = dest.read_bytes()
    with get_db() as conn:
        log_audit(conn, user, "admin", "backup_manual", "database", dest.name, None, {"bytes": len(data)}, get_client_ip(request))
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{dest.name}"'},
    )


@router.post("/restore")
async def restore_backup(
    request: Request,
    file: UploadFile = File(...),
    user: Dict = Depends(require_roles("admin")),
    _csrf: Dict = Depends(require_csrf),
):
    content = await read_upload_limited(file, 50 * 1024 * 1024, label="Backup")
    if len(content) < 100 or not content.startswith(b"SQLite format 3\x00"):
        raise HTTPException(status_code=400, detail="El archivo no es una base de datos SQLite válida.")

    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    tmp_path = BACKUPS_DIR / f"restore_candidate_{ts}_{secrets.token_hex(4)}.db"
    tmp_path.write_bytes(content)
    try:
        os.chmod(str(tmp_path), 0o600)
    except Exception:
        pass

    required_tables = {"usuarios", "configuracion", "productos", "clientes", "ventas"}
    try:
        chk = sqlite3.connect(str(tmp_path))
        try:
            res = chk.execute("PRAGMA integrity_check").fetchone()
            tables = {
                r[0]
                for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            triggers = chk.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        finally:
            chk.close()
        if not res or res[0] != "ok" or not required_tables.issubset(tables) or triggers:
            tmp_path.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="Backup corrupto, con triggers no permitidos o sin esquema válido de IdentidadFerretera.")
    except HTTPException:
        raise
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Error validando el archivo de backup SQLite.")

    safety = BACKUPS_DIR / f"pre_restore_safety_{ts}_{secrets.token_hex(4)}.db"
    src_c = sqlite3.connect(str(DB_PATH))
    saf_c = sqlite3.connect(str(safety))
    try:
        src_c.backup(saf_c)
    finally:
        saf_c.close()
        src_c.close()
    try:
        os.chmod(str(safety), 0o600)
    except Exception:
        pass

    cand_c = sqlite3.connect(str(tmp_path))
    live_c = sqlite3.connect(str(DB_PATH))
    try:
        cand_c.backup(live_c)
    finally:
        live_c.close()
        cand_c.close()
    tmp_path.unlink(missing_ok=True)

    init_db()
    clear_auth_caches()
    bump_db_version()

    with get_db() as conn:
        log_audit(conn, user, "admin", "restore_backup", "database", file.filename or "upload", None, {"safety": safety.name}, get_client_ip(request))
    return {"ok": True, "safety_backup": safety.name}


@router.post("/arca-test")
def test_arca_connection(
    user: Dict = Depends(require_roles("admin")),
    _csrf: Dict = Depends(require_csrf),
):
    with get_db() as conn:
        cfg = get_config_map(conn)
    try:
        dummy = wsfe_dummy()
    except Exception:
        raise HTTPException(status_code=502, detail="No se pudo conectar con ARCA Homologación (FEDummy).")
    ta_info = get_ta_cache_info("wsfe", "homo")
    return {
        "ok": True,
        "dummy": dummy,
        "ta": ta_info,
        "arca_status": get_arca_status(cfg),
    }


@router.post("/telegram-test")
def test_telegram(
    user: Dict = Depends(require_roles("admin")),
    _csrf: Dict = Depends(require_csrf),
):
    ok, detail = send_telegram("Prueba de alerta desde IdentidadFerretera (Admin).")
    if not ok:
        raise HTTPException(status_code=400, detail=f"No se pudo enviar alerta: {detail}")
    return {"ok": True, "detail": detail}
