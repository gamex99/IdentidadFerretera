"""
Validadores estrictos de entrada (Backend) para IdentidadFerretera.
- CUIT/CUIL con digito verificador real (Modulo 11)
- DNI (7 u 8 digitos; excepcion Consumidor Final 0 / 00000000)
- Numeros, montos (<=2 dec), costos (<=4 dec), cantidades (<=3 dec o entero estricto)
- Alicuotas IVA ARCA validas: 0, 2.5, 5, 10.5, 21, 27
- Codigos SKU / barras alfanumericos limpios sin espacios ni caracteres de control
- Email RFC, telefonos/WhatsApp, fechas ISO y coherencia emision <= vencimiento
- Prevencion de CSV Injection en importacion y exportacion
"""
import math
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional, Tuple

from fastapi import HTTPException

CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
CODE_RE = re.compile(r"^[A-Za-z0-9._/-]{1,40}$")
EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
PHONE_RE = re.compile(r"^[0-9+\-\s()]{8,20}$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
NUMERIC_STRICT_RE = re.compile(r"^[+-]?(?:\d+(?:[.,]\d+)?|[.,]\d+)$")

VALID_IVA_ALICUOTAS = {
    Decimal("0"),
    Decimal("2.5"),
    Decimal("5"),
    Decimal("10.5"),
    Decimal("21"),
    Decimal("27"),
}

VALID_UNIDADES = {"U", "M", "KG", "L", "CJA", "BOL", "PAQ"}
VALID_UNIDADES_VENTA = {"U", "M", "KG", "L", "CJA", "BOL", "PAQ", "HS", "SERV"}
VALID_TIPO_ITEM = {"producto", "servicio"}
VALID_MONEDAS = {"ARS", "USD"}
VALID_COND_IVA = {"RI", "CF", "MT", "EX", "NR"}

CUIT_WEIGHTS = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _bad(msg: str) -> None:
    raise HTTPException(status_code=400, detail=msg)


def clean_text(
    val: Any,
    field: str = "Campo",
    max_len: int = 200,
    required: bool = False,
    allow_newlines: bool = False,
) -> str:
    if val is None:
        s = ""
    else:
        s = str(val)
    if allow_newlines:
        # Remove control chars except \n
        s = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", "", s)
    else:
        if CTRL_CHARS_RE.search(s):
            s = CTRL_CHARS_RE.sub("", s)
    s = s.strip()
    if required and not s:
        _bad(f"{field} es obligatorio.")
    if len(s) > max_len:
        _bad(f"{field} supera la longitud máxima permitida ({max_len} caracteres).")
    return s


def validate_code(val: Any, field: str = "Código", required: bool = False) -> str:
    if val is None:
        s = ""
    else:
        raw = str(val)
        if CTRL_CHARS_RE.search(raw):
            _bad(f"{field} contiene caracteres de control no permitidos.")
        s = raw.strip()
    if not s:
        if required:
            _bad(f"{field} es obligatorio.")
        return ""
    if not CODE_RE.match(s):
        _bad(
            f"{field} inválido ('{s[:30]}'): solo se permiten letras, números, '.', '_', '/' y '-' sin espacios (1 a 40 caracteres)."
        )
    return s


def validate_cuit_mod11(cuit_raw: Any, field: str = "CUIT", required: bool = False) -> str:
    """Validates Argentine CUIT/CUIL (11 digits + real Modulo 11 check digit) and returns formatted XX-XXXXXXXX-X."""
    s = clean_text(cuit_raw, field=field, max_len=20, required=False)
    if not s:
        if required:
            _bad(f"{field} es obligatorio.")
        return ""
    # Reject letters or invalid symbols (only digits, hyphens and spaces allowed)
    if not re.match(r"^[0-9\-\s]+$", s):
        _bad(f"{field} inválido: solo puede contener números y guiones.")
    digits = re.sub(r"[\-\s]", "", s)
    if len(digits) != 11 or not digits.isdigit():
        _bad(f"{field} inválido: debe tener exactamente 11 dígitos.")
    pref = int(digits[:2])
    if pref not in (20, 23, 24, 25, 26, 27, 30, 33, 34):
        _bad(f"{field} inválido: prefijo '{digits[:2]}' no reconocido por ARCA.")
    total = sum(int(digits[i]) * CUIT_WEIGHTS[i] for i in range(10))
    rem = total % 11
    expected = 0 if rem == 0 else (9 if rem == 1 else 11 - rem)
    if int(digits[10]) != expected:
        _bad(f"{field} inválido: dígito verificador incorrecto (Módulo 11).")
    return f"{digits[:2]}-{digits[2:10]}-{digits[10]}"


def validate_cuit_or_dni(
    val: Any,
    condicion_iva: str = "CF",
    is_consumidor_final_default: bool = False,
    field: str = "CUIT / DNI",
) -> str:
    s = clean_text(val, field=field, max_len=20, required=False)
    cond = (condicion_iva or "CF").upper()
    if not s:
        return ""
    if not re.match(r"^[0-9\-\s]+$", s):
        _bad(f"{field} inválido: solo se permiten números y guiones.")
    digits = re.sub(r"[\-\s]", "", s)

    # Consumidor Final exception 0 / 00000000
    if cond == "CF" and digits in ("0", "00000000"):
        return digits

    if cond in ("RI", "MT", "EX"):
        return validate_cuit_mod11(digits, field="CUIT", required=True)

    # CF or NR: accept valid 11-digit CUIT or 7-8 digit DNI
    if len(digits) == 11:
        return validate_cuit_mod11(digits, field="CUIT", required=True)
    if len(digits) in (7, 8) and int(digits) > 0:
        return digits
    _bad(f"{field} inválido: ingresá un DNI de 7 u 8 dígitos o un CUIT válido de 11 dígitos.")
    return ""


def validate_email(val: Any, field: str = "Email", required: bool = False) -> str:
    s = clean_text(val, field=field, max_len=120, required=required)
    if not s:
        return ""
    if not EMAIL_RE.match(s):
        _bad(f"{field} inválido: formato de correo electrónico incorrecto.")
    return s.lower()


def validate_phone(val: Any, field: str = "Teléfono / WhatsApp", required: bool = False) -> str:
    s = clean_text(val, field=field, max_len=25, required=required)
    if not s:
        return ""
    if not PHONE_RE.match(s):
        _bad(f"{field} inválido: usá entre 8 y 20 caracteres (solo números, +, -, paréntesis y espacios).")
    digits = re.sub(r"\D", "", s)
    if len(digits) < 7:
        _bad(f"{field} inválido: debe contener al menos 7 dígitos.")
    return s


def validate_iso_date(val: Any, field: str = "Fecha", required: bool = False) -> str:
    s = clean_text(val, field=field, max_len=25, required=required)
    if not s:
        return ""
    date_part = s[:10]
    if not ISO_DATE_RE.match(date_part):
        _bad(f"{field} inválida: usá formato YYYY-MM-DD.")
    try:
        datetime.strptime(date_part, "%Y-%m-%d")
    except ValueError:
        _bad(f"{field} inválida: la fecha '{date_part}' no existe en el calendario.")
    return date_part


def validate_date_order(fecha_emision: str, fecha_vto: str, label_em: str = "Fecha emisión", label_vto: str = "Fecha vencimiento") -> None:
    if not fecha_emision or not fecha_vto:
        return
    d1 = validate_iso_date(fecha_emision, field=label_em, required=True)
    d2 = validate_iso_date(fecha_vto, field=label_vto, required=True)
    if d2 < d1:
        _bad(f"{label_vto} ({d2}) no puede ser anterior a {label_em} ({d1}).")


def parse_strict_decimal(
    val: Any,
    field: str = "Número",
    min_val: Optional[Decimal] = None,
    max_val: Optional[Decimal] = None,
    max_decimals: int = 2,
    required: bool = True,
    default: Optional[Decimal] = None,
) -> Decimal:
    if val is None or (isinstance(val, str) and val.strip() == ""):
        if required and default is None:
            _bad(f"{field} es obligatorio.")
        return default if default is not None else Decimal("0")

    if isinstance(val, bool):
        _bad(f"{field} debe ser numérico.")

    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            _bad(f"{field} contiene un valor numérico inválido (NaN/Infinity).")
        s = format(val, "f")
    elif isinstance(val, Decimal):
        if not val.is_finite():
            _bad(f"{field} contiene un valor numérico inválido (NaN/Infinity).")
        s = format(val, "f")
    else:
        s = str(val).strip()
        if CTRL_CHARS_RE.search(s):
            _bad(f"{field} contiene caracteres no permitidos.")
        low = s.lower()
        if low in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
            _bad(f"{field} contiene un valor numérico inválido.")
        # Handle Argentine format only if unambiguous (e.g. 1.234,56 -> 1234.56)
        if "," in s and "." in s:
            if s.rfind(",") > s.rfind("."):
                s = s.replace(".", "").replace(",", ".")
            else:
                s = s.replace(",", "")
        elif "," in s:
            s = s.replace(",", ".")
        if not NUMERIC_STRICT_RE.match(s):
            _bad(f"{field} inválido: '{str(val)[:25]}' no es un número válido.")

    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError):
        _bad(f"{field} inválido: no es un número válido.")
    if not d.is_finite():
        _bad(f"{field} contiene un valor numérico no finito.")

    # Validate max decimal places (ignoring trailing zeros)
    norm = d.normalize()
    exp = norm.as_tuple().exponent
    dec_places = -exp if exp < 0 else 0
    if dec_places > max_decimals:
        _bad(f"{field} admite como máximo {max_decimals} decimales.")

    if min_val is not None and d < min_val:
        _bad(f"{field} no puede ser menor a {min_val}.")
    if max_val is not None and d > max_val:
        _bad(f"{field} no puede ser mayor a {max_val}.")

    return d


def parse_money(
    val: Any,
    field: str = "Importe",
    allow_zero: bool = True,
    allow_negative: bool = False,
    max_val: Decimal = Decimal("999999999.99"),
    required: bool = True,
    default: Optional[Decimal] = None,
) -> Decimal:
    min_v = None if allow_negative else (Decimal("0") if allow_zero else Decimal("0.01"))
    return parse_strict_decimal(
        val, field=field, min_val=min_v, max_val=max_val, max_decimals=2, required=required, default=default
    )


def parse_cost(
    val: Any,
    field: str = "Costo",
    allow_zero: bool = True,
    required: bool = True,
    default: Optional[Decimal] = None,
) -> Decimal:
    min_v = Decimal("0") if allow_zero else Decimal("0.0001")
    return parse_strict_decimal(
        val, field=field, min_val=min_v, max_val=Decimal("999999999.9999"), max_decimals=4, required=required, default=default
    )


def parse_qty(
    val: Any,
    field: str = "Cantidad",
    permite_decimal: bool = True,
    allow_zero: bool = False,
    allow_negative: bool = False,
    required: bool = True,
    default: Optional[Decimal] = None,
) -> Decimal:
    min_v = None if allow_negative else (Decimal("0") if allow_zero else Decimal("0.001"))
    d = parse_strict_decimal(
        val, field=field, min_val=min_v, max_val=Decimal("9999999.999"), max_decimals=3, required=required, default=default
    )
    if not permite_decimal and d != d.to_integral_value():
        _bad(f"{field} inválida: este producto no admite cantidades decimales.")
    return d


def parse_percent(
    val: Any,
    field: str = "Porcentaje",
    min_val: Decimal = Decimal("0"),
    max_val: Decimal = Decimal("100"),
    required: bool = False,
    default: Decimal = Decimal("0"),
) -> Decimal:
    return parse_strict_decimal(
        val, field=field, min_val=min_val, max_val=max_val, max_decimals=2, required=required, default=default
    )


def parse_iva_alicuota(val: Any, field: str = "Alícuota IVA") -> Decimal:
    d = parse_strict_decimal(val, field=field, min_val=Decimal("0"), max_val=Decimal("27"), max_decimals=2, required=True)
    # Compare numerically against allowed ARCA values
    for allowed in VALID_IVA_ALICUOTAS:
        if d == allowed:
            return allowed
    _bad(f"{field} inválida ({d}%): valores permitidos por ARCA: 0, 2.5, 5, 10.5, 21 o 27.")
    return Decimal("21")


STRICT_INTL_PHONE_RE = re.compile(r"^\+[0-9]{1,4}(?:[\s-]?[0-9]{2,5}){2,4}$")


def is_csv_formula(val: Any) -> bool:
    if val is None:
        return False
    s = str(val).lstrip(" ")
    if not s:
        return False
    if s[0] in ("=", "@", "\t", "\r"):
        return True
    if s[0] in ("+", "-"):
        # Allow only strictly plain numbers (-123.45) or strict international phone (+54 9 11 5555-0100)
        if NUMERIC_STRICT_RE.match(s) or STRICT_INTL_PHONE_RE.match(s):
            return False
        return True
    return False


def sanitize_csv_cell(val: Any) -> str:
    """Prevents CSV/Excel Formula Injection on exported CSV files."""
    if val is None:
        return ""
    s = CTRL_CHARS_RE.sub(" ", str(val))
    if is_csv_formula(s):
        return "'" + s
    return s


async def read_upload_limited(file: Any, max_bytes: int, label: str = "Archivo") -> bytes:
    """Reads an UploadFile in 64 KiB chunks, aborting immediately if max_bytes is exceeded."""
    chunks = []
    total = 0
    chunk_size = 65536
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            mb = max_bytes // (1024 * 1024)
            raise HTTPException(
                status_code=413,
                detail=f"{label} supera el límite máximo de {mb} MB.",
            )
        chunks.append(chunk)
    return b"".join(chunks)
