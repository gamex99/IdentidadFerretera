"""
Suite automatizada de seguridad defensiva (OWASP / RBAC / CSRF / Integridad / Uploads / XSS)
para IdentidadFerretera. Corre sobre una base SQLite temporal aislada (no toca datos reales).
"""
import io
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent
TMP_DIR = Path(tempfile.mkdtemp(prefix="ferreteria_sec_test_"))
os.environ["FERRETERIA_BASE_DIR"] = str(REPO_ROOT)
os.environ["FERRETERIA_DB_PATH"] = str(TMP_DIR / "test_sec.db")
os.environ["FERRETERIA_TESTING"] = "1"
os.environ["COOKIE_SECURE"] = "false"
os.environ["SECRET_KEY"] = "test-security-suite-key-at-least-32-chars-0123456789"
os.environ["ADMIN_DEFAULT_USER"] = "admin"
os.environ["ADMIN_DEFAULT_PASS"] = "SecAdmin2026!"
os.environ["PROD"] = "False"

from fastapi.testclient import TestClient  # noqa: E402

import app.config as _cfg  # noqa: E402
import app.routers.admin_router as _adm_r  # noqa: E402
import app.routers.productos_router as _prod_r  # noqa: E402
import app.routers.pages_router as _page_r  # noqa: E402
import app.pdf_service as _pdf_s  # noqa: E402
from app.auth import _LOGIN_ATTEMPTS, clear_auth_caches  # noqa: E402
from app.db import TZ_AR, get_db, init_db, now_iso  # noqa: E402
from app.main import app  # noqa: E402
from app.pdf_service import _resolve_logo_path  # noqa: E402
from app.validators import sanitize_csv_cell  # noqa: E402

# Isolate file writes (uploads & backups) to TMP_DIR so live folders stay untouched
_TMP_UPLOADS = TMP_DIR / "uploads"
_TMP_BACKUPS = TMP_DIR / "backups"
_TMP_UPLOADS.mkdir(parents=True, exist_ok=True)
_TMP_BACKUPS.mkdir(parents=True, exist_ok=True)
_cfg.UPLOADS_DIR = _adm_r.UPLOADS_DIR = _prod_r.UPLOADS_DIR = _page_r.UPLOADS_DIR = _pdf_s.UPLOADS_DIR = _TMP_UPLOADS
_cfg.BACKUPS_DIR = _adm_r.BACKUPS_DIR = _TMP_BACKUPS


def _login(username: str, password: str):
    c = TestClient(app)
    r = c.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, f"Login failed for {username}: {r.status_code} {r.text}"
    csrf = r.json()["csrf_token"]
    return c, {"X-CSRF-Token": csrf}


def _make_valid_png_bytes() -> bytes:
    img = Image.new("RGB", (64, 64), color=(30, 64, 175))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def run_security_suite():
    init_db()
    clear_auth_caches()
    _LOGIN_ATTEMPTS.clear()

    print("[1/7] Checking unauthenticated guards & HTTP security headers...")
    anon = TestClient(app, follow_redirects=False)
    r_health = anon.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.headers.get("x-content-type-options") == "nosniff"
    assert r_health.headers.get("x-frame-options") == "SAMEORIGIN"
    assert "camera=(self)" in (r_health.headers.get("permissions-policy") or "")

    for page in (
        "/dashboard", "/pos", "/pos-movil", "/productos", "/clientes",
        "/compras", "/compras/escanear", "/inventario", "/tesoreria",
        "/documentos", "/reportes", "/admin",
    ):
        rp = anon.get(page)
        assert rp.status_code == 302 and "/login" in rp.headers.get("location", ""), (
            f"Unauthenticated {page} returned {rp.status_code}"
        )

    for api_ep in (
        "/api/auth/me", "/api/pos/init", "/api/pos/cache", "/api/productos",
        "/api/clientes", "/api/proveedores", "/api/compras", "/api/admin/config",
        "/api/dashboard/summary", "/api/tesoreria/resumen", "/api/reportes/rentabilidad", "/api/reportes/libro-iva-ventas",
    ):
        ra = anon.get(api_ep)
        assert ra.status_code == 401, f"Unauthenticated {api_ep} returned {ra.status_code}"

    assert anon.get("/uploads/prod_1_abcdef.png").status_code == 401
    assert anon.get("/uploads/..%2F.env").status_code in (400, 403, 404)
    assert anon.get("/uploads/shell.py").status_code == 403
    print("  OK unauthenticated guards, upload traversal & security headers")

    print("[2/7] Checking RBAC matrix (admin / encargado / cajero)...")
    c_admin, h_admin = _login("admin", "SecAdmin2026!")

    r_u1 = c_admin.post("/api/admin/usuarios", headers=h_admin, json={
        "username": "sec_enc", "nombre": "Encargado Sec", "password": "EncPassword1!", "rol": "encargado", "activo": 1,
    })
    assert r_u1.status_code == 200, r_u1.text
    r_u2 = c_admin.post("/api/admin/usuarios", headers=h_admin, json={
        "username": "sec_caj", "nombre": "Cajero Sec", "password": "CajPassword1!", "rol": "cajero", "activo": 1,
    })
    assert r_u2.status_code == 200, r_u2.text

    # Admin cannot self-demote when last active admin
    me_admin = c_admin.get("/api/auth/me").json()
    r_demote = c_admin.put(f"/api/admin/usuarios/{me_admin['id']}", headers=h_admin, json={
        "nombre": "Admin", "email": "", "rol": "cajero", "activo": 1,
    })
    assert r_demote.status_code == 400, f"Last admin self-demote should fail: {r_demote.status_code}"

    c_enc, h_enc = _login("sec_enc", "EncPassword1!")
    c_caj, h_caj = _login("sec_caj", "CajPassword1!")

    # Cajero blocked from privileged endpoints
    for method, url in [
        ("GET", "/api/admin/config"),
        ("GET", "/api/admin/usuarios"),
        ("POST", "/api/admin/backup"),
        ("GET", "/api/proveedores"),
        ("GET", "/api/compras"),
        ("GET", "/api/tesoreria/resumen"),
        ("GET", "/api/reportes/rentabilidad"),
        ("GET", "/api/reportes/libro-iva-ventas"),
        ("POST", "/api/productos"),
        ("POST", "/api/ventas/devolucion"),
    ]:
        rr = c_caj.request(method, url, headers=h_caj, json={} if method == "POST" else None)
        assert rr.status_code == 403, f"Cajero on {method} {url} got {rr.status_code}"

    # Cajero least-privilege redactions
    pos_init_caj = c_caj.get("/api/pos/init").json()
    for cta in pos_init_caj.get("cuentas_tesoreria", []):
        assert "saldo" not in cta, "Cajero must not see cuentas_tesoreria.saldo"
    dash_caj = c_caj.get("/api/dashboard/summary").json()
    assert dash_caj["kpis"]["margen_real_mes"] == "0.00"
    assert dash_caj["cheques_48h"] == []

    # Encargado blocked from admin-only endpoints
    for method, url in [
        ("GET", "/api/admin/config"),
        ("GET", "/api/admin/usuarios"),
        ("POST", "/api/admin/backup"),
        ("POST", "/api/admin/arca-test"),
    ]:
        rr = c_enc.request(method, url, headers=h_enc)
        assert rr.status_code == 403, f"Encargado on {method} {url} got {rr.status_code}"
    print("  OK RBAC matrix & cajero redactions")

    print("[3/7] Checking CSRF protection on mutating & multipart endpoints...")
    assert c_admin.get("/api/admin/backup").status_code == 405, "GET /api/admin/backup must not be allowed"
    for method, url, kwargs in [
        ("POST", "/api/admin/backup", {}),
        ("POST", "/api/ventas", {"json": {"tipo": "B", "items": [], "pagos": []}}),
        ("PUT", "/api/admin/config", {"json": {"nombre_fantasia": "Test"}}),
        ("POST", "/api/admin/logo", {"files": {"file": ("logo.png", _make_valid_png_bytes(), "image/png")}}),
        ("POST", "/api/productos/1/imagen", {"files": {"file": ("p.png", _make_valid_png_bytes(), "image/png")}}),
        ("POST", "/api/compras/escanear", {"files": {"file": ("f.png", _make_valid_png_bytes(), "image/png")}}),
        ("POST", "/api/productos/importar/preview", {"files": {"file": ("p.csv", b"codigo,nombre\nA,B", "text/csv")}}),
    ]:
        r_no = c_admin.request(method, url, **kwargs)
        assert r_no.status_code == 403, f"Missing CSRF on {method} {url} got {r_no.status_code}"
        r_bad = c_admin.request(method, url, headers={"X-CSRF-Token": "invalid-token"}, **kwargs)
        assert r_bad.status_code == 403, f"Invalid CSRF on {method} {url} got {r_bad.status_code}"

    # Valid POST /api/admin/backup with CSRF works
    r_bk = c_admin.post("/api/admin/backup", headers=h_admin)
    assert r_bk.status_code == 200 and r_bk.content.startswith(b"SQLite format 3\x00")
    print("  OK CSRF coverage across JSON + multipart + POST backup")

    print("[4/7] Checking server-side logout revocation & rate-limit anti-spoof...")
    c_tmp, h_tmp = _login("sec_caj", "CajPassword1!")
    saved_cookie = dict(c_tmp.cookies)
    assert c_tmp.get("/api/auth/me").status_code == 200
    r_lo = c_tmp.post("/api/auth/logout", headers=h_tmp)
    assert r_lo.status_code == 200
    # Replaying the exact old cookie must fail with 401!
    replay = TestClient(app)
    for k, v in saved_cookie.items():
        replay.cookies.set(k, v)
    assert replay.get("/api/auth/me").status_code == 401, "Revoked session cookie was still accepted!"

    # Rate limit on /login cannot be bypassed by spoofing X-Forwarded-For from untrusted testclient
    _LOGIN_ATTEMPTS.clear()
    rl_client = TestClient(app)
    for attempt in range(6):
        rr = rl_client.post(
            "/api/auth/login",
            headers={"X-Forwarded-For": f"203.0.113.{attempt + 1}"},
            json={"username": "sec_caj", "password": "WrongPassword!"},
        )
        assert rr.status_code == 401, f"Expected 401 on attempt {attempt + 1}, got {rr.status_code}"
    r_blocked = rl_client.post(
        "/api/auth/login",
        headers={"X-Forwarded-For": "198.51.100.99"},
        json={"username": "sec_caj", "password": "CajPassword1!"},
    )
    assert r_blocked.status_code == 429, f"Expected 429 rate-limit lock, got {r_blocked.status_code}"
    assert "retry-after" in {k.lower() for k in r_blocked.headers.keys()}
    _LOGIN_ATTEMPTS.clear()
    print("  OK server-side jti revocation & anti-spoof login rate limit")

    print("[5/7] Checking financial & inventory integrity controls...")
    # Open caja for today
    r_ap = c_admin.post("/api/caja/abrir", headers=h_admin, json={"monto_inicial": "1000.00"})
    assert r_ap.status_code == 200, r_ap.text

    # Create a physical product with stock=10 and price=100
    r_p = c_admin.post("/api/productos", headers=h_admin, json={
        "codigo": "SEC-STK1", "nombre": "Tornillo Integridad", "tipo_item": "producto",
        "unidad": "U", "stock": "10", "costo_neto": "50", "precio_l1": "100.00", "iva_alicuota": "21",
    })
    assert r_p.status_code == 200, r_p.text
    prod_id = r_p.json()["id"]

    # Attempt to bypass stock deduction via client es_servicio=True & factor_conversion=0.001
    r_v = c_admin.post("/api/ventas", headers=h_admin, json={
        "tipo": "B",
        "items": [{
            "producto_id": prod_id, "cantidad": "3", "es_servicio": True, "factor_conversion": "0.001",
        }],
        "pagos": [{"medio": "efectivo", "monto": "300.00"}],
    })
    assert r_v.status_code == 200, r_v.text
    with get_db() as conn:
        st_after = conn.execute("SELECT stock FROM productos WHERE id = ?", (prod_id,)).fetchone()["stock"]
    assert st_after == "7.000", f"Expected stock 7.000 (3 deducted), got {st_after}"

    # Insert an active voucher ($100) and an expired voucher ($100)
    today_s = datetime.now(TZ_AR).strftime("%Y-%m-%d")
    yesterday = (datetime.now(TZ_AR) - timedelta(days=1)).strftime("%Y-%m-%d")
    tomorrow = (datetime.now(TZ_AR) + timedelta(days=10)).strftime("%Y-%m-%d")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO vouchers (codigo, monto_original, saldo_disponible, estado, fecha_emision, fecha_vto, created_at) VALUES ('VCH-SEC-OK', '100.00', '100.00', 'activo', ?, ?, ?)",
            (today_s, tomorrow, now_iso()),
        )
        conn.execute(
            "INSERT INTO vouchers (codigo, monto_original, saldo_disponible, estado, fecha_emision, fecha_vto, created_at) VALUES ('VCH-SEC-EXP', '100.00', '100.00', 'activo', ?, ?, ?)",
            (yesterday, yesterday, now_iso()),
        )

    # Voucher double-spend inside single sale must fail (400)
    r_dbl = c_admin.post("/api/ventas", headers=h_admin, json={
        "tipo": "B",
        "items": [{"producto_id": prod_id, "cantidad": "2"}],
        "pagos": [
            {"medio": "voucher", "monto": "100.00", "voucher_codigo": "VCH-SEC-OK"},
            {"medio": "voucher", "monto": "100.00", "voucher_codigo": "VCH-SEC-OK"},
        ],
    })
    assert r_dbl.status_code == 400, f"Voucher double-spend should fail 400, got {r_dbl.status_code}"

    # Expired voucher must fail (400)
    r_exp = c_admin.post("/api/ventas", headers=h_admin, json={
        "tipo": "B",
        "items": [{"producto_id": prod_id, "cantidad": "1"}],
        "pagos": [{"medio": "voucher", "monto": "100.00", "voucher_codigo": "VCH-SEC-EXP"}],
    })
    assert r_exp.status_code == 400, f"Expired voucher should fail 400, got {r_exp.status_code}"

    # Invalid cuenta_tesoreria_id must fail cleanly with 400 (never 500)
    r_bad_cta = c_admin.post("/api/ventas", headers=h_admin, json={
        "tipo": "B",
        "items": [{"producto_id": prod_id, "cantidad": "1"}],
        "pagos": [{"medio": "transferencia", "monto": "100.00", "cuenta_tesoreria_id": 999999}],
    })
    assert r_bad_cta.status_code == 400, f"Invalid cuenta_tesoreria_id got {r_bad_cta.status_code}"

    # Unbounded manual imputacion in cobranza must fail with 400
    r_cli = c_admin.post("/api/clientes", headers=h_admin, json={
        "nombre": "Cliente Imputacion", "condicion_iva": "CF", "limite_credito": "50000", "dias_plazo": 30,
    })
    cli_id = r_cli.json()["id"]
    r_cc_v = c_admin.post("/api/ventas", headers=h_admin, json={
        "tipo": "B", "cliente_id": cli_id,
        "items": [{"producto_id": prod_id, "cantidad": "2"}],
        "pagos": [{"medio": "cta_cte", "monto": "200.00"}],
    })
    assert r_cc_v.status_code == 200, r_cc_v.text
    with get_db() as conn:
        cc_row_id = conn.execute("SELECT id FROM cc_clientes WHERE cliente_id = ? ORDER BY id DESC LIMIT 1", (cli_id,)).fetchone()["id"]
    r_imp = c_admin.post("/api/clientes/cobranzas", headers=h_admin, json={
        "cliente_id": cli_id,
        "medios": [{"medio": "efectivo", "monto": "10.00"}],
        "imputaciones": [{"cc_cliente_id": cc_row_id, "monto": "200.00"}],
    })
    assert r_imp.status_code == 400, f"Over-imputation should fail 400, got {r_imp.status_code}"
    print("  OK stock integrity, voucher double-spend/expiry, FK validation & imputaciones")

    print("[6/7] Checking upload validation, DoS caps, restore triggers & CSV sanitization...")
    fake_png = b"<html><script>alert(1)</script></html>"
    for up_url in ("/api/admin/logo", f"/api/productos/{prod_id}/imagen", "/api/compras/escanear"):
        r_fake = c_admin.post(up_url, headers=h_admin, files={"file": ("evil.png", fake_png, "image/png")})
        assert r_fake.status_code == 400, f"Spoofed PNG to {up_url} got {r_fake.status_code}"

    # Valid PNG re-encoding works
    r_good_logo = c_admin.post(
        "/api/admin/logo", headers=h_admin,
        files={"file": ("logo.png", _make_valid_png_bytes(), "image/png")},
    )
    assert r_good_logo.status_code == 200, r_good_logo.text

    # Oversized upload rejected with 413
    r_big = c_admin.post(
        "/api/admin/logo", headers=h_admin,
        files={"file": ("big.png", b"\x89PNG\r\n\x1a\n" + (b"0" * (5 * 1024 * 1024 + 1024)), "image/png")},
    )
    assert r_big.status_code == 413, f"Oversized upload expected 413, got {r_big.status_code}"

    # Import confirm validation & label cap
    assert c_admin.post("/api/productos/importar/confirmar", headers=h_admin, json={"rows": "bad"}).status_code == 400
    r_lbl_cap = c_admin.post("/api/productos/etiquetas/pdf", headers=h_admin, json={
        "formato": "a4", "lista": 1,
        "items": [{"producto_id": prod_id, "copias": 100} for _ in range(4)],
    })
    assert r_lbl_cap.status_code == 400, f"400 labels should fail cap 400, got {r_lbl_cap.status_code}"

    # Restore backup with SQLite trigger must be rejected
    trig_db = TMP_DIR / "trigger_bad.db"
    sc = sqlite3.connect(str(trig_db))
    sc.executescript(
        "CREATE TABLE usuarios(id INT); CREATE TABLE configuracion(clave TEXT); "
        "CREATE TABLE productos(id INT); CREATE TABLE clientes(id INT); CREATE TABLE ventas(id INT); "
        "CREATE TRIGGER bad_t AFTER INSERT ON usuarios BEGIN SELECT 1; END;"
    )
    sc.close()
    r_rst_bad = c_admin.post(
        "/api/admin/restore", headers=h_admin,
        files={"file": ("bad.db", trig_db.read_bytes(), "application/octet-stream")},
    )
    assert r_rst_bad.status_code == 400, f"Trigger DB restore should fail 400, got {r_rst_bad.status_code}"

    # Path traversal containment in _resolve_logo_path & CSV formula escaping
    assert str(_resolve_logo_path({"logo_url": "/uploads/../../.env"})) in ("", ".")
    assert sanitize_csv_cell("+(1+1)+1").startswith("'")
    assert sanitize_csv_cell("=HYPERLINK(\"http://x\")").startswith("'")
    assert sanitize_csv_cell("-1+2-3+4").startswith("'")
    assert sanitize_csv_cell("-123.45") == "-123.45"
    print("  OK upload magic bytes/size, DoS caps, restore validation & CSV escaping")

    print("[7/7] Checking static template XSS regressions...")
    tpl_dir = REPO_ROOT / "app" / "templates"
    for tpl in tpl_dir.glob("*.html"):
        txt = tpl.read_text(encoding="utf-8")
        assert "|safe" not in txt and "| safe" not in txt, f"Found |safe in {tpl.name}"
        assert not re.search(r"onclick=\"[^\"]*\$\{[^}]*(?:nombre|waHref|comprobante_ref|numero_completo|nro_op)", txt), (
            f"Found unsafe inline onclick interpolation in {tpl.name}"
        )
    print("  OK zero |safe and zero unsafe inline onclick string interpolations")
    print("\nALL 7 DEFENSIVE SECURITY CHECKS PASSED 100%!")


if __name__ == "__main__":
    run_security_suite()
