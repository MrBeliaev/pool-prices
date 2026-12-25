import re
from decimal import Decimal, localcontext

_DECIMAL_RE = re.compile(r"(\d+)(?:\.(\d+))?")
_MAX_ECHO = 40


def parse_units(value: str, decimals: int) -> int:
    """Human amount ("1.5") to an integer in the token's smallest unit."""
    match = _DECIMAL_RE.fullmatch(value.strip())
    if match is None:
        shown = value if len(value) <= _MAX_ECHO else f"{value[:_MAX_ECHO]}..."
        raise ValueError(
            f"amount must look like 1 or 0.25 (dot, no commas or exponent), got {shown!r}"
        )
    whole, fraction = match.group(1), match.group(2) or ""
    if len(fraction) > decimals:
        raise ValueError(
            f"too many decimal places: this token has {decimals}. "
            "Do not change the amount: ask the user for another one"
        )
    amount: int = int(whole) * 10**decimals + int(fraction.ljust(decimals, "0") or "0")
    if amount == 0:
        raise ValueError("amount must be positive")
    return amount


def format_units(value: int, decimals: int) -> str:
    """Integer in the smallest unit to a human amount, without trailing zeros."""
    if decimals == 0:
        return str(value)
    whole, fraction = divmod(value, 10**decimals)
    fraction_str = str(fraction).rjust(decimals, "0").rstrip("0")
    return f"{whole}.{fraction_str}" if fraction_str else str(whole)


def format_rate(
    amount_in: int, dec_in: int, amount_out: int, dec_out: int, digits: int = 10
) -> str:
    """Price of one token_in in token_out, with `digits` significant digits."""
    with localcontext() as context:
        context.prec = digits
        rate = Decimal(amount_out * 10**dec_in) / Decimal(amount_in * 10**dec_out)
    return format(rate.normalize(), "f")
