"""SePay QR formatting; operates on each attempt's bank/account snapshot."""
from urllib.parse import quote, urlencode

QR_IMAGE_URL = "https://vietqr.app/img"
# Official short_name, bank code and BIN from https://vietqr.app/banks.json.
VIETINBANK_IDENTIFIERS = frozenset({"vietinbank", "icb", "970415"})


def transfer_description(bank: str | None, payment_code: str | None) -> str:
    code = payment_code or ""
    if (bank or "").strip().casefold() in VIETINBANK_IDENTIFIERS:
        return "SEVQR " + code
    return code


def build_qr_url(*, bank: str | None, account_number: str | None, amount: int, payment_code: str | None) -> str:
    return QR_IMAGE_URL + "?" + urlencode({
        "acc": account_number, "bank": bank, "amount": amount,
        "des": transfer_description(bank, payment_code), "template": "compact",
    }, quote_via=quote)
