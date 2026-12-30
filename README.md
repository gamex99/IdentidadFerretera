# IdentidadFerretera

**ERP & POS liviano Open Source para ferreterías en Argentina, 100% en ARS y listo para ARCA.**

Sistema web de gestión comercial y punto de venta diseñado para ferreterías, corralones, casas de electricidad, pinturerías y comercios minoristas/mayoristas. Es **ultrarrápido en mostrador**, **100 % operable desde celular (PWA)** y **extremadamente liviano** (~65 MiB de RAM en producción sobre **FastAPI + SQLite WAL**, sin Redis, Celery ni motores pesados).

![Python](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?logo=fastapi&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-WAL%20Mode-003B57?logo=sqlite&logoColor=white)
![Moneda](https://img.shields.io/badge/Moneda-ARS%20(%24)-10B981)
![Licencia](https://img.shields.io/badge/Licencia-MIT-blue)

---

## Características principales

### Mostrador y Ventas (PC + Celular PWA)
- **Mostrador de escritorio (`/pos`):** pantalla completa `100dvh` sin scroll vertical, botonera lateral compacta de 2 columnas (sin recortes en `1280×720` y `1366×768`), atajos reales de teclado (`F2`, `F4`–`F12`, `Shift+F2`, `Shift+F5`, `Shift+F11`), grilla densa editable inline, cobro único o mixto, vuelto automático, recargos por medio de pago, botón rápido de `Presupuesto`, reservas/recuperación de tickets y **cambio rápido de cajero sin perder el carrito**.
- **Buscadores ultrarrápidos en memoria (0 ms por tecla):** al abrir `/pos` o `/pos-movil` se precarga el catálogo y la cartera de clientes vía `GET /api/pos/cache` con normalización sin tildes en memoria y refresco silencioso tras cada venta o alta rápida:
  - **Cliente:** arranca en *Consumidor Final*, limpia el campo al hacer clic/foco abriendo la lista completa, filtra en 0 ms y restaura el cliente anterior si cancelás con `Esc` o clic afuera.
  - **Productos:** despliega al hacer clic/foco (límite 60 ítems en DOM + contador), filtra multi-palabra sin tildes (código, barras, nombre, marca, categoría) y suma directo al carrito con `↑`/`↓` + `Enter`, clic o lector de código de barras exacto.
- **Apertura y Cierre diario obligatorio de Caja:** bloqueo estricto en backend (`HTTP 409`) para ventas, cobranzas y movimientos cuando la caja está cerrada o quedó un turno abierto de un día anterior (`CAJA_DIA_ANTERIOR`, exigiendo **Cierre Z** en zona horaria `America/Argentina/Buenos_Aires`). Permite consultar precios (`F2`) y emitir Presupuestos sin caja abierta.
- **Mostrador móvil PWA (`/pos-movil`):** interfaz táctil para operar con una mano desde el celular con la misma búsqueda instantánea en memoria (0 ms), instalable en pantalla de inicio (`manifest.json`), escáner de código de barras con cámara (`BarcodeDetector` bajo HTTPS), venta por cantidad decimal o por importe en `$` y envío directo del comprobante por **WhatsApp (`wa.me`)**.
- **Productos, Servicios e Ítems Manuales:**
  - Soporte nativo para **servicios de catálogo** (flete, corte a medida, mano de obra) que no mueven ni validan stock.
  - Botón **`+ Servicio / Manual [F4]`** para agregar conceptos al vuelo sin crearlos en catálogo.
  - **Descripción editable** en cada renglón del carrito (hasta 250 caracteres) que se imprime tal cual en PDF A4 y ticket 80 mm.
  - Cálculo automático de `concepto_arca` (`1` Productos, `2` Servicios, `3` Productos y Servicios).
- **Devoluciones y Notas de Crédito (`F10`):** parciales o totales, devolviendo stock solo en mercadería (nunca en servicios/manuales) y generando reintegro, voucher o crédito en Cuenta Corriente.

### Stock, Catálogo e Inventario Físico
- **Catálogo ferretero (`/productos`):** rubros, marcas, ubicaciones en estantería, unidades (`U`, `M`, `KG`, `L`, `CJA`, `BOL`, `PAQ`), cantidades decimales por artículo, **presentaciones** (caja/rollo con factor de conversión y código de barras propio) y 3 listas de precios en **ARS**.
- **Herramientas masivas:** importación **Excel/CSV con vista previa y validación fila por fila**, actualización masiva de precios por porcentaje (por rubro/marca/proveedor) con **reversión en 1 clic**, sugerencia automática de reposición y **generador de etiquetas con código de barras** (A4 y 58/80 mm).
- **Toma de Inventario Físico (`/inventario`):** sesiones por alcance (total, rubro, ubicación o proveedor), conteo desde PC o celular en modo **Sumar** o **Reemplazar**, conciliación con impacto neto valorizado a costo, actualización atómica de stock y exportación de **Acta de Inventario en PDF y CSV/XLSX**.

### Clientes, Proveedores, Compras con OCR y Tesorería
- **Clientes y Cuentas Corrientes (`/clientes`):** control de límite de crédito (con override auditado para `admin`/`encargado`), antigüedad de deuda (`0-30` / `31-60` / `+60` días), cálculo de intereses por mora, imputación parcial/total de cobros a comprobantes, recibos PDF y aviso por WhatsApp.
- **Proveedores y Compras (`/compras`):** carga de facturas/remitos con percepciones y retenciones, conversión automática de presentaciones, actualización de stock y costo en ARS, Cta. Cte. de proveedores y **Órdenes de Pago** (incluyendo endoso de cheques en cartera).
- **Escaneo de Facturas por Foto / PDF (`/compras/escanear`):** vista dividida lado a lado (visor con zoom y rotación + formulario editable), compresión automática de imágenes, **extracción local gratuita** (`pypdf` + `tesseract-ocr-spa`) o **Vision API opcional** (`OpenRouter` / `OpenAI` / `Gemini`), y **auto-match** por CUIT de proveedor y códigos/similitud de productos.
- **Tesorería y Cheques (`/tesoreria`):** múltiples cuentas (Caja, Bancos, Mercado Pago), transferencias internas, conciliación, cartera de cheques (`en_cartera`, `depositado`, `endosado`, `cobrado`, `rechazado`) y alertas de vencimiento.

### PDFs Comerciales, Fiscal ARCA y Reportes
- **Comprobantes PDF con vista previa embebida:**
  - **Factura A4 estilo oficial ARCA** (`ORIGINAL` + `DUPLICADO` opcional, letra centrada `A`/`B`/`C`/`X`, `COD. 001/006/011`, bloque Emisor/Comprobante/Receptor, **IVA Contenido Ley 27.743** en Factura B, código QR y CAE).
  - **Ticket térmico 80 mm**, Presupuesto, Remito X, Recibo de Cobranza, Orden de Pago, Cierre Z y Acta de Inventario.
- **Integración ARCA (WSFEv1 — Homologación lista):** arranca en modo `interno`/`mock` (`PROD=False`) e incluye cliente SOAP liviano en `app/arca_adapter.py` compatible con **ARCA Homologación (`homologacion`)** (`WSAA LoginCms` + caché TA 12 h, `FEDummy`, `FEParamGetPtosVenta`, `FECompUltimoAutorizado`, `FECAESolicitar`, RG 5616 `CondicionIVAReceptorId`, Ley 27.743 `IVA Contenido`, QR oficial RG 4892, botón **Probar conexión ARCA (FEDummy)** en `/admin` e idempotencia por `external_ref`). Producción permanece bloqueada mientras `PROD=False`.
- **Reportes y Contabilidad opcional (`/reportes`):** dashboard ejecutivo con gráficos Chart.js, rentabilidad por rubro/marca/vendedor, exportación de **Libro IVA Ventas y Compras (CSV/XLSX)** y contabilidad por partida doble opcional (`Libro Diario`, `Balance de Sumas y Saldos` y `Estado de Resultados`).

### Seguridad y Diseño de Producción
- Autenticación obligatoria en todas las rutas, contraseñas con **bcrypt**, sesiones firmadas `HttpOnly` + `SameSite=Lax` (`itsdangerous`), expiración por inactividad configurable e invalidación global al cambiar contraseña (`token_version`).
- Protección **CSRF**, rate limit en `/login`, **RBAC** (`admin`, `encargado`, `cajero`), SQL 100 % parametrizado, prevención de **XSS** (`escapeHtml()` / `textContent`) y prevención de **CSV Injection**.
- Cálculos monetarios 100 % en el servidor con `Decimal`, numeración correlativa y stock bajo transacciones atómicas `BEGIN IMMEDIATE` en **SQLite WAL**.
- Validaciones estrictas: **CUIT con dígito verificador Módulo 11**, DNI, alícuotas IVA ARCA válidas, validación de *magic bytes* en uploads y almacenamiento fuera del webroot.
- Modo **Claro / Oscuro** persistente, buscador global rápido (`Ctrl+K`) y diseño responsive completo en todas las pantallas.

---

## Requisitos

- **Python:** 3.8 o superior (probado en Python 3.8.10 y 3.10+)
- **RAM recomendada:** desde **256 MiB libres** (funciona cómodamente en VPS de 1 GB RAM)
- **Sistema operativo:** Linux (Ubuntu/Debian recomendado para producción), macOS o Windows (desarrollo local)
- **Opcional para OCR local de fotos de facturas:** `tesseract-ocr` + `tesseract-ocr-spa`

---

## Preparación inicial (archivos ignorados por Git)

Por seguridad, el repositorio **no incluye** variables privadas, bases de datos, backups, archivos subidos ni certificados fiscales (todos están listados en `.gitignore`). Al clonar el proyecto por primera vez:

1. **Crear `.env` desde la plantilla:**
   ```bash
   cp .env.example .env
   ```
   Definí al menos `SECRET_KEY` (clave aleatoria de 48+ caracteres) y `ADMIN_DEFAULT_PASS`. En desarrollo local dejá `FERRETERIA_BASE_DIR=.` (en Linux/producción usá `chmod 600 .env`).
2. **Crear las carpetas de runtime:**
   - **Linux / macOS:**
     ```bash
     mkdir -p data backups uploads/compras certs ta pdfs
     chmod 700 certs ta uploads/compras
     ```
   - **Windows (PowerShell):**
     ```powershell
     New-Item -ItemType Directory -Force data, backups, uploads\compras, certs, ta, pdfs | Out-Null
     ```
3. **Base de datos SQLite automática:** no hace falta correr scripts SQL manuales. Al iniciar el servidor por primera vez, `init_db()` crea `data/ferreteria.db` en modo **WAL** con sus 40 tablas e índices, el usuario administrador configurado en `.env`, el cliente *Consumidor Final*, cuentas de tesorería, plan de cuentas base y 10 productos de ejemplo (editables/eliminables).
4. **Certificados digitales ARCA (opcionales):** las carpetas `certs/` y `ta/` pueden permanecer vacías. El sistema opera por defecto en modo `interno`/`mock` (`PROD=False`) y **no requiere certificados ARCA** hasta que decidas habilitar facturación electrónica en homologación o producción.

---

## Instalación rápida (Desarrollo local)

### 1. Clonar el repositorio

```bash
git clone https://github.com/gamex99/IdentidadFerretera.git
cd IdentidadFerretera
```

### 2. Crear entorno virtual e instalar dependencias

**En Linux / macOS:**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

**En Windows (PowerShell):**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### 3. Preparar `.env` y carpetas de runtime

Seguí los pasos de la sección **[Preparación inicial (archivos ignorados por Git)](#preparación-inicial-archivos-ignorados-por-git)**. Podés generar una `SECRET_KEY` segura con:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

### 4. Iniciar el servidor

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

### 5. Ingresar al sistema

Abrí el navegador en:

```text
http://127.0.0.1:8000/login
```

Verificá el estado de salud del backend en `http://127.0.0.1:8000/api/health` (devuelve `{"status": "ok"}`).

---

## Variables de entorno (`.env`)

| Variable | Obligatoria | Default | Descripción |
| --- | :---: | --- | --- |
| `FERRETERIA_BASE_DIR` | Sí | `/opt/ferreteria` | Carpeta raíz donde viven `app/`, `data/`, `uploads/`, `backups/`, `pdfs/`, `certs/` y `ta/`. Usar `.` en local. |
| `FERRETERIA_DB_PATH` | No | `<BASE_DIR>/data/ferreteria.db` | Ruta personalizada al archivo SQLite. |
| `SECRET_KEY` | Sí | *(dev fallback)* | Clave criptográfica para firmar cookies de sesión (`itsdangerous`). **Cambiar siempre en producción.** |
| `SESSION_COOKIE_NAME` | No | `ferreteria_session` | Nombre de la cookie de sesión. |
| `SESSION_MAX_AGE` | No | `43200` | Duración máxima absoluta de sesión en segundos (12 horas). |
| `COOKIE_SECURE` | No | `false` | Poner en `true` al servir sobre **HTTPS**. |
| `ADMIN_DEFAULT_USER` | No | `admin` | Usuario inicial creado en el primer arranque. |
| `ADMIN_DEFAULT_PASS` | Sí (1.er inicio) | *(aleatoria)* | Contraseña inicial del usuario `admin` (se hashea con `bcrypt`). Cambiar tras el primer login. |
| `PROD` | No | `False` | Interruptor de producción fiscal. Mantener en `False` para operar en modo `interno`/`mock`/`homologacion`. |
| `ARCA_MODO` | No | `interno` | Modo fiscal por defecto: `interno`, `mock` o `homologacion` (testing real ARCA con `PROD=False`). |
| `ARCA_CUIT` | No | *(vacío)* | CUIT de 11 dígitos del emisor para WSAA/WSFEv1 en homologación/producción. |
| `ARCA_CERT_PATH` | No | *(vacío)* | Ruta al certificado `.crt` emitido por WSASS (permisos `600`, fuera del repo). |
| `ARCA_KEY_PATH` | No | *(vacío)* | Ruta a la clave privada `.key` asociada al certificado (permisos `600`, fuera del repo). |
| `TELEGRAM_BOT_TOKEN` | No | *(vacío)* | Token de bot de Telegram para alertas diarias de cheques (48 h) y stock crítico. |
| `TELEGRAM_CHAT_ID` | No | *(vacío)* | `chat_id` destinatario de las alertas Telegram. |
| `FERRETERIA_BACKUP_DIR` | No | `<BASE_DIR>/backups` | Directorio destino para el script de backups diarios (`scripts/daily_backup_and_alerts.py`). |
| `OCR_PROVIDER` | No | `local` | Motor OCR en `/compras/escanear`: `local` (`pypdf` + `tesseract-ocr-spa`), `openrouter`, `openai` o `gemini`. |
| `OCR_API_KEY` | No | *(vacío)* | API key si usás un proveedor Vision externo. |
| `OCR_MODEL` | No | *(vacío)* | Modelo Vision opcional (ej. `gpt-4o-mini`, `gemini-2.0-flash`, etc.). |

---

## Roles y permisos (RBAC)

| Módulo / Ruta | `admin` | `encargado` | `cajero` |
| --- | :---: | :---: | :---: |
| Dashboard Ejecutivo (`/dashboard`) | Sí | Sí | Lectura |
| Mostrador PC (`/pos`) y Móvil (`/pos-movil`) | Sí | Sí | Sí |
| Productos & Stock (`/productos`) | Completo | Completo | Solo lectura |
| Clientes & Cta. Cte. (`/clientes`) | Completo | Completo | Cobranzas / consulta |
| Presupuestos y Remitos (`/documentos`) | Completo | Completo | Emisión / consulta |
| Toma de Inventario (`/inventario`) | Conteo + Conciliación | Conteo + Conciliación | Solo conteo |
| Proveedores y Compras (`/compras`) | Completo | Completo | No |
| Escanear Facturas (`/compras/escanear`) | Completo | Completo | No |
| Tesorería y Cheques (`/tesoreria`) | Completo | Completo | No |
| Reportes, Libros IVA y Contabilidad (`/reportes`) | Completo | Completo | No |
| Administración, Usuarios y Auditoría (`/admin`) | Completo | No | No |

---

## Atajos de teclado del Mostrador (`/pos`)

| Atajo | Acción |
| --- | --- |
| `Ctrl + K` | Buscador global rápido (productos, clientes y comprobantes desde cualquier pantalla) |
| `Enter` / `↑` `↓` | Seleccionar y agregar producto directo al carrito desde el buscador instantáneo (0 ms) |
| `F2` | **Consultar Precio** rápido en memoria (stock, listas 1/2/3 y ubicación) |
| `F4` | Agregar **Servicio / Ítem Manual** al carrito |
| `F5` | Agregar el producto seleccionado al carrito |
| `F6` | **Confirmar venta** (abre modal de cobro único/mixto, Cta. Cte., Presupuesto o Remito) |
| `F9` | Ver / reimprimir últimos comprobantes |
| `F10` | Devolución / Nota de Crédito (parcial o total) |
| `F11` | Retiro de efectivo de caja |
| `Shift + F11` | Ingreso de efectivo a caja |
| `F12` | Cobranza rápida de Cuenta Corriente |
| `Shift + F2` | Alta rápida de cliente |
| `Shift + F5` | Alta rápida de producto |
| `Clic en descripción` | Edición inline de la descripción del ítem (`Enter` guarda, `Esc` cancela) |

---

## Pruebas automatizadas

El proyecto incluye **4 suites automatizadas** que corren sobre bases SQLite temporales aisladas (sin tocar tu base de datos real):

```bash
# Suite de seguridad defensiva (guards 401/302, RBAC, CSRF, revocación logout, rate limit, uploads, XSS)
COOKIE_SECURE=false FERRETERIA_TESTING=1 python3 tests_security.py

# Suite núcleo (auth, RBAC, ventas, compras, Cta. Cte., NC, Cierre Z, IVA, contabilidad, PDFs)
COOKIE_SECURE=false FERRETERIA_TESTING=1 python3 tests_e2e.py

# Suite extendida (validaciones negativas/fuzz, concurrencia, /pos-movil, /inventario, OCR, bloqueo diario de caja)
COOKIE_SECURE=false FERRETERIA_TESTING=1 python3 tests_extended_e2e.py

# Suite ARS + Servicios + Ítems Manuales + Descripción Editable + Búsqueda inteligente + /api/pos/cache
COOKIE_SECURE=false FERRETERIA_TESTING=1 python3 tests_ars_servicios.py
```

---

## Documentación completa

- **[Guía de Uso Operativo (`docs/GUIA_USO.md`)](docs/GUIA_USO.md):** paso a paso de uso diario para cajeros, encargados y administradores en todos los módulos (PC y celular).
- **[Arquitectura, Seguridad y Despliegue en Producción (`docs/ARQUITECTURA_Y_DESPLIEGUE.md`)](docs/ARQUITECTURA_Y_DESPLIEGUE.md):** estructura interna, mapa de las 40 tablas SQLite WAL, configuración de `systemd` (`MemoryMax=192M`), `Nginx`, **HTTPS (Cloudflare Tunnel / Certbot)** para cámara móvil, backups automáticos por `cron`, OCR y guía de activación fiscal **ARCA (`arca_arg`)**.

---

## Estructura del repositorio

```text
.
├── app/
│   ├── main.py                # Punto de entrada FastAPI, startup y manejo global de errores
│   ├── config.py              # Configuración desde .env y límites de seguridad
│   ├── db.py                  # Esquema SQLite WAL (40 tablas), migraciones aditivas y seed
│   ├── auth.py                # bcrypt, cookies firmadas, CSRF, RBAC, rate limit y timeout
│   ├── money.py               # Aritmética financiera exacta con Decimal y formato ARS
│   ├── validators.py          # CUIT Módulo 11, DNI, alícuotas IVA, SKU, CSV Injection
│   ├── pdf_service.py         # Factura A4 estilo ARCA, Ticket 80 mm, Recibos, OP, Cierre Z, Actas
│   ├── labels_service.py      # Etiquetas con código de barras (A4 y 58/80 mm)
│   ├── ocr_service.py         # Extracción local (pypdf/tesseract) o Vision API + auto-match
│   ├── arca_adapter.py        # Adaptador WSFEv1 (RG 5616 + Ley 27.743, listo para arca_arg)
│   ├── accounting.py          # Asientos automáticos de partida doble (opcional)
│   ├── telegram_notify.py     # Notificaciones por Telegram Bot API
│   ├── routers/               # Endpoints API y páginas HTML por dominio
│   ├── templates/             # Vistas Jinja2 (PC + Mobile-first + PWA)
│   └── static/                # CSS (claro/oscuro + tarjetas móviles), JS y manifest.json
├── scripts/
│   └── daily_backup_and_alerts.py  # Backup SQLite WAL diario + limpieza + alertas Telegram
├── docs/
│   ├── GUIA_USO.md
│   └── ARQUITECTURA_Y_DESPLIEGUE.md
├── tests_e2e.py
├── tests_extended_e2e.py
├── tests_ars_servicios.py
├── requirements.txt
├── .env.example
├── .gitignore
└── LICENSE
```

---

## Aviso fiscal y contribuciones

- **IdentidadFerretera** se distribuye **en modo interno/mock (`PROD=False`)**. Antes de emitir comprobantes fiscales reales en Argentina, revisá la normativa vigente de **ARCA**, validá en ambiente de homologación con tu contador y configurá tus certificados digitales.
- Las contribuciones son bienvenidas: abrí un *Issue* o enviá un *Pull Request* asegurándote de correr las 3 suites de tests (`tests_e2e.py`, `tests_extended_e2e.py`, `tests_ars_servicios.py`) antes de proponer cambios.

## Contacto

¿Consultas, sugerencias, soporte o querés colaborar con **IdentidadFerretera**?
- **Email:** [facuparon@gmail.com](mailto:facuparon@gmail.com)
- **Repositorio / Issues:** [github.com/gamex99/IdentidadFerretera](https://github.com/gamex99/IdentidadFerretera)

## Licencia

Distribuido bajo licencia **MIT**. Consultá [LICENSE](LICENSE) para más información.
