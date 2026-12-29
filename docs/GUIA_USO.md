# IdentidadFerretera — Guía de Uso Operativo

> *ERP & POS liviano Open Source para ferreterías en Argentina, 100% en ARS y listo para ARCA.*

Esta guía explica cómo inicializar la operatoria del comercio y cómo usar cada módulo en el trabajo diario, tanto desde PC de mostrador como desde celular.

---

## 1. Primer ingreso y puesta en marcha

1. Ingresá en `/login` con el usuario `admin` y la contraseña definida en `.env` (`ADMIN_DEFAULT_PASS`).
2. Andá a **Admin & Config (`/admin`)**:
   - **Datos del comercio:** completá Razón Social, Nombre de Fantasía, CUIT (validado por Módulo 11), Ingresos Brutos, Inicio de Actividades, Condición frente al IVA del emisor, Domicilio, Teléfono y Punto de Venta.
   - **Logo:** subí una imagen PNG/JPG/WEBP (máx. 5 MB). Aparecerá en el login, en la barra lateral y en los PDFs A4.
   - **Recargos por medio de pago:** definí porcentajes automáticos (por ejemplo, `0%` en efectivo/débito/transferencia, `3.5%` en Mercado Pago, `10%` en tarjeta de crédito).
   - **Interés de mora mensual:** porcentaje aplicado al calcular intereses de Cuenta Corriente vencida.
   - **Permisos operativos:** podés activar o desactivar si el rol `cajero` puede editar el precio unitario de ítems de tipo servicio/manual (`cajero_edita_precio_servicio`), duplicado en PDF A4 (`pdf_duplicado`), timeout por inactividad (`session_idle_minutes`), contabilidad automática (`contabilidad_activa`) y alertas por Telegram.
   - **Usuarios:** creá usuarios individuales para cada `encargado` y `cajero`, y cambiá la contraseña inicial de `admin` (al cambiar contraseña se cierran automáticamente todas las sesiones previas de ese usuario).
3. En **Productos & Stock (`/productos`)**, revisá los 10 artículos de ejemplo cargados por el seed inicial: podés editarlos o desactivarlos para cargar tu catálogo real (manualmente o vía importación Excel/CSV).

---

## 2. Navegación general

- **Buscador global (`Ctrl + K`):** desde cualquier módulo (excepto login) podés presionar `Ctrl + K` para buscar al instante productos, clientes o comprobantes y saltar directo a ellos.
- **Modo Claro / Oscuro:** botón en la barra lateral/superior con preferencia persistente en el navegador.
- **Versión móvil responsive:** en pantallas de celular aparece una barra de navegación inferior fija (`Inicio`, `POS Móvil`, `Stock`, `Inventario`, `Menú`), tablas convertidas automáticamente en tarjetas legibles y modales adaptados a pantalla táctil.

---

## 3. Mostrador de Escritorio (`/pos`)

El mostrador está diseñado para operar sin mouse o con mínima fricción en jornadas intensas.

### Flujo de una venta paso a paso
1. **Apertura de Caja:** si todavía no hay un turno abierto, el sistema permite abrir caja indicando el monto inicial en efectivo.
2. **Seleccionar Cliente y Lista:** por defecto arranca en `Consumidor Final` y `Lista 1`. Al elegir un cliente con CUIT/Condición IVA, el sistema ajusta automáticamente la letra del comprobante (`A`, `B`, `C` o `X`), muestra su saldo de Cuenta Corriente y avisa si tiene deuda vencida.
3. **Cargar artículos:**
   - Escaneá el código de barras (el foco vuelve automáticamente al lector) o buscá por nombre/código interno.
   - Elegí la presentación (unidad o caja/rollo si el producto tiene presentaciones configuradas), cantidad (entera o decimal según el producto) y descuento por renglón si corresponde.
   - Presioná `Enter` o **`F5`** para sumar al carrito.
4. **Agregar Servicios o Ítems Manuales (`F4`):**
   - Tocá **`+ Servicio / Manual [F4]`** para cargar un concepto al instante sin crearlo en el catálogo (por ejemplo: *Flete obra zona norte*, *Corte de chapa a medida*, *Armado de tablero*).
   - Definí Descripción (3 a 250 caracteres), Tipo (`Servicio` o `Ítem manual sin stock`), Cantidad, Unidad (`U`, `HS`, `M`, `KG`, `SERV`), Precio unitario en ARS y Alícuota de IVA.
5. **Editar descripción o precio inline:**
   - Hacé clic en la descripción de **cualquier fila** del carrito para editarla en el lugar (`Enter` guarda, `Esc` cancela). Ese texto exacto saldrá impreso en la factura A4, ticket 80 mm, presupuesto o remito.
   - En ítems marcados con badge `SERV` o `MANUAL`, los usuarios habilitados pueden ajustar también el precio unitario directo en la grilla.
6. **Confirmar y Cobrar (`F6`):**
   - Elegí el tipo de operación: **Comprobante de venta**, **Presupuesto** o **Remito X**.
   - Seleccioná uno o varios medios de pago (**cobro mixto**: ej. parte en efectivo + parte en transferencia o tarjeta). El sistema calcula recargos financieros, vuelto en efectivo e **IVA Contenido (Ley 27.743)** en Factura B.
   - Si cobrás en **Cuenta Corriente**, valida que el cliente no sea `Consumidor Final` y que no supere su límite de crédito (un `admin` o `encargado` puede autorizar un override explícito que queda registrado en auditoría).
7. **Comprobante post-venta:** al confirmar se abre la **vista previa embebida del PDF** con botones para cambiar entre formato **80 mm** y **A4**, **Imprimir**, **Descargar PDF** o enviar por **WhatsApp**.

### Operaciones rápidas en mostrador
- **Reservar / Recuperar Ticket:** guardá un carrito en pausa mientras atendés a otro cliente y recuperalo en 1 clic.
- **Cambio rápido de cajero:** el botón de usuario en la barra superior permite cambiar al cajero activo ingresando solo su contraseña, **sin perder el carrito cargado**.
- **Devoluciones / Notas de Crédito (`F10`):** buscá la venta original, indicá cantidades a devolver (parcial o total) y elegí si el crédito se devuelve en efectivo, se emite como **Voucher** reutilizable o se acredita en Cuenta Corriente. Si el ítem devuelto es servicio o manual, no modifica stock.
- **Retiros (`F11`) e Ingresos (`Shift + F11`) de Caja:** registran movimientos manuales de efectivo dentro del turno actual.
- **Cobranza rápida (`F12`):** cobrá facturas pendientes de Cuenta Corriente sin salir del mostrador.
- **Control de Caja y Cierre Z:** arqueo con monto teórico vs. contado, cálculo automático de diferencia y generación de PDF de **Cierre Z**.

---

## 4. Mostrador Móvil PWA (`/pos-movil`)

Pensado para atender en el salón, depósito u obra desde el teléfono:

1. **Instalar como app (PWA):** abrí el sistema en Chrome (Android) o Safari (iOS) y elegí *"Agregar a pantalla de inicio"*.
2. **Escáner con cámara:** tocá **Escanear** en la barra inferior.
   - *Requisito del navegador:* los navegadores móviles solo habilitan la cámara (`getUserMedia`) sobre **HTTPS**. Si accedés por HTTP plano, la pantalla avisa de forma clara y podés seguir usando el buscador instantáneo o un lector Bluetooth.
3. **Carga rápida:** buscá o escaneá productos, agregá **`+ Servicio / Manual`**, tocá cualquier renglón del carrito para editar su descripción o precio, y cobrá con botones de billetes rápidos, transferencia, MP, tarjeta o Cta. Cte.
4. **Compartir por WhatsApp:** al finalizar una venta o presupuesto podés abrir la vista previa PDF y compartir el resumen en 1 toque.

---

## 5. Productos, Servicios y Stock (`/productos`)

- **Alta de Producto vs. Servicio:** elegí `Producto` o `Servicio` en el formulario. Al seleccionar `Servicio`, se ocultan los campos de stock, ubicación y presentaciones, y el artículo nunca disparará alertas de reposición ni aparecerá en tomas de inventario.
- **Precios en ARS:** cargá costo neto y márgenes para Listas 1, 2 y 3 (el servidor recalcula precios exactos con `Decimal`).
- **Presentaciones:** asociá empaques (ej. *Caja x 100 u.*, *Rollo x 50 m*) con su propio código de barras y factor de conversión.
- **Ajuste manual de stock e historial:** permite sumar/restar stock por rotura, merma o ingreso manual dejando trazabilidad en `movimientos_stock` (bloqueado para servicios).
- **Aumento masivo de precios:** aplicá un porcentaje sobre todos los productos o filtrando por rubro, marca o proveedor. Cada actualización queda guardada en `listas_precio_historial` con botón para **revertir**.
- **Importación Excel/CSV:** subí un archivo `.csv` o `.xlsx`, revisá la **vista previa y los errores fila por fila** antes de confirmar.
- **Etiquetas de código de barras:** seleccioná productos y generá planillas PDF listas para impresora **A4** o térmica **58/80 mm**.

---

## 6. Toma de Inventario Físico (`/inventario`)

1. Creá una **Nueva Sesión** eligiendo nombre y alcance (`Inventario Total`, `Por Rubro`, `Por Ubicación` o `Por Proveedor`). Los servicios se excluyen automáticamente.
2. Caminá por el depósito (PC o celular) escaneando o buscando artículos:
   - Modo **`Sumar al conteo`**: acumula unidades si encontrás el mismo producto en distintas estanterías.
   - Modo **`Reemplazar cantidad`**: fija el total contado exacto.
   - Respeta `permite_decimal` por artículo.
3. Filtrá entre *Pendientes*, *Ya contados* y *Con diferencias*.
4. **Conciliación y Cierre (`admin` / `encargado`):** muestra resumen de sobrantes, faltantes e **impacto valorizado neto en ARS a costo**. Al confirmar, actualiza el stock en una transacción atómica, registra los movimientos de tipo `inventario` y permite descargar el **Acta de Inventario en PDF o CSV/XLSX**.

---

## 7. Clientes y Cuentas Corrientes (`/clientes`)

- Alta/edición con validación real de **CUIT (Módulo 11)** o **DNI**, condición frente al IVA (RG 5616), lista default, límite de crédito y días de plazo.
- En el detalle de cada cliente ves:
  - Movimientos `Debe / Haber / Saldo`.
  - **Antigüedad de deuda** (`0–30`, `31–60` y `+60 días`).
  - Cálculo de **intereses por mora** según la tasa mensual configurada en `/admin`.
  - **Registrar Cobranza:** imputá un pago (único o mixto) contra una o varias facturas pendientes, emití **Recibo PDF** y enviá el estado de cuenta por WhatsApp o CSV.

---

## 8. Proveedores, Compras y Escaneo de Facturas (`/compras` y `/compras/escanear`)

### Carga manual (`/compras`)
- Registrá proveedores, facturas/remitos de compra (con neto, IVA, percepciones IIBB/IVA y retenciones), conversión de presentaciones y actualización automática de stock y costo neto en ARS.
- Emití **Órdenes de Pago** imputadas a comprobantes pendientes de proveedores, pudiendo pagar con Caja, Banco, Mercado Pago o **endosando cheques de terceros en cartera**.

### Carga asistida por Foto o PDF (`/compras/escanear`)
1. Sacá una foto desde el celular o subí una imagen/PDF de la factura (máx. 10 MB; JPG, PNG, WEBP o PDF).
2. El sistema valida los *magic bytes*, comprime la imagen automáticamente y extrae encabezado e ítems usando:
   - **Modo local (gratis):** `pypdf` para PDFs digitales o `tesseract-ocr-spa` para fotos.
   - **Vision API (opcional):** si configuraste `OCR_PROVIDER` + `OCR_API_KEY` en `.env`.
3. En la pantalla dividida (**imagen con zoom y rotación** a la izquierda, **formulario editable** a la derecha):
   - Verifica automáticamente el proveedor por CUIT (o permite crearlo ahí mismo).
   - Cruza cada renglón contra tu catálogo (`Vinculado`, `Sugerido` o `Crear producto nuevo al confirmar`).
4. Al confirmar, guarda la compra, actualiza stock y costos, imputa la Cuenta Corriente del proveedor y archiva el comprobante adjunto de forma segura fuera del webroot.

---

## 9. Tesorería y Cheques (`/tesoreria`)

- Visualizá el saldo actualizado de cada cuenta (Caja Mostrador, Bancos, Mercado Pago).
- Registrá **transferencias internas** (ej. depósito de efectivo de Caja al Banco) y conciliá movimientos en 1 clic.
- Administrá la **cartera de cheques** con filtros por estado (`En Cartera`, `Depositado`, `Endosado`, `Cobrado`, `Rechazado`) y alertas automáticas de cheques que vencen en las próximas 48 horas.

---

## 10. Presupuestos, Remitos y Reportes (`/documentos` y `/reportes`)

- **`/documentos`:** administrá Presupuestos, Remitos X y Comprobantes emitidos, filtrando por fecha, cliente o estado; imprimí en A4/80 mm y convertí un Presupuesto en venta de mostrador o Remito X en 1 clic.
- **`/reportes`:**
  - Ventas por período y rentabilidad por rubro, marca o vendedor.
  - Exportación de **Libro IVA Ventas** y **Libro IVA Compras** en **CSV** (protegido contra CSV Injection) y **Excel (`.xlsx`)**.
  - Si activás `contabilidad_activa` en `/admin`: consulta de **Libro Diario**, **Balance de Sumas y Saldos** y **Estado de Resultados simplificado**.

---

## 11. Backups y recuperación (`/admin`)

- Desde `/admin` podés descargar en cualquier momento un **backup manual completo** de la base SQLite (usando el API nativo WAL-safe de SQLite) y restaurarlo de forma segura en caso de emergencia.
- Para backups automáticos nocturnos y alertas diarias por Telegram, consultá `docs/ARQUITECTURA_Y_DESPLIEGUE.md`.
