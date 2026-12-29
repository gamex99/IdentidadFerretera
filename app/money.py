from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from typing import Dict, Union

NumberLike = Union[int, float, str, Decimal, None]

ZERO = Decimal("0")
HUNDRED = Decimal("100")
Q2 = Decimal("0.01")
Q3 = Decimal("0.001")
Q4 = Decimal("0.0001")


def D(val: NumberLike, default: str = "0") -> Decimal:
    if val is None or val == "":
        return Decimal(default)
    if isinstance(val, Decimal):
        return val
    try:
        s = str(val).strip()
        if not s:
            return Decimal(default)
        # Support Argentine formatted input if passed safely
        if "," in s and "." in s:
            if s.rfind(",") > s.rfind("."):
                s = s.replace(".", "").replace(",", ".")
            else:
                s = s.replace(",", "")
        elif "," in s:
            s = s.replace(",", ".")
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return Decimal(default)


def q2(val: NumberLike) -> Decimal:
    return D(val).quantize(Q2, rounding=ROUND_HALF_UP)


def q3(val: NumberLike) -> Decimal:
    return D(val).quantize(Q3, rounding=ROUND_HALF_UP)


def q4(val: NumberLike) -> Decimal:
    return D(val).quantize(Q4, rounding=ROUND_HALF_UP)


def to_float(val: NumberLike) -> float:
    return float(q2(val))


def to_str2(val: NumberLike) -> str:
    return format(q2(val), "f")


def fmt_ars(val: NumberLike, symbol: str = "$") -> str:
    d = q2(val)
    neg = d < ZERO
    d = abs(d)
    parts = f"{d:,.2f}".split(".")
    entero = parts[0].replace(",", ".")
    dec = parts[1]
    prefix = "-" if neg else ""
    return f"{prefix}{symbol} {entero},{dec}"


def fmt_qty(val: NumberLike) -> str:
    d = q3(val)
    if d == d.to_integral_value():
        return str(int(d))
    return format(d.normalize(), "f")


def calc_costo_ars(costo_neto: NumberLike, moneda_costo: str, cotizacion_usd: NumberLike) -> Decimal:
    c = D(costo_neto)
    if (moneda_costo or "ARS").upper() == "USD":
        return q4(c * D(cotizacion_usd, "1"))
    return q4(c)


def calc_precio_desde_costo(
    costo_neto: NumberLike,
    moneda_costo: str,
    cotizacion_usd: NumberLike,
    margen_pct: NumberLike,
    iva_alicuota: NumberLike = Decimal("21"),
    incluir_iva: bool = True,
) -> Decimal:
    costo_ars = calc_costo_ars(costo_neto, moneda_costo, cotizacion_usd)
    neto = costo_ars * (Decimal("1") + D(margen_pct) / HUNDRED)
    if incluir_iva:
        final = neto * (Decimal("1") + D(iva_alicuota) / HUNDRED)
        return q2(final)
    return q2(neto)


def calc_margen_desde_precio(
    costo_ars: NumberLike,
    precio_final: NumberLike,
    iva_alicuota: NumberLike = Decimal("21"),
) -> Decimal:
    c = D(costo_ars)
    if c <= ZERO:
        return ZERO
    divisor = Decimal("1") + D(iva_alicuota) / HUNDRED
    neto = D(precio_final) / divisor if divisor > ZERO else D(precio_final)
    return q2(((neto - c) / c) * HUNDRED)


def calc_item_totals(
    cantidad: NumberLike,
    precio_unitario_final: NumberLike,
    desc_pct: NumberLike = ZERO,
    iva_alicuota: NumberLike = Decimal("21"),
    tipo_cbte: str = "B",
) -> Dict[str, Decimal]:
    """
    Calculates line totals on the server using Decimal.
    Catalog prices (`precio_l1/l2/l3`) are stored as final prices (IVA included) for retail speed.
    - For Factura A / NC / ND to RI: separates neto and iva so neto + iva == total.
    - For Factura B: total includes IVA, and `iva_contenido` (Ley 27.743) is computed accurately.
    - For C / X / PRESUP / REMITO: total has iva=0 (unless fiscal A/B).
    """
    qty = q3(cantidad)
    pu = q2(precio_unitario_final)
    dp = D(desc_pct)
    if dp < ZERO:
        dp = ZERO
    if dp > HUNDRED:
        dp = HUNDRED
    aliq = D(iva_alicuota)
    if aliq < ZERO:
        aliq = ZERO

    bruto = q2(qty * pu)
    desc_monto = q2(bruto * dp / HUNDRED)
    subtotal_final = q2(bruto - desc_monto)

    tipo = (tipo_cbte or "B").upper()
    divisor = Decimal("1") + (aliq / HUNDRED)

    if tipo in ("A", "B", "NC", "ND") and aliq > ZERO:
        subtotal_neto = q2(subtotal_final / divisor)
        iva_monto = q2(subtotal_final - subtotal_neto)
    else:
        subtotal_neto = subtotal_final
        iva_monto = ZERO

    return {
        "cantidad": qty,
        "precio_unitario": pu,
        "bruto": bruto,
        "desc_pct": q2(dp),
        "desc_monto": desc_monto,
        "subtotal_neto": subtotal_neto,
        "iva_alicuota": q2(aliq),
        "iva_monto": iva_monto,
        "subtotal_total": subtotal_final,
    }


def calc_recargo(base: NumberLike, recargo_pct: NumberLike) -> Decimal:
    b = D(base)
    p = D(recargo_pct)
    if b <= ZERO or p <= ZERO:
        return ZERO
    return q2(b * p / HUNDRED)


def calc_percepcion(neto: NumberLike, pct: NumberLike) -> Decimal:
    n = D(neto)
    p = D(pct)
    if n <= ZERO or p <= ZERO:
        return ZERO
    return q2(n * p / HUNDRED)


def calc_interes_mora(
    saldo_vencido: NumberLike,
    tasa_mensual_pct: NumberLike,
    dias_vencidos: int,
) -> Decimal:
    s = D(saldo_vencido)
    t = D(tasa_mensual_pct)
    if s <= ZERO or t <= ZERO or dias_vencidos <= 0:
        return ZERO
    diaria = (t / HUNDRED) / Decimal("30")
    return q2(s * diaria * Decimal(str(dias_vencidos)))
