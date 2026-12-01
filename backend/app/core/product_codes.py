"""Generate stable product codes from Vietnamese display names."""

import re
import unicodedata


def product_code_from_name(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name.replace("đ", "d").replace("Đ", "D"))
    ascii_name = "".join(char for char in ascii_name if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "_", ascii_name.lower()).strip("_")
