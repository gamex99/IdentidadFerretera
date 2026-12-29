# IdentidadFerretera — Arquitectura, Seguridad y Despliegue en Producción

> *ERP & POS liviano Open Source para ferreterías en Argentina, 100% en ARS y listo para ARCA.*

Documentación técnica para desarrolladores y administradores de sistemas que quieran entender el funcionamiento interno, contribuir o desplegar **IdentidadFerretera** en un servidor Linux liviano (incluso VPS de 1 OCPU y 1 GB de RAM).

---

## 1. Arquitectura general

El sistema sigue una arquitectura monolítica modular **server-rendered + API JSON** diseñada para minimizar latencia, complejidad operativa y consumo de memoria:

- **Backend:** Python 3.8+ con **FastAPI** y **Uvicorn** (`--workers 1`).
- **Base de datos:** **SQLite 3** en modo **WAL** (`journal_mode=WAL`, `busy_timeout=5000`, `synchronous=NORMAL`, `foreign_keys=ON`).
- **Frontend:** Plantillas **Jinja2** + CSS propio modular (`app/static/css/app.css`) + JavaScript vanilla sin bundlers (`app/static/js/app.js`), Chart.js en Dashboard y soporte **PWA** (`app/static/manifest.json`).
- **PDFs y Etiquetas:** `fpdf2` (A4 estilo ARCA, tickets térmicos 80 mm, recibos, OP, Cierre Z, actas de inventario), `qrcode` y `python-barcode`.
- **Importación/Exportación:** `openpyxl` (`.xlsx`) y `csv` estándar con sanitización anti CSV Injection.
- **OCR de facturas:** `Pillow` (compresión/rotación EXIF) + `pypdf` + `tesseract-ocr-spa` CLI bajo demanda (timeout 20 s, 0 MB residentes) o Vision API externa opcional.

---

## 2. Modelo de datos (40 tablas SQLite WAL)

El esquema completo y las migraciones aditivas viven en `app/db.py` (`init_db()` se ejecuta en el evento `startup` de FastAPI):

| Dominio | Tablas |
| --- | --- |
| **Sistema y Seguridad** | `usuarios`, `sesiones_log`, `auditoria`, `configuracion`, `numeradores` |
| **Catálogo y Stock** | `categorias`, `marcas`, `ubicaciones`, `productos`, `producto_presentaciones`, `movimientos_stock`, `listas_precio_historial` |
| **Clientes y Cta. Cte.** | `clientes`, `cc_clientes`, `recibos_cobranza`, `recibo_imputaciones`, `recibo_medios` |
| **Ventas y Mostrador** | `ventas`, `venta_items`, `venta_pagos`, `vouchers` |
| **Proveedores y Compras** | `proveedores`, `compras`, `compra_items`, `cc_proveedores`, `ordenes_pago`, `op_imputaciones`, `op_medios`, `compra_adjuntos` |
| **Caja y Tesorería** | `caja_turnos`, `caja_movimientos`, `cuentas_tesoreria`, `tesoreria_movimientos`, `cheques` |
| **Inventario Físico** | `inventario_sesiones`, `inventario_conteos` |
| **Contabilidad y Fiscal** | `plan_cuentas`, `asientos`, `asiento_items`, `arca_log` |

### Garantías financieras y de concurrencia
- **Cero punto flotante (`float`) en cálculos:** todos los importes, cantidades, márgenes, IVA, percepciones, stock y saldos se calculan en el servidor usando `decimal.Decimal` (`app/money.py`).
- **Transacciones atómicas `BEGIN IMMEDIATE`:** todas las operaciones críticas (confirmar venta, numeración correlativa `nro_cbte`, descuento de stock, devoluciones/NC, cobranzas, compras, cierre de inventario) corren dentro de `atomic_tx()` con `BEGIN IMMEDIATE`, evitando duplicación de numeradores o stock inconsistente bajo peticiones concurrentes.
- **Idempotencia fiscal:** `ventas.external_ref` posee restricción `UNIQUE` para evitar doble emisión.

---

## 3. Seguridad y validaciones

1. **Autenticación y sesiones (`app/auth.py`):**
   - Contraseñas hasheadas con `bcrypt`.
   - Cookies firmadas con `itsdangerous.URLSafeTimedSerializer`, `HttpOnly`, `SameSite=Lax` y `Secure` configurable (`COOKIE_SECURE=true` en HTTPS).
   - **Rate limit** en `/login`: ventana deslizante (6 intentos fallidos cada 5 minutos por IP).
   - **Expiración por inactividad** configurable en `/admin` (`session_idle_minutes`) + **revocación inmediata** de sesiones al cambiar contraseña (`usuarios.token_version`).
2. **CSRF y RBAC:**
   - Todas las operaciones mutantes (`POST`, `PUT`, `PATCH`, `DELETE`) exigen el header `X-CSRF-Token` validado contra el token de la sesión.
   - Control de acceso por roles (`admin`, `encargado`, `cajero`) tanto en vistas HTML como en endpoints JSON.
3. **Validación estricta de entrada (`app/validators.py`):**
   - **CUIT/CUIL:** normalización + validación matemática de dígito verificador (**Módulo 11**).
   - **DNI:** 7 u 8 dígitos (excepto Consumidor Final `0` / `00000000`).
   - **Alícuotas IVA:** solo valores válidos ARCA (`0`, `2.5`, `5`, `10.5`, `21`, `27`).
   - **Cantidades enteras vs. decimales:** si `permite_decimal = 0`, el backend rechaza decimales en ventas, compras, ajustes e inventario.
   - **Prevención de XSS y CSV Injection:** escape estricto en frontend (`escapeHtml()` / `textContent`) y neutralización de celdas que comienzan con `=`, `+`, `-`, `@` en exportaciones CSV.
4. **Uploads seguros:**
   - Verificación de extensión, tamaño máximo (5 MB imágenes / 10 MB facturas) y **magic bytes** reales del archivo.
   - Almacenamiento fuera del webroot con nombres UUID y permisos `600`; los adjuntos de compras solo se sirven por `GET /api/compras/adjuntos/{id}` con autenticación y RBAC (`admin`/`encargado`).

---

## 4. Despliegue en Producción (VPS Ubuntu 20.04/22.04/24.04 — 1 GB RAM)

### Paso 1: Paquetes del sistema

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip nginx sqlite3 tesseract-ocr tesseract-ocr-spa
```

### Paso 2: Estructura de directorios y entorno virtual

```bash
sudo mkdir -p /opt/ferreteria/{data,backups,uploads/compras,certs,ta,pdfs}
sudo chown -R $USER:$USER /opt/ferreteria
chmod 700 /opt/ferreteria/certs /opt/ferreteria/ta /opt/ferreteria/uploads/compras

# Copiar el código del repositorio en /opt/ferreteria
cp -r app scripts requirements.txt .env.example /opt/ferreteria/

cd /opt/ferreteria
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
```

### Paso 3: Archivo `.env` protegido

```bash
cp /opt/ferreteria/.env.example /opt/ferreteria/.env
chmod 600 /opt/ferreteria/.env
```

Editá `/opt/ferreteria/.env` con:
- `FERRETERIA_BASE_DIR=/opt/ferreteria`
- `SECRET_KEY=<clave aleatoria de 48+ bytes>`
- `ADMIN_DEFAULT_PASS=<clave fuerte inicial>`
- `COOKIE_SECURE=true` *(cuando actives HTTPS)*
- `FERRETERIA_BACKUP_DIR=/home/<usuario>/backups_ferreteria_db`
- Opcionales: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `OCR_PROVIDER`, `OCR_API_KEY`.

### Paso 4: Servicio `systemd` (`/etc/systemd/system/ferreteria.service`)

```ini
[Unit]
Description=IdentidadFerretera (FastAPI + SQLite WAL)
After=network.target

[Service]
Type=simple
User=ubuntu
Group=ubuntu
WorkingDirectory=/opt/ferreteria
EnvironmentFile=/opt/ferreteria/.env
ExecStart=/opt/ferreteria/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --proxy-headers
Restart=always
RestartSec=3
MemoryMax=192M
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Habilitar e iniciar:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ferreteria.service
sudo systemctl status ferreteria.service
```

> Uvicorn escucha exclusivamente en `127.0.0.1:8000` (nunca expuesto directamente a Internet).

### Paso 5: Nginx como proxy inverso (`/etc/nginx/sites-available/ferreteria`)

```nginx
server {
    listen 80;
    server_name _;

    client_max_body_size 12m;

    add_header X-Frame-Options "SAMEORIGIN" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header Referrer-Policy "strict-origin-when-cross-origin" always;
    add_header Permissions-Policy "geolocation=(), microphone=(), camera=(self)" always;

    # Bloquear acceso a dotfiles (.env, .git, etc.)
    location ~ /\. {
        deny all;
        return 404;
    }

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 60s;
    }
}
```

Activar el sitio:

```bash
sudo ln -sf /etc/nginx/sites-available/ferreteria /etc/nginx/sites-enabled/ferreteria
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
```

### Paso 6: Activar HTTPS (recomendado y obligatorio para cámara móvil)

Los navegadores requieren **HTTPS** (`window.isSecureContext === true`) para habilitar el escáner de códigos de barras con la cámara en `/pos-movil` e `/inventario`:

- **Opción A — Certbot (si tenés dominio propio apuntando al VPS):**
  ```bash
  sudo apt install -y certbot python3-certbot-nginx
  sudo certbot --nginx -d erp.tudominio.com
  ```
- **Opción B — Cloudflare Tunnel (`cloudflared`, sin abrir puertos entrantes):**
  Configurá un túnel hacia `http://127.0.0.1:80` o `http://127.0.0.1:8000`.

Luego cambiá `COOKIE_SECURE=true` en `/opt/ferreteria/.env` y reiniciá el servicio:

```bash
sudo systemctl restart ferreteria.service
```

### Paso 7: Backup diario automático y alertas Telegram (`cron`)

Agregá esta entrada con `crontab -e` para ejecutar el backup WAL-safe (retención 14 días), limpieza de PDFs temporales, rotación de logs y alertas Telegram a las 03:15 hs:

```cron
15 3 * * * /opt/ferreteria/.venv/bin/python /opt/ferreteria/scripts/daily_backup_and_alerts.py >> /opt/ferreteria/backups/cron.log 2>&1
```

---

## 5. Activación de OCR con Vision API (opcional)

Por defecto, `/compras/escanear` funciona **100 % local y gratis** (`OCR_PROVIDER=local`) usando `pypdf` y `tesseract-ocr-spa`. Si procesás muchas fotos arrugadas o complejas y querés mayor precisión sin consumir RAM en el VPS, configurá en `.env`:

```env
# Ejemplo con OpenRouter, OpenAI o Gemini
OCR_PROVIDER=gemini
OCR_API_KEY=tu_api_key
OCR_MODEL=gemini-2.0-flash
```

Reiniciá `ferreteria.service` para aplicar el cambio.

---

## 6. Preparación para Facturación Electrónica ARCA (`arca_arg`)

El archivo `app/arca_adapter.py` ya arma el payload compatible con **WSFEv1**:
- **RG 5616:** `CondicionIVAReceptorId` obligatorio (`RI=1`, `EX=4`, `CF=5`, `MT=6`, `NR=7`).
- **Ley 27.743:** bloque `TransparenciaFiscalLey27743` (`IVAContenido`) en Factura B.
- **Concepto automático:** `Concepto` = `1` (Productos), `2` (Servicios) o `3` (Productos y Servicios).
- **Códigos de comprobante:** `001` (A), `006` (B), `011` (C), `051` (A con leyenda/CBU sin Factura M), más Notas de Crédito/Débito con `CbtesAsoc`.
- **Directorios seguros:** `/opt/ferreteria/certs/` y `/opt/ferreteria/ta/` con permisos `700` para certificados y caché del Ticket de Acceso (WSAA).

Por seguridad, el sistema bloquea la emisión real mediante `PROD=False` en `.env` y `ARCA_PROD = False` en `app/config.py`. Cuando decidas pasar a homologación/producción fiscal:
1. Instalá el cliente `arca_arg` en el entorno virtual.
2. Cargá tu certificado `.crt` y clave privada `.key` en `/opt/ferreteria/certs/` (`chmod 600`).
3. Implementá la llamada WSAA/WSFE dentro de `authorize_comprobante()` en `app/arca_adapter.py`.
4. Probá exhaustivamente en **homologación** antes de habilitar `PROD=True` y `ARCA_PROD = True`.
