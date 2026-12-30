#!/usr/bin/env python3
"""
Suite completa de verificacion Fase 2 & Fase 3:
- Tests unitarios de money.py (Decimal)
- Seguridad: 401 sin sesion, CSRF 403, RBAC admin/encargado/cajero
- Flujo E2E completo contra la app FastAPI (sobre DB temporal aislada para no ensuciar produccion)
"""
import io
import os
import sys
import tempfile
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

# Point to isolated temp DB before importing app
TMP_DIR = Path(tempfile.mkdtemp(prefix="ferr_e2e_"))
os.environ["FERRETERIA_BASE_DIR"] = "/opt/ferreteria"
os.environ["FERRETERIA_DB_PATH"] = str(TMP_DIR / "test_e2e.db")
os.environ["ADMIN_DEFAULT_PASS"] = "TestAdmin#2026!"
os.environ["FERRETERIA_TESTING"] = "1"

sys.path.insert(0, "/opt/ferreteria")

from fastapi.testclient import TestClient
from app.main import app
from app.money import (
    D,
    calc_interes_mora,
    calc_item_totals,
    calc_percepcion,
    calc_precio_desde_costo,
    calc_recargo,
    q2,
)


def test_money_unit():
    print("[1/12] Testing money.py (Decimal precision)...")
    # Costo USD -> ARS + margen + IVA
    p = calc_precio_desde_costo("10.00", "USD", "1200.00", "50", "21", True)
    assert p == Decimal("21780.00"), f"Expected 21780.00, got {p}"

    # Factura B Ley 27.743 IVA Contenido
    it_b = calc_item_totals("2.5", "1210.00", "10", "21", "B")
    # 2.5 * 1210 = 3025; -10% = 2722.50; neto = 2250.00; iva = 472.50
    assert it_b["subtotal_total"] == Decimal("2722.50"), it_b
    assert it_b["subtotal_neto"] == Decimal("2250.00"), it_b
    assert it_b["iva_monto"] == Decimal("472.50"), it_b
    assert it_b["subtotal_neto"] + it_b["iva_monto"] == it_b["subtotal_total"]

    # Recargo & percepcion & mora
    assert calc_recargo("10000", "10") == Decimal("1000.00")
    assert calc_percepcion("10000", "3.5") == Decimal("350.00")
    assert calc_interes_mora("10000", "6", 15) == Decimal("300.00")
    print("  OK money.py")


def run_e2e():
    test_money_unit()

    with TestClient(app) as client:
        # 2. Auth guards: 401 sin sesion y redirect en vistas
        print("[2/12] Testing auth 401 & page guards...")
        r = client.get("/api/dashboard/summary")
        assert r.status_code == 401, r.status_code
        r = client.get("/dashboard", follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "/login"
        r = client.get("/login")
        assert r.status_code == 200

        # Login admin
        r = client.post("/api/auth/login", json={"username": "admin", "password": "TestAdmin#2026!"})
        assert r.status_code == 200, r.text
        csrf_admin = r.json()["csrf_token"]
        H_ADMIN = {"X-CSRF-Token": csrf_admin}

        # CSRF check: POST without CSRF header -> 403
        r_nocsrf = client.post("/api/caja/abrir", json={"monto_inicial": "5000"})
        assert r_nocsrf.status_code == 403, f"Expected 403 without CSRF, got {r_nocsrf.status_code}"

        # Verify all HTML pages render 200
        for pg in ["/dashboard", "/pos", "/productos", "/clientes", "/compras", "/tesoreria", "/documentos", "/reportes", "/admin"]:
            rp = client.get(pg)
            assert rp.status_code == 200, f"Page {pg} returned {rp.status_code}"
        print("  OK auth + CSRF + all 9 pages HTTP 200")

        # 3. Create users & test RBAC (encargado & cajero)
        print("[3/12] Testing RBAC (admin / encargado / cajero)...")
        r = client.post("/api/admin/usuarios", headers=H_ADMIN, json={
            "username": "enc1", "nombre": "Encargado Test", "password": "EncPassword1!", "rol": "encargado"
        })
        assert r.status_code == 200, r.text
        r = client.post("/api/admin/usuarios", headers=H_ADMIN, json={
            "username": "caj1", "nombre": "Cajero Test", "password": "CajPassword1!", "rol": "cajero"
        })
        assert r.status_code == 200, r.text

        # Test cajero restrictions
        caj_client = TestClient(app)
        rc = caj_client.post("/api/auth/login", json={"username": "caj1", "password": "CajPassword1!"})
        assert rc.status_code == 200
        H_CAJ = {"X-CSRF-Token": rc.json()["csrf_token"]}
        assert caj_client.get("/api/productos").status_code == 200
        assert caj_client.post("/api/productos", headers=H_CAJ, json={"codigo": "NOPE", "nombre": "Nope"}).status_code == 403
        assert caj_client.get("/api/tesoreria/resumen").status_code == 403
        assert caj_client.get("/api/admin/usuarios").status_code == 403
        assert caj_client.get("/api/compras").status_code == 403
        assert caj_client.get("/admin", follow_redirects=False).status_code == 302

        # Test encargado restrictions
        enc_client = TestClient(app)
        re = enc_client.post("/api/auth/login", json={"username": "enc1", "password": "EncPassword1!"})
        assert re.status_code == 200
        H_ENC = {"X-CSRF-Token": re.json()["csrf_token"]}
        assert enc_client.get("/api/tesoreria/resumen").status_code == 200
        assert enc_client.put("/api/admin/config", headers=H_ENC, json={"cotizacion_usd": "9999"}).status_code == 403
        print("  OK RBAC verified")

        # 4. Enable accounting + ARCA mock mode
        print("[4/12] Enabling contabilidad_activa=1 & arca_modo=mock...")
        r = client.put("/api/admin/config", headers=H_ADMIN, json={
            "contabilidad_activa": "1",
            "arca_modo": "mock",
            "cotizacion_usd": "1200.00",
        })
        assert r.status_code == 200, r.text

        # 5. Alta producto con presentacion y moneda USD + producto decimal
        print("[5/12] Creating USD product with presentation + decimal product...")
        r = client.post("/api/productos", headers=H_ADMIN, json={
            "codigo": "TEST-USD1",
            "codigo_barras": "7798888000011",
            "nombre": "Amoladora Angular 750W Pro",
            "unidad": "U",
            "permite_decimal": 0,
            "stock": "10",
            "stock_minimo": "3",
            "moneda_costo": "USD",
            "costo_neto": "50.00",
            "margen_l1": "40",
            "iva_alicuota": "21",
            "presentaciones": [{
                "nombre": "Caja x 4 u.",
                "unidad": "CJA",
                "factor_conversion": "4",
                "codigo_barras": "7798888000042",
            }],
        })
        assert r.status_code == 200, r.text
        prod_usd = r.json()
        assert Decimal(prod_usd["precio_l1"]) == Decimal("101640.00"), prod_usd["precio_l1"]

        r = client.post("/api/productos", headers=H_ADMIN, json={
            "codigo": "TEST-MTR",
            "nombre": "Manguera Riego 3/4 (x Metro)",
            "unidad": "M",
            "permite_decimal": 1,
            "stock": "100",
            "stock_minimo": "10",
            "moneda_costo": "ARS",
            "costo_neto": "1000.00",
            "margen_l1": "50",
            "precio_l1": "2000.00",
            "iva_alicuota": "21",
        })
        assert r.status_code == 200, r.text
        prod_mtr = r.json()
        print("  OK products created")

        # 6. Import CSV (preview + confirm)
        print("[6/12] Testing CSV import (preview + confirm)...")
        csv_data = "codigo,nombre,unidad,moneda_costo,costo_neto,margen_l1,stock\nIMP-001,Destornillador Phillips PH2,U,ARS,2500,50,20\nIMP-002,Pinza Universal 8,U,ARS,6000,45,12\n"
        r = client.post(
            "/api/productos/importar/preview",
            headers=H_ADMIN,
            files={"file": ("lista.csv", csv_data.encode("utf-8"), "text/csv")},
        )
        assert r.status_code == 200 and r.json()["total_filas"] == 2, r.text
        r2 = client.post("/api/productos/importar/confirmar", headers=H_ADMIN, json={"rows": r.json()["preview"]})
        assert r2.status_code == 200 and r2.json()["creados"] == 2, r2.text
        print("  OK CSV import")

        # 7. Proveedor + Compra con percepcion + Cheque en cartera + Orden de Pago endosando cheque
        print("[7/12] Testing Proveedor, Compra con percepcion y OP con cheque endosado...")
        prov = client.post("/api/proveedores", headers=H_ADMIN, json={
            "razon_social": "Distribuidora Bulonera S.A.", "cuit": "30-60000001-9", "condicion_iva": "RI"
        }).json()
        comp = client.post("/api/compras", headers=H_ADMIN, json={
            "proveedor_id": prov["id"],
            "tipo_cbte": "FA",
            "nro_cbte": "0001-00005555",
            "moneda": "ARS",
            "percepcion_iibb": "1500.00",
            "items": [{
                "producto_id": prod_mtr["id"],
                "cantidad": "2",
                "factor_conversion": "25",  # 2 rollos de 25m = 50m
                "costo_unitario": "25000.00",
                "iva_alicuota": "21",
                "actualizar_precio_venta": False,
            }],
        })
        assert comp.status_code == 200, comp.text
        compra_obj = comp.json()["compra"]
        # Verify stock increased by 50m (100 -> 150)
        p_check = client.get(f"/api/productos/{prod_mtr['id']}").json()
        assert Decimal(p_check["stock"]) == Decimal("150.000"), p_check["stock"]

        # Register a third-party check in portfolio & endorse it in OP
        vto_ch = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        ch = client.post("/api/tesoreria/cheques", headers=H_ADMIN, json={
            "banco": "Banco Macro", "numero": "99887766", "librador_nombre": "Constructora Norte",
            "importe": "30000.00", "fecha_cobro": vto_ch
        }).json()
        op_res = client.post("/api/ordenes-pago", headers=H_ADMIN, json={
            "proveedor_id": prov["id"],
            "observacion": "Pago parcial con cheque endosado",
            "medios": [
                {"medio": "cheque_endosado", "monto": "30000.00", "cheque_id": ch["id"]},
                {"medio": "transferencia", "monto": "10000.00"},
            ],
        })
        assert op_res.status_code == 200, op_res.text
        op_id = op_res.json()["orden_pago"]["id"]
        # Check PDF OP
        op_pdf = client.get(f"/api/ordenes-pago/{op_id}/pdf")
        assert op_pdf.status_code == 200 and op_pdf.content.startswith(b"%PDF-")
        print("  OK Compra + Stock + OP con cheque endosado + PDF")

        # 8. Caja apertura + Venta mixta con recargo y decimal + PDFs 80mm/A4
        print("[8/12] Testing Caja + Venta mixta (recargo credito + decimal) + Mock CAE...")
        r = client.post("/api/caja/abrir", headers=H_ADMIN, json={"monto_inicial": "10000.00"})
        assert r.status_code == 200, r.text

        # Venta 2.50 metros a $2000 = $5000 -> pago mixto: $3000 efectivo + $2000 credito (+10% = +$200 recargo) = Total $5200
        v_mix = client.post("/api/ventas", headers=H_ADMIN, json={
            "tipo": "B",
            "lista_precio": 1,
            "items": [{
                "producto_id": prod_mtr["id"],
                "cantidad": "2.5",
            }],
            "pagos": [
                {"medio": "efectivo", "monto": "3000.00"},
                {"medio": "credito", "monto": "2000.00"},
            ],
        })
        assert v_mix.status_code == 200, v_mix.text
        vm = v_mix.json()["venta"]
        assert Decimal(vm["recargo_financiero"]) == Decimal("200.00"), vm
        assert Decimal(vm["total"]) == Decimal("5200.00"), vm
        assert Decimal(vm["iva_contenido"]) > Decimal("0"), vm
        assert vm["arca_estado"] == "mock_aprobado" and len(vm["cae"]) == 14, vm

        pdf_80 = client.get(f"/api/ventas/{vm['id']}/pdf/80mm")
        pdf_a4 = client.get(f"/api/ventas/{vm['id']}/pdf/a4")
        assert pdf_80.status_code == 200 and pdf_80.content.startswith(b"%PDF-")
        assert pdf_a4.status_code == 200 and pdf_a4.content.startswith(b"%PDF-")
        print("  OK Venta mixta + Mock CAE + Ley 27.743 + PDFs 80mm/A4")

        # 9. Cliente Cta Cte + Venta Cta Cte (credit limit test) + Cobranza parcial + Recibo PDF
        print("[9/12] Testing Cliente Cta Cte + limite credito + Cobranza parcial + Recibo PDF...")
        cli = client.post("/api/clientes", headers=H_ADMIN, json={
            "nombre": "Obras Civiles SRL", "cuit_dni": "30-71112223-7", "condicion_iva": "RI",
            "limite_credito": "20000.00", "dias_plazo": 30, "whatsapp": "5491155551234"
        }).json()

        # Exceeds credit limit -> must fail 400
        v_over = client.post("/api/ventas", headers=H_ADMIN, json={
            "tipo": "A", "cliente_id": cli["id"],
            "items": [{"producto_id": prod_usd["id"], "cantidad": "1"}],  # $101,640 > $20,000 limit
            "pagos": [{"medio": "cta_cte", "monto": prod_usd["precio_l1"]}],
        })
        assert v_over.status_code == 400, f"Expected credit limit rejection, got {v_over.status_code}"

        # Within credit limit ($10,000 = 5m * $2000)
        v_cc = client.post("/api/ventas", headers=H_ADMIN, json={
            "tipo": "A", "cliente_id": cli["id"],
            "items": [{"producto_id": prod_mtr["id"], "cantidad": "5"}],
            "pagos": [{"medio": "cta_cte", "monto": "10000.00"}],
        })
        assert v_cc.status_code == 200, v_cc.text
        v_cc_obj = v_cc.json()["venta"]

        # Partial collection ($4,000 efectivo)
        cob = client.post("/api/clientes/cobranzas", headers=H_ADMIN, json={
            "cliente_id": cli["id"],
            "medios": [{"medio": "efectivo", "monto": "4000.00"}],
            "observacion": "Entrega parcial obra",
        })
        assert cob.status_code == 200, cob.text
        assert Decimal(cob.json()["nuevo_saldo_cc"]) == Decimal("6000.00"), cob.json()
        rec_pdf = client.get(f"/api/clientes/recibos/{cob.json()['recibo']['id']}/pdf")
        assert rec_pdf.status_code == 200 and rec_pdf.content.startswith(b"%PDF-")
        print("  OK Cta Cte + Cobranza parcial + Recibo PDF")

        # 10. Devolucion parcial / NC + reingreso stock
        print("[10/12] Testing Devolucion parcial / Nota de Credito...")
        v_det = client.get(f"/api/ventas/{v_cc_obj['id']}").json()
        vi_id = v_det["items"][0]["id"]
        dev = client.post("/api/ventas/devolucion", headers=H_ADMIN, json={
            "venta_id": v_cc_obj["id"],
            "items": [{"venta_item_id": vi_id, "cantidad": "1.5"}],
            "destino": "cta_cte",
            "motivo": "Sobrante de obra",
        })
        assert dev.status_code == 200, dev.text
        assert Decimal(dev.json()["nc"]["total"]) == Decimal("3000.00"), dev.json()
        # Saldo CC should now be 6000 - 3000 = 3000
        cli_after = client.get(f"/api/clientes/{cli['id']}").json()["cliente"]
        assert Decimal(cli_after["saldo_cc"]) == Decimal("3000.00"), cli_after["saldo_cc"]
        print("  OK Devolucion parcial / NC")

        # 11. Retiro + Ingreso + Cierre Z + PDF
        print("[11/12] Testing Caja Retiro/Ingreso + Cierre Z + PDF...")
        assert client.post("/api/caja/movimiento", headers=H_ADMIN, json={"tipo": "retiro", "monto": "1000.00", "concepto": "Flete"}).status_code == 200
        assert client.post("/api/caja/movimiento", headers=H_ADMIN, json={"tipo": "ingreso", "monto": "500.00", "concepto": "Cambio"}).status_code == 200
        # Expected cash: 10000 + 3000 (venta) + 4000 (cobranza) + 500 - 1000 = 16500
        cz = client.post("/api/caja/cerrar", headers=H_ADMIN, json={"saldo_contado": "16500.00", "observaciones": "Turno OK"})
        assert cz.status_code == 200, cz.text
        cierre = cz.json()["cierre"]
        assert Decimal(cierre["saldo_teorico"]) == Decimal("16500.00"), cierre
        assert Decimal(cierre["diferencia"]) == Decimal("0.00"), cierre
        z_pdf = client.get(f"/api/caja/{cierre['id']}/cierre-z.pdf")
        assert z_pdf.status_code == 200 and z_pdf.content.startswith(b"%PDF-")
        print("  OK Cierre Z + PDF")

        # 12. Libro IVA CSV/XLSX + Balance Contable Debe==Haber + Etiquetas PDF
        print("[12/12] Testing Libro IVA CSV/XLSX, Contabilidad Balance Debe==Haber, Etiquetas PDF...")
        iva_v_csv = client.get("/api/reportes/libro-iva-ventas?formato=csv")
        assert iva_v_csv.status_code == 200 and "Comprobante" in iva_v_csv.text
        iva_c_xlsx = client.get("/api/reportes/libro-iva-compras?formato=xlsx")
        assert iva_c_xlsx.status_code == 200 and iva_c_xlsx.content[:2] == b"PK"

        contab = client.get("/api/reportes/contabilidad").json()
        assert contab["contabilidad_activa"] is True
        assert len(contab["libro_diario"]) >= 5, f"Expected >=5 asientos, got {len(contab['libro_diario'])}"
        assert contab["totales_balance"]["cuadrado"] is True, contab["totales_balance"]
        assert Decimal(contab["totales_balance"]["debe"]) == Decimal(contab["totales_balance"]["haber"])
        assert Decimal(contab["totales_balance"]["debe"]) > Decimal("0")

        lbl_a4 = client.post("/api/productos/etiquetas/pdf", headers=H_ADMIN, json={
            "items": [{"producto_id": prod_usd["id"], "copias": 2}], "formato": "a4", "lista": 1
        })
        assert lbl_a4.status_code == 200 and lbl_a4.content.startswith(b"%PDF-")
        lbl_80 = client.post("/api/productos/etiquetas/pdf", headers=H_ADMIN, json={
            "items": [{"producto_id": prod_mtr["id"], "copias": 1}], "formato": "80mm", "lista": 1
        })
        assert lbl_80.status_code == 200 and lbl_80.content.startswith(b"%PDF-")

        print("  OK Libro IVA, Balance Debe==Haber =", contab["totales_balance"]["debe"], "y Etiquetas PDF")

    print("\nALL 12 END-TO-END CHECKS PASSED SUCCESSFULLY!")


if __name__ == "__main__":
    run_e2e()
