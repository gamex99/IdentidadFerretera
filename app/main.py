from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import APP_DIR
from app.db import CajaGuardError, init_db
from app.routers import (
    admin_router,
    auth_router,
    clientes_router,
    compras_router,
    dashboard_router,
    inventario_router,
    pages_router,
    productos_router,
    reportes_router,
    tesoreria_router,
    ventas_router,
)

app = FastAPI(
    title="IdentidadFerretera",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=(self)")
    return response


@app.on_event("startup")
def on_startup():
    init_db()


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err.get("loc", []) if x != "body")
        msg = err.get("msg", "Valor inválido")
        errors.append(f"{loc}: {msg}" if loc else msg)
    detail = "Datos inválidos: " + "; ".join(errors[:4])
    return JSONResponse(status_code=422, content={"detail": detail, "errors": errors})


@app.exception_handler(CajaGuardError)
async def caja_guard_error_handler(request: Request, exc: CajaGuardError):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "code": exc.code,
            "fecha_apertura": exc.fecha_apertura,
        },
    )


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    return JSONResponse(status_code=400, content={"detail": str(exc) or "Dato inválido"})


@app.get("/api/health")
def health():
    return JSONResponse({"status": "ok"})


app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")

app.include_router(auth_router.router)
app.include_router(dashboard_router.router)
app.include_router(productos_router.router)
app.include_router(clientes_router.router)
app.include_router(ventas_router.router)
app.include_router(compras_router.router)
app.include_router(inventario_router.router)
app.include_router(tesoreria_router.router)
app.include_router(reportes_router.router)
app.include_router(admin_router.router)
app.include_router(pages_router.router)
