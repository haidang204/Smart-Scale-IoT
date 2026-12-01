"""Stable public display codes derived from the existing immutable Order PK."""
import re


def order_display_code(order_id: int) -> str:
    # Width is a minimum: IDs above 999999 must never wrap or be truncated.
    return f"DH-{order_id:06d}"


def order_id_from_display_code(value: str) -> int | None:
    code = value.strip().upper()
    match = re.fullmatch(r"DH-([0-9]{6,10})", code)
    if match is None:
        return None
    order_id = int(match[1])
    if not 1 <= order_id <= 2147483647 or order_display_code(order_id) != code:
        return None
    return order_id
