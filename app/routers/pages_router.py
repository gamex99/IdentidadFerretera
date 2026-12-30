from pathlib import Path
from typing import Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.auth import get_current_user_optional
from app.config import ALLOWED_IMAGE_EXTS, APP_DIR, UPLOADS_DIR
from app.db import get_config_map, get_db

templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
router = APIRouter(tags=["pages"])


def _base_ctx(request: Request, user: Optional[Dict], active_page: str, title: str) -> Dict:
    with get_db() as conn:
        cfg = get_config_map(conn)
    return {
        "request": request,
        "user": user,
        "active_page": active_page,
        "page_title": title,
        "brand_name": cfg.get("nombre_fantasia") or "IdentidadFerretera",
        "razon_social": cfg.get("razon_social") or "",
        "logo_url": cfg.get("logo_url") or "",
        "arca_modo": cfg.get("arca_modo") or "interno",
        "contabilidad_activa": cfg.get("contabilidad_activa") == "1",
        "cotizacion_usd": cfg.get("cotizacion_usd") or "1200.00",
        "csrf_token": user.get("csrf", "") if user else "",
    }


def _guard(request: Request, allowed_roles=None):
    user = get_current_user_optional(request)
    if not user:
        return None, RedirectResponse(url="/login", status_code=302)
    if allowed_roles and user["rol"] not in allowed_roles:
        return None, RedirectResponse(url="/pos", status_code=302)
    return user, None


@router.get("/login", response_class=HTMLResponse)
def page_login(request: Request):
    user = get_current_user_optional(request)
    if user:
        return RedirectResponse(url="/pos" if user["rol"] == "cajero" else "/dashboard", status_code=302)
    return templates.TemplateResponse("login.html", _base_ctx(request, None, "login", "Iniciar Sesión"))


@router.get("/", response_class=HTMLResponse)
def page_root(request: Request):
    user = get_current_user_optional(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    return RedirectResponse(url="/pos" if user["rol"] == "cajero" else "/dashboard", status_code=302)


@router.get("/dashboard", response_class=HTMLResponse)
def page_dashboard(request: Request):
    user, redir = _guard(request)
    if redir:
        return redir
    return templates.TemplateResponse("dashboard.html", _base_ctx(request, user, "dashboard", "Dashboard Ejecutivo"))


@router.get("/pos", response_class=HTMLResponse)
def page_pos(request: Request):
    user, redir = _guard(request)
    if redir:
        return redir
    return templates.TemplateResponse("pos.html", _base_ctx(request, user, "pos", "Mostrador / POS"))


@router.get("/pos-movil", response_class=HTMLResponse)
def page_pos_movil(request: Request):
    user, redir = _guard(request)
    if redir:
        return redir
    return templates.TemplateResponse("pos_movil.html", _base_ctx(request, user, "pos-movil", "Mostrador Móvil"))


@router.get("/inventario", response_class=HTMLResponse)
def page_inventario(request: Request):
    user, redir = _guard(request)
    if redir:
        return redir
    return templates.TemplateResponse("inventario.html", _base_ctx(request, user, "inventario", "Toma de Inventario Físico"))


@router.get("/compras/escanear", response_class=HTMLResponse)
def page_compras_escanear(request: Request):
    user, redir = _guard(request, ("admin", "encargado"))
    if redir:
        return redir
    return templates.TemplateResponse("compras_escanear.html", _base_ctx(request, user, "compras-escanear", "Escanear Factura de Proveedor"))


@router.get("/productos", response_class=HTMLResponse)
def page_productos(request: Request):
    user, redir = _guard(request)
    if redir:
        return redir
    return templates.TemplateResponse("productos.html", _base_ctx(request, user, "productos", "Productos & Stock"))


@router.get("/clientes", response_class=HTMLResponse)
def page_clientes(request: Request):
    user, redir = _guard(request)
    if redir:
        return redir
    return templates.TemplateResponse("clientes.html", _base_ctx(request, user, "clientes", "Clientes & Cuentas Corrientes"))


@router.get("/compras", response_class=HTMLResponse)
def page_compras(request: Request):
    user, redir = _guard(request, ("admin", "encargado"))
    if redir:
        return redir
    return templates.TemplateResponse("compras.html", _base_ctx(request, user, "compras", "Proveedores & Compras"))


@router.get("/tesoreria", response_class=HTMLResponse)
def page_tesoreria(request: Request):
    user, redir = _guard(request, ("admin", "encargado"))
    if redir:
        return redir
    return templates.TemplateResponse("tesoreria.html", _base_ctx(request, user, "tesoreria", "Tesorería & Cheques"))


@router.get("/documentos", response_class=HTMLResponse)
def page_documentos(request: Request):
    user, redir = _guard(request)
    if redir:
        return redir
    return templates.TemplateResponse("documentos.html", _base_ctx(request, user, "documentos", "Presupuestos, Remitos y Comprobantes"))


@router.get("/reportes", response_class=HTMLResponse)
def page_reportes(request: Request):
    user, redir = _guard(request, ("admin", "encargado"))
    if redir:
        return redir
    return templates.TemplateResponse("reportes.html", _base_ctx(request, user, "reportes", "Reportes, Libros IVA & Contabilidad"))


@router.get("/admin", response_class=HTMLResponse)
def page_admin(request: Request):
    user, redir = _guard(request, ("admin",))
    if redir:
        return redir
    return templates.TemplateResponse("admin.html", _base_ctx(request, user, "admin", "Administración & Configuración"))


@router.get("/uploads/{filename}")
def serve_upload(filename: str, request: Request):
    """Serve validated image uploads only (logos public for login; product images require auth)."""
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Archivo inválido")
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        raise HTTPException(status_code=403, detail="Tipo de archivo no permitido")
    if not filename.startswith("logo_"):
        user = get_current_user_optional(request)
        if not user:
            raise HTTPException(status_code=401, detail="Sesión requerida")
    target = (UPLOADS_DIR / filename).resolve()
    if target.parent != UPLOADS_DIR.resolve() or not target.exists():
        raise HTTPException(status_code=404, detail="Archivo no encontrado")
    return FileResponse(str(target), headers={"X-Content-Type-Options": "nosniff"})
