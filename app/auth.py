import json
import secrets
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

import bcrypt
from fastapi import Depends, HTTPException, Request, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import COOKIE_SECURE, SECRET_KEY, SESSION_COOKIE_NAME, SESSION_MAX_AGE
from app.db import get_config_val, get_db, now_iso

_serializer = URLSafeTimedSerializer(SECRET_KEY, salt="ferreteria-erp-session")

# Sliding-window rate limiter for /login
_LOGIN_ATTEMPTS: Dict[str, List[float]] = defaultdict(list)
RATE_LIMIT_MAX = 6
RATE_LIMIT_WINDOW_SEC = 300  # 5 minutes

# Track last activity per session id (jti) for configurable idle timeout
_SESSION_LAST_SEEN: Dict[str, float] = {}


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:
        return False


def get_client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    if request.client:
        return request.client.host
    return "unknown"


def check_login_rate_limit(ip: str) -> Tuple[bool, int]:
    now = time.time()
    recent = [t for t in _LOGIN_ATTEMPTS[ip] if now - t < RATE_LIMIT_WINDOW_SEC]
    _LOGIN_ATTEMPTS[ip] = recent
    if len(recent) >= RATE_LIMIT_MAX:
        retry_after = int(RATE_LIMIT_WINDOW_SEC - (now - recent[0])) + 1
        return False, max(retry_after, 1)
    return True, 0


def record_login_failure(ip: str) -> None:
    _LOGIN_ATTEMPTS[ip].append(time.time())


def clear_login_failures(ip: str) -> None:
    _LOGIN_ATTEMPTS.pop(ip, None)


def create_session_token(
    user_id: int,
    username: str,
    rol: str,
    nombre: str,
    token_version: int = 1,
) -> Tuple[str, str]:
    csrf = secrets.token_hex(24)
    jti = secrets.token_hex(12)
    now_ts = time.time()
    payload = {
        "uid": user_id,
        "u": username,
        "r": rol,
        "n": nombre,
        "csrf": csrf,
        "tv": int(token_version or 1),
        "jti": jti,
        "iat": int(now_ts),
    }
    _SESSION_LAST_SEEN[jti] = now_ts
    # Prevent unbounded dict growth
    if len(_SESSION_LAST_SEEN) > 500:
        cutoff = now_ts - SESSION_MAX_AGE
        for k in [k for k, v in _SESSION_LAST_SEEN.items() if v < cutoff]:
            _SESSION_LAST_SEEN.pop(k, None)
    token = _serializer.dumps(payload)
    return token, csrf


def decode_session_token(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    try:
        data = _serializer.loads(token, max_age=SESSION_MAX_AGE)
        if not isinstance(data, dict) or "uid" not in data:
            return None
        return data
    except (BadSignature, SignatureExpired):
        return None


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=COOKIE_SECURE,
        max_age=SESSION_MAX_AGE,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")


def get_current_user_optional(request: Request) -> Optional[Dict[str, Any]]:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    data = decode_session_token(token)
    if not data:
        return None

    with get_db() as conn:
        row = conn.execute(
            "SELECT id, username, nombre, email, rol, activo, token_version FROM usuarios WHERE id = ?",
            (data["uid"],),
        ).fetchone()
        idle_min_str = get_config_val(conn, "session_idle_minutes", "60")

    if not row or not row["activo"]:
        return None

    # Enforce token_version (invalidates all sessions immediately on password change!)
    db_tv = int(row["token_version"] or 1)
    tok_tv = int(data.get("tv", 1))
    if tok_tv != db_tv:
        return None

    # Enforce configurable inactivity timeout
    try:
        idle_min = int(idle_min_str)
    except ValueError:
        idle_min = 60
    if idle_min > 0:
        now_ts = time.time()
        jti = data.get("jti", "")
        last_seen = _SESSION_LAST_SEEN.get(jti, float(data.get("iat", now_ts)))
        if (now_ts - last_seen) > (idle_min * 60):
            _SESSION_LAST_SEEN.pop(jti, None)
            return None
        if jti:
            _SESSION_LAST_SEEN[jti] = now_ts

    return {
        "id": row["id"],
        "username": row["username"],
        "nombre": row["nombre"],
        "email": row["email"],
        "rol": row["rol"],
        "csrf": data.get("csrf", ""),
        "token_version": db_tv,
    }


def require_user(request: Request) -> Dict[str, Any]:
    user = get_current_user_optional(request)
    if not user:
        raise HTTPException(status_code=401, detail="Sesión requerida o expirada")
    return user


def require_roles(*allowed_roles: str):
    def _dep(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
        if user["rol"] not in allowed_roles:
            raise HTTPException(
                status_code=403,
                detail=f"Permiso denegado. Se requiere rol: {', '.join(allowed_roles)}",
            )
        return user
    return _dep


def verify_csrf_header(request: Request, user: Dict[str, Any]) -> None:
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        header_token = request.headers.get("x-csrf-token", "")
        expected = user.get("csrf", "")
        if not expected or not header_token or not secrets.compare_digest(header_token, expected):
            raise HTTPException(status_code=403, detail="Token CSRF inválido o ausente")


def require_csrf(request: Request, user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    verify_csrf_header(request, user)
    return user


def log_session_event(
    conn,
    usuario_id: Optional[int],
    username: str,
    ip: str,
    user_agent: str,
    evento: str,
    detalle: str = "",
) -> None:
    conn.execute(
        """
        INSERT INTO sesiones_log (usuario_id, username, ip, user_agent, evento, detalle, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (usuario_id, username, ip, (user_agent or "")[:200], evento, detalle[:300], now_iso()),
    )


def log_audit(
    conn,
    user: Optional[Dict[str, Any]],
    modulo: str,
    accion: str,
    entidad: str,
    entidad_id: Any = "",
    antes: Any = None,
    despues: Any = None,
    ip: str = "",
) -> None:
    uid = user["id"] if user else None
    uname = user["username"] if user else "sistema"
    a_json = json.dumps(antes, default=str, ensure_ascii=False) if antes is not None else ""
    d_json = json.dumps(despues, default=str, ensure_ascii=False) if despues is not None else ""
    conn.execute(
        """
        INSERT INTO auditoria (usuario_id, username, modulo, accion, entidad, entidad_id, antes_json, despues_json, ip, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (uid, uname, modulo, accion, entidad, str(entidad_id), a_json, d_json, ip, now_iso()),
    )
