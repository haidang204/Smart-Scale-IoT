"""Pure, deterministic integer-VND pricing. No storage, network or device imports."""
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext

POLICY = "DECIMAL_HALF_EVEN_V1"
# More than the precision needed by the current gram/price/count/total contract.
PRECISION = 40


def money_context():
    # A fresh Context also isolates traps/precision from the caller's thread.
    return localcontext(Context(prec=PRECISION, rounding=ROUND_HALF_EVEN))


def decimal_number(value):
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise ValueError("Non-finite number")
        return result
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Invalid decimal number") from exc


def sum_grams(values):
    with money_context():
        return sum((decimal_number(v) for v in values), Decimal(0))


def has_milligram_precision(value):
    with money_context():
        return value == value.quantize(Decimal("0.001"))


def line_amount(weight_g, snapshot_price_per_kg):
    """Round ONCE for an already aggregated SKU, explicitly half-even."""
    grams = decimal_number(weight_g)
    if grams < 0 or type(snapshot_price_per_kg) is not int or not 0 <= snapshot_price_per_kg <= 2147483647:
        raise ValueError("Invalid weight/price")
    with money_context():
        return int((grams * snapshot_price_per_kg / 1000)
                   .quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))


def basket_amount(lines):
    """Sum integer totals of aggregated lines; never round a raw basket total."""
    return sum(line_amount(grams, price) for grams, price in lines)
