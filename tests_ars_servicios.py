#!/usr/bin/env python3
"""
Suite de verificacion: Moneda 100% ARS + Servicios + Items Manuales + Descripcion Editable + Concepto ARCA
"""
import io
import os
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

TMP_DIR = Path(tempfile.mkdtemp(prefix="ferr_ars_"))
os.environ["FERRETERIA_BASE_DIR"] = "/opt/ferreteria"
os.environ["FERRETERIA_DB_PATH"] = str(TMP_DIR / "test_ars.db")
os.environ["ADMIN_DEFAULT_PASS"] = "ArsAdmin#2026!"
os.environ["FERRETERIA_TESTING"] = "1"

sys.path.insert(0, "/opt/ferreteria")

from fastapi.testclient import TestClient
from pypdf import PdfReader

from app.main import app


def run_tests():
    with TestClient(app) as client:
        r = client.post("/api/auth/login", json={"username": "admin", "password": "ArsAdmin#2026!"})
        assert r.status_code == 200, r.text
        H = {"X-CSRF-Token": r.json()["csrf_token"]}
        assert client.post("/api/caja/abrir", headers=H, json={"monto_inicial": "5000.00", "observaciones": "Turno test ARS"}).status_code == 200

        print("[1/6] Testing catalog Servicio (no stock, excluded from alerts & inventario)...")
        serv = client.post("/api/productos", headers=H, json={
            "codigo": "SERV-FLETE",
            "tipo_item": "servicio",
            "nombre": "Flete Local a Obra",
            "unidad": "U",
            "moneda_costo": "ARS",
            "costo_neto": "0",
            "precio_l1": "8500.00",
            "iva_alicuota": "21",
        })
        assert serv.status_code == 200, serv.text
        serv_obj = serv.json()
        assert serv_obj["tipo_item"] == "servicio"

        # Stock adjustment rejected for service
        assert client.post(f"/api/productos/{serv_obj['id']}/ajuste-stock", headers=H, json={"tipo": "ingreso", "cantidad": "5"}).status_code == 400

        # Excluded from low-stock filter & dashboard critical alerts & physical inventory
        low = client.get("/api/productos?stock_bajo=true").json()["items"]
        assert all(p["id"] != serv_obj["id"] for p in low), "Service should not appear in low stock"
        dash = client.get("/api/dashboard/summary").json()
        assert all(p["id"] != serv_obj["id"] for p in dash["stock_critico"])
        ses = client.post("/api/inventario/sesiones", headers=H, json={"nombre": "Test Inv Excl Serv", "alcance": "total"}).json()["sesion"]
        inv_items = client.get(f"/api/inventario/sesiones/{ses['id']}").json()["items"]
        assert all(p["id"] != serv_obj["id"] for p in inv_items), "Service should not appear in physical inventory"
        print("  OK Servicio catalogo sin stock y excluido de alertas/inventario")

        print("[2/6] Testing Venta solo Servicios (concepto_arca=2) + descripcion larga editada + PDFs...")
        long_desc = "Servicio de corte a medida y plegado de chapa galvanizada calibre 22 - Medidas especiales 1.25m x 2.40m entrega en obra zona norte"
        v_serv = client.post("/api/ventas", headers=H, json={
            "tipo": "B",
            "items": [
                {
                    "producto_id": serv_obj["id"],
                    "cantidad": "1",
                    "descripcion": "Flete expreso a obra calle Belgrano 450",
                    "precio_unitario": "9000.00",  # edited inline price
                },
                {
                    "producto_id": None,
                    "es_servicio": True,
                    "descripcion": long_desc,
                    "unidad": "HS",
                    "cantidad": "1.5",
                    "precio_unitario": "6000.00",
                    "iva_alicuota": "21",
                },
            ],
            "pagos": [{"medio": "efectivo", "monto": "18000.00"}],
        })
        assert v_serv.status_code == 200, v_serv.text
        vs = v_serv.json()["venta"]
        assert vs["concepto_arca"] == 2, vs
        assert Decimal(vs["total"]) == Decimal("18000.00")

        # Verify PDFs render exact edited description & Concepto: Servicios
        pdf_a4 = client.get(f"/api/ventas/{vs['id']}/pdf/a4")
        assert pdf_a4.status_code == 200 and pdf_a4.content.startswith(b"%PDF-")
        txt_a4 = PdfReader(io.BytesIO(pdf_a4.content)).pages[0].extract_text()
        assert "Servicios" in txt_a4 and "Belgrano 450" in txt_a4 and "calibre 22" in txt_a4, txt_a4

        pdf_80 = client.get(f"/api/ventas/{vs['id']}/pdf/80mm")
        assert pdf_80.status_code == 200 and pdf_80.content.startswith(b"%PDF-")
        print("  OK Venta solo servicios (concepto_arca=2) + PDF A4/80mm con descripcion larga")

        print("[3/6] Testing Venta mixta (Producto + Servicio) -> concepto_arca=3 + stock exacto...")
        prods = client.get("/api/productos?tipo_item=producto").json()["items"]
        p0 = prods[0]
        stk_before = Decimal(p0["stock"])
        pu_p0 = Decimal(p0["precio_l1"])
        tot_mix = pu_p0 + Decimal("5000.00")

        v_mix = client.post("/api/ventas", headers=H, json={
            "tipo": "B",
            "items": [
                {"producto_id": p0["id"], "cantidad": "1", "descripcion": f"{p0['nombre']} (Color Negro Mate)"},
                {"producto_id": None, "es_servicio": True, "descripcion": "Armado y calibracion en mostrador", "unidad": "SERV", "cantidad": "1", "precio_unitario": "5000.00", "iva_alicuota": "21"},
            ],
            "pagos": [{"medio": "efectivo", "monto": str(tot_mix)}],
        })
        assert v_mix.status_code == 200, v_mix.text
        vm = v_mix.json()["venta"]
        assert vm["concepto_arca"] == 3, vm
        stk_after = Decimal(client.get(f"/api/productos/{p0['id']}").json()["stock"])
        assert stk_after == stk_before - Decimal("1")

        # Verify pure product sale -> concepto_arca == 1
        v_prod = client.post("/api/ventas", headers=H, json={
            "tipo": "X",
            "items": [{"producto_id": p0["id"], "cantidad": "1"}],
            "pagos": [{"medio": "efectivo", "monto": str(pu_p0)}],
        })
        assert v_prod.status_code == 200 and v_prod.json()["venta"]["concepto_arca"] == 1
        print("  OK Venta mixta (concepto_arca=3) y solo producto (concepto_arca=1)")

        print("[4/6] Testing NC parcial de servicio manual (no toca stock)...")
        vs_det = client.get(f"/api/ventas/{vs['id']}").json()
        manual_vi = [it for it in vs_det["items"] if it["producto_id"] is None][0]
        nc = client.post("/api/ventas/devolucion", headers=H, json={
            "venta_id": vs["id"],
            "items": [{"venta_item_id": manual_vi["id"], "cantidad": "0.5"}],
            "destino": "efectivo",
            "motivo": "Ajuste horas de corte",
        })
        assert nc.status_code == 200, nc.text
        nc_obj = nc.json()["nc"]
        assert nc_obj["concepto_arca"] == 2
        assert Decimal(nc_obj["total"]) == Decimal("3000.00")
        print("  OK NC parcial sobre servicio manual sin tocar stock")

        print("[5/6] Testing validaciones negativas de items manuales...")
        # Description too short (< 3 chars)
        assert client.post("/api/ventas", headers=H, json={
            "tipo": "B", "items": [{"producto_id": None, "es_servicio": True, "descripcion": "AB", "cantidad": "1", "precio_unitario": "1000"}],
            "pagos": [{"medio": "efectivo", "monto": "1000"}],
        }).status_code == 400
        # Description > 250 chars
        assert client.post("/api/ventas", headers=H, json={
            "tipo": "B", "items": [{"producto_id": None, "es_servicio": True, "descripcion": "X" * 260, "cantidad": "1", "precio_unitario": "1000"}],
            "pagos": [{"medio": "efectivo", "monto": "1000"}],
        }).status_code == 400
        # Invalid unit
        assert client.post("/api/ventas", headers=H, json={
            "tipo": "B", "items": [{"producto_id": None, "es_servicio": True, "descripcion": "Servicio test", "unidad": "INVALIDA", "cantidad": "1", "precio_unitario": "1000"}],
            "pagos": [{"medio": "efectivo", "monto": "1000"}],
        }).status_code == 400
        # Price <= 0 / letters / invalid IVA
        assert client.post("/api/ventas", headers=H, json={
            "tipo": "B", "items": [{"producto_id": None, "es_servicio": True, "descripcion": "Servicio test", "cantidad": "1", "precio_unitario": "0"}],
            "pagos": [{"medio": "efectivo", "monto": "0"}],
        }).status_code == 400
        assert client.post("/api/ventas", headers=H, json={
            "tipo": "B", "items": [{"producto_id": None, "es_servicio": True, "descripcion": "Servicio test", "cantidad": "1", "precio_unitario": "abc"}],
            "pagos": [{"medio": "efectivo", "monto": "100"}],
        }).status_code == 400
        assert client.post("/api/ventas", headers=H, json={
            "tipo": "B", "items": [{"producto_id": None, "es_servicio": True, "descripcion": "Servicio test", "cantidad": "1", "precio_unitario": "1000", "iva_alicuota": "13"}],
            "pagos": [{"medio": "efectivo", "monto": "1000"}],
        }).status_code == 400
        print("  OK validaciones negativas (cero 500)")

        print("[6/7] Verifying zero stray USD labels on operational UI pages...")
        for pg in ["/dashboard", "/pos", "/pos-movil", "/productos", "/compras", "/compras/escanear", "/inventario", "/admin"]:
            resp = client.get(pg)
            assert resp.status_code == 200, pg
            assert "Cotización USD" not in resp.text and "Cotización Dólar" not in resp.text and "USD:" not in resp.text, f"Found USD label in {pg}"
        print("  OK cero textos USD en pantallas operativas")

        print("[7/7] Testing accent-free multi-word ranked POS search & IVA 0% manual service...")
        # Create test products with accents, numbers, brands & categories
        r_p1 = client.post("/api/productos", headers=H, json={
            "codigo": "TOR-35M", "codigo_barras": "7798880000351", "nombre": "Tornillo Madera Autoperforante 35mm",
            "unidad": "U", "stock": "100", "costo_neto": "10", "precio_l1": "25", "iva_alicuota": "21",
        })
        assert r_p1.status_code == 200, r_p1.text
        r_p2 = client.post("/api/productos", headers=H, json={
            "codigo": "CAB-25E", "codigo_barras": "7798880000252", "nombre": "Cable Unipolar 2.5mm Eléctrico Normalizado",
            "unidad": "M", "permite_decimal": 1, "stock": "200", "costo_neto": "400", "precio_l1": "850", "iva_alicuota": "21",
        })
        assert r_p2.status_code == 200, r_p2.text
        r_p3 = client.post("/api/productos", headers=H, json={
            "codigo": "CLA-2P", "nombre": "Clavo Punta París 2 Pulgadas",
            "unidad": "KG", "permite_decimal": 1, "stock": "50", "costo_neto": "1200", "precio_l1": "2400", "iva_alicuota": "21",
        })
        assert r_p3.status_code == 200, r_p3.text

        # Multi-word out-of-order search
        s1 = client.get("/api/productos/buscar-pos?q=tornillo%2035%20madera").json()
        assert any(it["codigo"] == "TOR-35M" for it in s1["items"]), s1
        # Accent-free + decimal search
        s2 = client.get("/api/productos/buscar-pos?q=cable%202.5%20electrico").json()
        assert any(it["codigo"] == "CAB-25E" for it in s2["items"]), s2
        # Accent-free clavo paris 2
        s3 = client.get("/api/productos/buscar-pos?q=clavo%20paris%202").json()
        assert any(it["codigo"] == "CLA-2P" for it in s3["items"]), s3
        # Exact barcode match has exact_match=True and ranks #1
        s_ex = client.get("/api/productos/buscar-pos?q=7798880000252").json()
        assert s_ex["exact_match"] is True and s_ex["items"][0]["codigo"] == "CAB-25E", s_ex
        # Prefix code priority
        s_pre = client.get("/api/productos/buscar-pos?q=CAB-25").json()
        assert s_pre["items"][0]["codigo"] == "CAB-25E", s_pre
        assert len(s_pre["items"]) <= 15

        # Manual service with IVA 0% stays 0%
        v0 = client.post("/api/ventas", headers=H, json={
            "tipo": "B",
            "items": [{
                "producto_id": None, "es_servicio": True, "codigo": "SERV",
                "descripcion": "Servicio exento / sin IVA 0%", "unidad": "SERV",
                "cantidad": "1", "precio_unitario": "5000.00", "iva_alicuota": "0",
            }],
            "pagos": [{"medio": "efectivo", "monto": "5000.00"}],
        })
        assert v0.status_code == 200, v0.text
        v0_det = client.get(f"/api/ventas/{v0.json()['venta']['id']}").json()
        assert v0_det["venta"]["concepto_arca"] == 2
        assert v0_det["items"][0]["iva_alicuota"] == "0" or float(v0_det["items"][0]["iva_alicuota"]) == 0.0
        assert float(v0_det["venta"]["iva_contenido"]) == 0.0
        # Verify /api/pos/cache fast in-memory snapshot (Consumidor Final first + products + services)
        pc = client.get("/api/pos/cache")
        assert pc.status_code == 200, pc.text
        pcd = pc.json()
        assert len(pcd["clientes"]) >= 1 and pcd["clientes"][0]["nombre"] == "Consumidor Final", pcd["clientes"][:2]
        assert any(it["codigo"] == "CAB-25E" for it in pcd["productos"]), pcd["productos"][:3]
        assert any(it["codigo"] == "SERV-FLETE" and it["es_servicio"] is True for it in pcd["productos"])
        print("  OK busqueda multi-palabra sin acentos + prioridad + /api/pos/cache + servicio manual IVA 0%")

    print("\nALL ARS + SERVICIOS + MANUAL ITEMS + SMART SEARCH TESTS PASSED 100%!")


if __name__ == "__main__":
    run_tests()
