#!/usr/bin/env python3
"""
Suite extendida de pruebas:
1. Validaciones negativas / fuzz / seguridad (CUIT Mod11, DNI, Decimal, IVA, fechas, XSS, SQLi, CSV injection, doble anulacion, override credito)
2. Anexo operativo (ARCA A4 PDF original+duplicado, cambio rapido cajero, revocacion sesiones al cambiar clave, concurrencia BEGIN IMMEDIATE)
3. Extension Movil /pos-movil + PWA manifest/icons
4. Extension Inventario Fisico /inventario (conteo acumulado + decimales + conciliacion + PDF/CSV/XLSX)
5. Extension Escaneo de Facturas /compras/escanear (foto sintetica + PDF sintetico, compresion, OCR/pypdf, auto-match, RBAC adjunto 600, magic bytes)
"""
import concurrent.futures
import io
import os
import stat
import sys
import tempfile
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

TMP_DIR = Path(tempfile.mkdtemp(prefix="ferr_ext_"))
os.environ["FERRETERIA_BASE_DIR"] = "/opt/ferreteria"
os.environ["FERRETERIA_DB_PATH"] = str(TMP_DIR / "test_ext.db")
os.environ["ADMIN_DEFAULT_PASS"] = "ExtAdmin#2026!"
os.environ["FERRETERIA_TESTING"] = "1"

sys.path.insert(0, "/opt/ferreteria")

from fastapi.testclient import TestClient
from fpdf import FPDF
from PIL import Image, ImageDraw
from pypdf import PdfReader

from app.config import COMPRAS_UPLOADS_DIR
from app.main import app


def _make_synthetic_invoice_png() -> bytes:
    img = Image.new("RGB", (1800, 1200), color="white")
    draw = ImageDraw.Draw(img)
    lines = [
        "DISTRIBUIDORA FERRETERA NORTE S.A.",
        "FACTURA A",
        "NRO: 0001-00007777",
        "CUIT: 30-60000001-9",
        "FECHA: 28/12/2026",
        "",
        "BUL-001 Tornillo Autoperforante T2 10 20.00 200.00",
        "",
        "NETO GRAVADO: 200.00",
        "IVA 21%: 42.00",
        "PERCEPCION IIBB: 10.00",
        "TOTAL: 252.00",
    ]
    y = 60
    for ln in lines:
        draw.text((80, y), ln, fill="black")
        y += 65
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_synthetic_invoice_pdf() -> bytes:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(0, 8, "DISTRIBUIDORA FERRETERA NORTE S.A.", ln=1)
    pdf.set_font("Helvetica", "", 11)
    pdf.cell(0, 7, "FACTURA A  0002-00008888", ln=1)
    pdf.cell(0, 7, "CUIT: 30-60000001-9", ln=1)
    pdf.cell(0, 7, "FECHA: 28/12/2026", ln=1)
    pdf.ln(4)
    pdf.cell(0, 7, "BUL-001 Tornillo Autoperforante 5 25.00 125.00", ln=1)
    pdf.ln(4)
    pdf.cell(0, 7, "NETO: 125.00", ln=1)
    pdf.cell(0, 7, "IVA 21%: 26.25", ln=1)
    pdf.cell(0, 7, "PERCEPCION IIBB: 5.00", ln=1)
    pdf.cell(0, 7, "TOTAL: 156.25", ln=1)
    return bytes(pdf.output())


def run_all():
    with TestClient(app) as client:
        r = client.post("/api/auth/login", json={"username": "admin", "password": "ExtAdmin#2026!"})
        assert r.status_code == 200, r.text
        H_ADM = {"X-CSRF-Token": r.json()["csrf_token"]}

        # Create cajero for RBAC & switch tests
        rc_u = client.post("/api/admin/usuarios", headers=H_ADM, json={
            "username": "cajero_ext", "nombre": "Cajero Ext", "password": "CajPass#2026", "rol": "cajero"
        })
        assert rc_u.status_code == 200, rc_u.text

        caj_client = TestClient(app)
        rc_l = caj_client.post("/api/auth/login", json={"username": "cajero_ext", "password": "CajPass#2026"})
        assert rc_l.status_code == 200
        H_CAJ = {"X-CSRF-Token": rc_l.json()["csrf_token"]}

        # ==================== 1. NEGATIVE & FUZZ VALIDATIONS ====================
        print("[1/6] Running negative / fuzz / security validation tests...")
        # Invalid CUIT (wrong Modulo 11 digit)
        assert client.post("/api/clientes", headers=H_ADM, json={"nombre": "Bad CUIT", "condicion_iva": "RI", "cuit_dni": "30-60000001-2"}).status_code == 400
        # Invalid CUIT letters
        assert client.post("/api/clientes", headers=H_ADM, json={"nombre": "Bad CUIT 2", "condicion_iva": "RI", "cuit_dni": "30-ABCDEFGH-1"}).status_code == 400
        # Invalid DNI too short
        assert client.post("/api/clientes", headers=H_ADM, json={"nombre": "Bad DNI", "condicion_iva": "CF", "cuit_dni": "12345"}).status_code == 400
        # Invalid email & phone
        assert client.post("/api/clientes", headers=H_ADM, json={"nombre": "Bad Mail", "email": "not-an-email"}).status_code == 400
        assert client.post("/api/clientes", headers=H_ADM, json={"nombre": "Bad Phone", "whatsapp": "abc123"}).status_code == 400
        # Valid Mod11 CUIT client + XSS string test
        cli_ok = client.post("/api/clientes", headers=H_ADM, json={
            "nombre": "Cliente <script>alert(1)</script> SRL",
            "condicion_iva": "RI",
            "cuit_dni": "30600000019",
            "email": "ventas@cliente.com.ar",
            "whatsapp": "+54 9 11 4444-5555",
            "limite_credito": "5000.00",
        })
        assert cli_ok.status_code == 200, cli_ok.text
        assert cli_ok.json()["cuit_dni"] == "30-60000001-9"
        cli_id = cli_ok.json()["id"]

        # Product negative tests: letters, NaN, >2 dec price, bad IVA, spaces in SKU, dup SKU
        assert client.post("/api/productos", headers=H_ADM, json={"codigo": "COD CON ESP", "nombre": "X"}).status_code == 400
        assert client.post("/api/productos", headers=H_ADM, json={"codigo": "BAD-NUM", "nombre": "X", "costo_neto": "abc"}).status_code == 400
        assert client.post("/api/productos", headers=H_ADM, json={"codigo": "BAD-NAN", "nombre": "X", "costo_neto": "NaN"}).status_code == 400
        assert client.post("/api/productos", headers=H_ADM, json={"codigo": "BAD-DEC", "nombre": "X", "precio_l1": "100.123"}).status_code == 400
        assert client.post("/api/productos", headers=H_ADM, json={"codigo": "BAD-IVA", "nombre": "X", "iva_alicuota": "15"}).status_code == 400
        assert client.post("/api/productos", headers=H_ADM, json={"codigo": "BAD-NEG", "nombre": "X", "costo_neto": "-50"}).status_code == 400
        assert client.post("/api/productos", headers=H_ADM, json={"codigo": "BAD-MGN", "nombre": "X", "margen_l1": "1500"}).status_code == 400

        # Open today's caja so subsequent validation/concurrency sale tests run with active daily shift
        assert client.post("/api/caja/abrir", headers=H_ADM, json={"monto_inicial": "10000.00", "observaciones": "Turno QA"}).status_code == 200

        # Valid integer product & decimal product
        p_int = client.post("/api/productos", headers=H_ADM, json={
            "codigo": "INT-001", "nombre": "Martillo Entero", "unidad": "U", "permite_decimal": 0,
            "stock": "20", "costo_neto": "1000", "precio_l1": "1500.00", "iva_alicuota": "21"
        }).json()
        # Case-insensitive duplicate SKU -> 409
        assert client.post("/api/productos", headers=H_ADM, json={"codigo": "int-001", "nombre": "Dup"}).status_code == 409
        # Decimal qty rejected on integer product in ajuste, venta
        assert client.post(f"/api/productos/{p_int['id']}/ajuste-stock", headers=H_ADM, json={"tipo": "ingreso", "cantidad": "1.5"}).status_code == 400
        assert client.post("/api/ventas", headers=H_ADM, json={
            "tipo": "B", "items": [{"producto_id": p_int["id"], "cantidad": "1.5"}], "pagos": [{"medio": "efectivo", "monto": "2250.00"}]
        }).status_code == 400

        # Empty sale, invalid discount, date order check on cheque
        assert client.post("/api/ventas", headers=H_ADM, json={"tipo": "B", "items": [], "pagos": []}).status_code == 400
        assert client.post("/api/ventas", headers=H_ADM, json={"tipo": "B", "desc_global_pct": "150", "items": [{"producto_id": p_int["id"], "cantidad": "1"}], "pagos": []}).status_code == 400
        assert client.post("/api/tesoreria/cheques", headers=H_ADM, json={
            "banco": "Nacion", "numero": "1234", "importe": "1000", "fecha_emision": "2026-12-28", "fecha_cobro": "2026-12-01"
        }).status_code == 400

        # SQLi basic payload -> must not crash 500
        r_sqli = client.get("/api/productos?q=' OR 1=1 --")
        assert r_sqli.status_code == 200

        # Credit limit override: cajero rejected (400), admin with override allowed & audited (200)
        v_over_caj = caj_client.post("/api/ventas", headers=H_CAJ, json={
            "tipo": "A", "cliente_id": cli_id, "override_limite_credito": True,
            "items": [{"producto_id": p_int["id"], "cantidad": "5"}],  # $7500 > $5000 limit
            "pagos": [{"medio": "cta_cte", "monto": "7500.00"}],
        })
        assert v_over_caj.status_code == 400
        v_over_adm = client.post("/api/ventas", headers=H_ADM, json={
            "tipo": "A", "cliente_id": cli_id, "override_limite_credito": True,
            "items": [{"producto_id": p_int["id"], "cantidad": "5"}],
            "pagos": [{"medio": "cta_cte", "monto": "7500.00"}],
        })
        assert v_over_adm.status_code == 200, v_over_adm.text
        v_id_anul = v_over_adm.json()["venta"]["id"]

        # Double annulment blocked
        assert client.post(f"/api/ventas/{v_id_anul}/anular", headers=H_ADM, json={"motivo": "Error test"}).status_code == 200
        assert client.post(f"/api/ventas/{v_id_anul}/anular", headers=H_ADM, json={"motivo": "Segunda"}).status_code == 400

        # CSV injection on import + corrupt xlsx + CSV injection neutralized on export
        bad_csv = "codigo,nombre,costo_neto,stock\n=CMD|'/C calc'!A0,Bad Formula,100,1\nOK-CSV1,Producto Sano,500,5\n"
        rp = client.post("/api/productos/importar/preview", headers=H_ADM, files={"file": ("t.csv", bad_csv.encode(), "text/csv")})
        assert rp.status_code == 200 and rp.json()["invalidas"] == 1 and rp.json()["validas"] == 1, rp.json()
        assert client.post("/api/productos/importar/preview", headers=H_ADM, files={"file": ("bad.xlsx", b"corrupt-bytes", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}).status_code == 400

        # Test CSV export sanitizes formula-like client name
        cli_f = client.post("/api/clientes", headers=H_ADM, json={"nombre": "=SUM(A1:A5) Peligroso"}).json()
        csv_exp = client.get(f"/api/clientes/{cli_f['id']}/resumen.csv")
        assert csv_exp.status_code == 200 and "'=SUM(A1:A5)" in csv_exp.text
        print("  OK all negative/fuzz/CSV-injection/security tests passed (zero 500)")

        # ==================== 2. ARCA A4 PDF + QUICK SWITCH + CONCURRENCY + PASS REVOCATION ====================
        print("[2/6] Testing ARCA A4 PDF (ORIGINAL+DUPLICADO), quick switch & concurrency...")
        assert client.put("/api/admin/config", headers=H_ADM, json={"pdf_duplicado": "1"}).status_code == 200
        v_pdf_t = client.post("/api/ventas", headers=H_ADM, json={
            "tipo": "B", "items": [{"producto_id": p_int["id"], "cantidad": "1"}],
            "pagos": [{"medio": "efectivo", "monto": "1500.00"}],
        }).json()["venta"]
        pdf_a4 = client.get(f"/api/ventas/{v_pdf_t['id']}/pdf/a4")
        assert pdf_a4.status_code == 200 and pdf_a4.content.startswith(b"%PDF-")
        reader = PdfReader(io.BytesIO(pdf_a4.content))
        assert len(reader.pages) == 2, f"Expected 2 pages (ORIGINAL+DUPLICADO), got {len(reader.pages)}"
        txt_p1 = reader.pages[0].extract_text()
        assert "ORIGINAL" in txt_p1 and "COD. 006" in txt_p1 and "Transparencia Fiscal" in txt_p1

        # Concurrent sales test (5 simultaneous sales -> strictly unique nro_cbte & exact stock!)
        stock_before = Decimal(client.get(f"/api/productos/{p_int['id']}").json()["stock"])
        def _do_sale(i):
            return client.post("/api/ventas", headers=H_ADM, json={
                "tipo": "X", "items": [{"producto_id": p_int["id"], "cantidad": "1"}],
                "pagos": [{"medio": "efectivo", "monto": "1500.00"}],
            })
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
            futs = [ex.submit(_do_sale, i) for i in range(5)]
            results = [f.result() for f in futs]
        assert all(res.status_code == 200 for res in results), [res.text for res in results]
        nros = [res.json()["venta"]["numero_completo"] for res in results]
        assert len(set(nros)) == 5, f"Duplicate numbers under concurrency: {nros}"
        stock_after = Decimal(client.get(f"/api/productos/{p_int['id']}").json()["stock"])
        assert stock_after == stock_before - Decimal("5"), f"Stock mismatch: {stock_before} -> {stock_after}"

        # Quick cashier switch
        sw = caj_client.post("/api/auth/switch-user", headers=H_CAJ, json={"username": "admin", "password": "ExtAdmin#2026!"})
        assert sw.status_code == 200 and sw.json()["user"]["username"] == "admin"

        # Password change revokes old session token immediately
        caj_client2 = TestClient(app)
        l2 = caj_client2.post("/api/auth/login", json={"username": "cajero_ext", "password": "CajPass#2026"})
        assert l2.status_code == 200
        assert caj_client2.get("/api/auth/me").status_code == 200
        # Admin changes cajero_ext password -> caj_client2 old cookie must become 401!
        caj_uid = rc_u.json()["id"]
        assert client.put(f"/api/admin/usuarios/{caj_uid}", headers=H_ADM, json={
            "nombre": "Cajero Ext", "rol": "cajero", "activo": 1, "password": "NewCajPass#2026"
        }).status_code == 200
        assert caj_client2.get("/api/auth/me").status_code == 401
        print("  OK ARCA A4 2-page PDF, 5-thread concurrency, quick switch & session revocation")

        # ==================== 3. POS MOVIL & PWA ====================
        print("[3/6] Testing /pos-movil & PWA manifest/icons...")
        assert client.get("/pos-movil").status_code == 200
        man = client.get("/static/manifest.json")
        assert man.status_code == 200 and man.json()["start_url"] in ("/dashboard", "/pos-movil")
        assert len(man.json().get("shortcuts", [])) >= 4
        print("  OK /pos-movil + manifest.json")

        # ==================== 4. TOMA DE INVENTARIO FISICO ====================
        print("[4/6] Testing /inventario E2E (accumulate + decimals + reconcile + PDF/CSV/XLSX)...")
        assert client.get("/inventario").status_code == 200
        p_dec = client.post("/api/productos", headers=H_ADM, json={
            "codigo": "DEC-INV1", "nombre": "Cable Inventario (x Metro)", "unidad": "M", "permite_decimal": 1,
            "stock": "10.000", "costo_neto": "500.00", "precio_l1": "900.00", "iva_alicuota": "21"
        }).json()

        ses = client.post("/api/inventario/sesiones", headers=H_ADM, json={"nombre": "Conteo Test E2E", "alcance": "total"}).json()["sesion"]
        sid = ses["id"]
        # Reject decimal on integer product
        assert client.post(f"/api/inventario/sesiones/{sid}/contar", headers=H_ADM, json={"producto_id": p_int["id"], "cantidad": "3.5", "modo_carga": "reemplazar"}).status_code == 400
        # Accumulated counting ('sumar') on decimal product: 4.5 + 8.0 = 12.5 (vs theoretical 10.0 -> +2.5 sobrante!)
        assert client.post(f"/api/inventario/sesiones/{sid}/contar", headers=H_ADM, json={"producto_id": p_dec["id"], "cantidad": "4.5", "modo_carga": "sumar"}).status_code == 200
        c2 = client.post(f"/api/inventario/sesiones/{sid}/contar", headers=H_ADM, json={"producto_id": p_dec["id"], "cantidad": "8.0", "modo_carga": "sumar"}).json()["conteo"]
        assert Decimal(c2["cantidad_contada"]) == Decimal("12.500"), c2
        assert Decimal(c2["diferencia"]) == Decimal("2.500"), c2
        assert Decimal(c2["impacto_valorizado"]) == Decimal("1250.00"), c2

        # Reconcile
        rec = client.post(f"/api/inventario/sesiones/{sid}/conciliar", headers=H_ADM, json={"observaciones": "Cierre E2E"}).json()
        assert rec["ok"] is True and rec["ajustados"] == 1
        p_dec_after = client.get(f"/api/productos/{p_dec['id']}").json()
        assert Decimal(p_dec_after["stock"]) == Decimal("12.500")
        assert any(m["tipo"] == "inventario" for m in p_dec_after["movimientos"])

        # Exports PDF / CSV / XLSX
        assert client.get(f"/api/inventario/sesiones/{sid}/export/pdf").content.startswith(b"%PDF-")
        assert "DEC-INV1" in client.get(f"/api/inventario/sesiones/{sid}/export/csv").text
        assert client.get(f"/api/inventario/sesiones/{sid}/export/xlsx").content[:2] == b"PK"
        print("  OK /inventario E2E + PDF/CSV/XLSX")

        # ==================== 5. ESCANEO FACTURAS COMPRA (FOTO + PDF) ====================
        print("[5/6] Testing /compras/escanear (photo OCR + PDF pypdf + auto-match + RBAC + magic bytes)...")
        assert client.get("/compras/escanear").status_code == 200
        # Create supplier with matching CUIT 30-60000001-9
        prov = client.post("/api/proveedores", headers=H_ADM, json={
            "razon_social": "Distribuidora Ferretera Norte S.A.", "cuit": "30-60000001-9", "condicion_iva": "RI"
        }).json()

        # Magic bytes rejection: fake .jpg containing plain text
        bad_up = client.post("/api/compras/escanear", headers=H_ADM, files={"file": ("fake.jpg", b"NOT A REAL JPEG FILE AT ALL", "image/jpeg")})
        assert bad_up.status_code == 400

        # 5A. Synthetic Invoice PNG (1800x1200 -> should be resized <=1600px JPEG + tesseract_local)
        png_bytes = _make_synthetic_invoice_png()
        up_img = client.post("/api/compras/escanear", headers=H_ADM, files={"file": ("factura_foto.png", png_bytes, "image/png")})
        assert up_img.status_code == 200, up_img.text
        d_img = up_img.json()
        assert d_img["adjunto"]["mime_type"] == "image/jpeg"
        assert d_img["adjunto"]["metodo_extraccion"] in ("tesseract_local", "manual")
        adj_img_id = d_img["adjunto"]["id"]
        # Verify attachment accessible by admin (200) & blocked for cajero (403)
        assert client.get(f"/api/compras/adjuntos/{adj_img_id}").status_code == 200
        # Re-login cajero with new password
        caj_new = TestClient(app)
        assert caj_new.post("/api/auth/login", json={"username": "cajero_ext", "password": "NewCajPass#2026"}).status_code == 200
        assert caj_new.get(f"/api/compras/adjuntos/{adj_img_id}").status_code == 403

        # 5B. Synthetic Invoice PDF (pypdf extraction + auto-match proveedor & BUL-001)
        pdf_bytes = _make_synthetic_invoice_pdf()
        up_pdf = client.post("/api/compras/escanear", headers=H_ADM, files={"file": ("factura_prov.pdf", pdf_bytes, "application/pdf")})
        assert up_pdf.status_code == 200, up_pdf.text
        d_pdf = up_pdf.json()
        assert d_pdf["adjunto"]["metodo_extraccion"] == "pdf_texto", d_pdf
        ex = d_pdf["extraido"]
        assert ex["proveedor_cuit"] == "30-60000001-9", ex
        assert ex["proveedor_match"] and ex["proveedor_match"]["id"] == prov["id"], ex
        assert ex["nro_cbte"] == "0002-00008888", ex
        assert len(ex["items"]) >= 1 and ex["items"][0]["match_status"] == "vinculado", ex

        # Confirm compra linked to adjunto + updating stock & cost
        bul_id = ex["items"][0]["producto_id"]
        bul_stk_before = Decimal(client.get(f"/api/productos/{bul_id}").json()["stock"])
        conf_c = client.post("/api/compras", headers=H_ADM, json={
            "proveedor_id": prov["id"],
            "adjunto_id": d_pdf["adjunto"]["id"],
            "tipo_cbte": "FA",
            "nro_cbte": ex["nro_cbte"],
            "fecha": ex["fecha"],
            "percepcion_iibb": "5.00",
            "items": [{
                "producto_id": bul_id,
                "cantidad": "5",
                "factor_conversion": "1",
                "costo_unitario": "25.00",
                "iva_alicuota": "21",
            }],
        })
        assert conf_c.status_code == 200, conf_c.text
        bul_stk_after = Decimal(client.get(f"/api/productos/{bul_id}").json()["stock"])
        assert bul_stk_after == bul_stk_before + Decimal("5")

        # Verify uploaded files permissions are 600 & clean up test uploads
        for f in COMPRAS_UPLOADS_DIR.glob("*"):
            mode = stat.S_IMODE(f.stat().st_mode)
            assert mode == 0o600, f"Expected 600 on {f}, got {oct(mode)}"
            f.unlink(missing_ok=True)
        print("  OK /compras/escanear photo + PDF + auto-match + stock + 600 perms + RBAC")

        print("[6/7] Testing mandatory daily Caja guards (closed 409, stale day CAJA_DIA_ANTERIOR, Cierre Z relock)...")
        from app.db import get_db as _get_db
        # Close currently open shift first -> must return 200 and relock ventas
        cz0 = client.post("/api/caja/cerrar", headers=H_ADM, json={"saldo_contado": "10000.00", "observaciones": "Cierre previo QA"})
        assert cz0.status_code == 200, cz0.text
        assert cz0.json()["caja_estado"] == "cerrada"

        # 6A. With caja CLOSED -> venta, cobranza, movimiento & devolucion efectivo return 409 CAJA_CERRADA
        r_v_closed = client.post("/api/ventas", headers=H_ADM, json={
            "tipo": "B", "items": [{"producto_id": p_int["id"], "cantidad": "1"}],
            "pagos": [{"medio": "efectivo", "monto": "1500.00"}],
        })
        assert r_v_closed.status_code == 409 and r_v_closed.json().get("code") == "CAJA_CERRADA", (r_v_closed.status_code, r_v_closed.text)

        r_cob_closed = client.post("/api/clientes/cobranzas", headers=H_ADM, json={
            "cliente_id": cli_id, "medios": [{"medio": "efectivo", "monto": "100.00"}],
        })
        assert r_cob_closed.status_code == 409 and r_cob_closed.json().get("code") == "CAJA_CERRADA", (r_cob_closed.status_code, r_cob_closed.text)

        r_mov_closed = client.post("/api/caja/movimiento", headers=H_ADM, json={
            "tipo": "retiro", "monto": "500.00", "concepto": "Retiro con caja cerrada",
        })
        assert r_mov_closed.status_code == 409 and r_mov_closed.json().get("code") == "CAJA_CERRADA", (r_mov_closed.status_code, r_mov_closed.text)

        # Presupuestos MUST still be allowed with caja closed!
        r_pres_ok = client.post("/api/ventas", headers=H_ADM, json={
            "tipo": "PRESUP", "items": [{"producto_id": p_int["id"], "cantidad": "1"}], "pagos": [],
        })
        assert r_pres_ok.status_code == 200, r_pres_ok.text

        # 6B. Open caja today -> cannot open a second simultaneous caja (409 CAJA_YA_ABIERTA)
        r_open = client.post("/api/caja/abrir", headers=H_ADM, json={"monto_inicial": "2000.00", "observaciones": "Turno hoy"})
        assert r_open.status_code == 200, r_open.text
        open_id = r_open.json()["caja"]["id"]
        r_open2 = client.post("/api/caja/abrir", headers=H_ADM, json={"monto_inicial": "0.00"})
        assert r_open2.status_code == 409 and r_open2.json().get("code") == "CAJA_YA_ABIERTA", (r_open2.status_code, r_open2.text)

        # Operations enabled while open today
        r_v_ok = client.post("/api/ventas", headers=H_ADM, json={
            "tipo": "B", "cliente_id": cli_id, "items": [{"producto_id": p_int["id"], "cantidad": "1"}],
            "pagos": [{"medio": "cta_cte", "monto": "1500.00"}],
        })
        assert r_v_ok.status_code == 200, r_v_ok.text
        r_cob_ok = client.post("/api/clientes/cobranzas", headers=H_ADM, json={
            "cliente_id": cli_id, "medios": [{"medio": "efectivo", "monto": "500.00"}],
        })
        assert r_cob_ok.status_code == 200, r_cob_ok.text
        r_mov_ok = client.post("/api/caja/movimiento", headers=H_ADM, json={
            "tipo": "retiro", "monto": "100.00", "concepto": "Gasto flete",
        })
        assert r_mov_ok.status_code == 200, r_mov_ok.text

        # 6C. Simulate open shift from YESTERDAY -> blocks venta, cobranza & abrir with 409 CAJA_DIA_ANTERIOR
        with _get_db() as _c:
            _c.execute("UPDATE caja_turnos SET fecha_apertura = '2025-01-15 09:00:00' WHERE id = ?", (open_id,))

        init_stale = client.get("/api/pos/init").json()
        assert init_stale["caja_estado"] == "dia_anterior" and init_stale["caja_es_dia_anterior"] is True, init_stale
        assert init_stale["caja_fecha_apertura_ar"] == "15/01/2025", init_stale

        r_v_stale = client.post("/api/ventas", headers=H_ADM, json={
            "tipo": "B", "items": [{"producto_id": p_int["id"], "cantidad": "1"}],
            "pagos": [{"medio": "efectivo", "monto": "1500.00"}],
        })
        assert r_v_stale.status_code == 409 and r_v_stale.json().get("code") == "CAJA_DIA_ANTERIOR", (r_v_stale.status_code, r_v_stale.text)

        r_open_stale = client.post("/api/caja/abrir", headers=H_ADM, json={"monto_inicial": "0.00"})
        assert r_open_stale.status_code == 409 and r_open_stale.json().get("code") == "CAJA_DIA_ANTERIOR", (r_open_stale.status_code, r_open_stale.text)

        # 6D. Execute Cierre Z on stale shift -> succeeds, returns PDF, logs audit & relocks ventas (409)
        cz_stale = client.post("/api/caja/cerrar", headers=H_ADM, json={"saldo_contado": "2400.00", "observaciones": "Cierre vencido"})
        assert cz_stale.status_code == 200, cz_stale.text
        z_id = cz_stale.json()["cierre"]["id"]
        z_pdf = client.get(f"/api/caja/{z_id}/cierre-z.pdf")
        assert z_pdf.status_code == 200 and z_pdf.content.startswith(b"%PDF"), "Invalid Cierre Z PDF"

        r_v_after_z = client.post("/api/ventas", headers=H_ADM, json={
            "tipo": "B", "items": [{"producto_id": p_int["id"], "cantidad": "1"}],
            "pagos": [{"medio": "efectivo", "monto": "1500.00"}],
        })
        assert r_v_after_z.status_code == 409 and r_v_after_z.json().get("code") == "CAJA_CERRADA", r_v_after_z.text

        with _get_db() as _c:
            aud_cnt = _c.execute("SELECT COUNT(*) AS c FROM auditoria WHERE modulo='caja' AND accion IN ('abrir','cierre_z')").fetchone()["c"]
            assert aud_cnt >= 4, f"Expected audit logs for caja abrir/cierre_z, got {aud_cnt}"
        print("  OK bloqueo diario de caja (409 cerrada / Presup OK / CAJA_DIA_ANTERIOR / Cierre Z + PDF + re-bloqueo + auditoria)")

        print("[7/7] All extended checks completed cleanly!")
    print("\nALL EXTENDED & NEGATIVE E2E TESTS PASSED 100%!")


if __name__ == "__main__":
    run_all()
