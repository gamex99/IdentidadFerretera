from typing import Dict
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app.auth import (
    check_login_rate_limit,
    clear_login_failures,
    clear_session_cookie,
    create_session_token,
    get_client_ip,
    hash_password,
    log_audit,
    log_session_event,
    record_login_failure,
    require_csrf,
    require_user,
    revoke_session_jti,
    set_session_cookie,
    verify_password,
)
from app.db import atomic_tx, get_db, now_iso

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginIn(BaseModel):
    username: str
    password: str


class ChangePassIn(BaseModel):
    current_password: str
    new_password: str


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response):
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    uname = body.username.strip()
    ok, retry_after = check_login_rate_limit(ip, uname)
    if not ok:
        with get_db() as conn:
            log_session_event(conn, None, uname, ip, ua, "rate_limit", f"Retry in {retry_after}s")
        raise HTTPException(
            status_code=429,
            detail=f"Demasiados intentos fallidos. Reintentá en {retry_after} segundos.",
            headers={"Retry-After": str(retry_after)},
        )

    with get_db() as conn:
        user = conn.execute(
            "SELECT id, username, nombre, email, password_hash, rol, activo, token_version FROM usuarios WHERE username = ?",
            (uname,),
        ).fetchone()
        if not user or not user["activo"] or not verify_password(body.password, user["password_hash"]):
            record_login_failure(ip, uname)
            log_session_event(conn, user["id"] if user else None, uname, ip, ua, "login_fail", "Credenciales inválidas")
            raise HTTPException(status_code=401, detail="Usuario o contraseña incorrectos")

        clear_login_failures(ip, uname)
        token, csrf = create_session_token(
            user["id"], user["username"], user["rol"], user["nombre"], int(user["token_version"] or 1)
        )
        log_session_event(conn, user["id"], user["username"], ip, ua, "login_ok", f"Rol: {user['rol']}")

    set_session_cookie(response, token)
    return {
        "ok": True,
        "csrf_token": csrf,
        "user": {
            "id": user["id"],
            "username": user["username"],
            "nombre": user["nombre"],
            "rol": user["rol"],
        },
    }


@router.post("/switch-user")
def switch_user(body: LoginIn, request: Request, response: Response, current: Dict = Depends(require_csrf)):
    """Fast cashier switch in POS without losing current cart state."""
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    uname = body.username.strip()
    ok, retry_after = check_login_rate_limit(ip, uname)
    if not ok:
        raise HTTPException(status_code=429, detail=f"Demasiados intentos fallidos. Reintentá en {retry_after}s.")

    with get_db() as conn:
        user = conn.execute(
            "SELECT id, username, nombre, email, password_hash, rol, activo, token_version FROM usuarios WHERE username = ?",
            (uname,),
        ).fetchone()
        if not user or not user["activo"] or not verify_password(body.password, user["password_hash"]):
            record_login_failure(ip, uname)
            log_session_event(conn, user["id"] if user else None, uname, ip, ua, "switch_fail", f"Desde {current['username']}")
            raise HTTPException(status_code=401, detail="Credenciales incorrectas para cambio de cajero.")

        clear_login_failures(ip, uname)
        token, csrf = create_session_token(
            user["id"], user["username"], user["rol"], user["nombre"], int(user["token_version"] or 1)
        )
        log_session_event(conn, user["id"], user["username"], ip, ua, "switch_ok", f"Cambio desde {current['username']}")

    set_session_cookie(response, token)
    return {
        "ok": True,
        "csrf_token": csrf,
        "user": {
            "id": user["id"],
            "username": user["username"],
            "nombre": user["nombre"],
            "rol": user["rol"],
        },
    }


@router.get("/active-users")
def active_users_list(user: Dict = Depends(require_user)):
    """Lists active usernames/names for fast POS cashier switcher dropdown."""
    with get_db() as conn:
        rows = conn.execute("SELECT id, username, nombre, rol FROM usuarios WHERE activo = 1 ORDER BY nombre ASC").fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/logout")
def logout(request: Request, response: Response, user: Dict = Depends(require_csrf)):
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    revoke_session_jti(user.get("jti", ""))
    with get_db() as conn:
        log_session_event(conn, user["id"], user["username"], ip, ua, "logout", "")
    clear_session_cookie(response)
    return {"ok": True}


@router.get("/me")
def me(user: Dict = Depends(require_user)):
    return {
        "id": user["id"],
        "username": user["username"],
        "nombre": user["nombre"],
        "email": user["email"],
        "rol": user["rol"],
        "csrf_token": user["csrf"],
    }


@router.post("/change-password")
def change_password(body: ChangePassIn, request: Request, response: Response, user: Dict = Depends(require_csrf)):
    if len(body.new_password) < 6 or len(body.new_password.encode("utf-8")) > 72:
        raise HTTPException(status_code=400, detail="La nueva contraseña debe tener entre 6 y 72 caracteres")
    with atomic_tx() as conn:
        row = conn.execute("SELECT password_hash, token_version FROM usuarios WHERE id = ?", (user["id"],)).fetchone()
        if not row or not verify_password(body.current_password, row["password_hash"]):
            raise HTTPException(status_code=400, detail="Contraseña actual incorrecta")
        new_hash = hash_password(body.new_password)
        new_tv = int(row["token_version"] or 1) + 1
        conn.execute(
            "UPDATE usuarios SET password_hash = ?, token_version = ?, updated_at = ? WHERE id = ?",
            (new_hash, new_tv, now_iso(), user["id"]),
        )
        log_audit(conn, user, "auth", "change_password", "usuarios", user["id"], None, {"sessions_revoked": True}, get_client_ip(request))
    # Clear current cookie too so user re-authenticates cleanly (all sessions revoked!)
    clear_session_cookie(response)
    return {"ok": True, "sessions_revoked": True}
