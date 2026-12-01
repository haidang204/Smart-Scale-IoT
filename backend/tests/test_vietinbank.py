"""Synthetic VietinBank personal-account QR and real HTTP/database integration."""
import json
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy.orm import Session

from test_payments import orders_api, payment_api, create, qr, webhook, send, state, receipts
from app.core.payment_qr import build_qr_url, transfer_description
from app.core.config import get_settings
from app.models import PaymentAttempt

PAYMENT_CODE = "SS123456789012345678901234"
vietinbank_only = pytest.mark.parametrize("payment_api", ["VietinBank"], indirect=True)


@pytest.mark.parametrize("bank", ["VietinBank", "vietinbank", " VIETINBANK ", "ICB", "970415"])
def test_vietinbank_description_and_url(bank):
    assert transfer_description(bank, PAYMENT_CODE) == "SEVQR " + PAYMENT_CODE
    url = build_qr_url(bank=bank, account_number="0000123456789", amount=65000, payment_code=PAYMENT_CODE)
    parsed = urlparse(url)
    assert (parsed.scheme, parsed.netloc, parsed.path) == ("https", "vietqr.app", "/img")
    assert parse_qs(parsed.query) == {"acc": ["0000123456789"], "bank": [bank], "amount": ["65000"],
                                    "des": ["SEVQR " + PAYMENT_CODE], "template": ["compact"]}
    assert "des=SEVQR%20" + PAYMENT_CODE in url


@pytest.mark.parametrize("bank", ["MB", "MBBank", "970422", "Vietcombank", "ACB"])
def test_other_banks_keep_payment_code_without_vietinbank_prefix(bank):
    assert transfer_description(bank, PAYMENT_CODE) == PAYMENT_CODE
    query = parse_qs(urlparse(build_qr_url(bank=bank, account_number="0000123456789", amount=15000, payment_code=PAYMENT_CODE)).query)
    assert query["bank"] == [bank] and query["des"] == [PAYMENT_CODE]


def test_qr_url_encodes_each_parameter_without_query_injection():
    query = parse_qs(urlparse(build_qr_url(bank="VietinBank", account_number="synthetic&amount=1", amount=65000, payment_code=PAYMENT_CODE)).query)
    assert query["acc"] == ["synthetic&amount=1"]
    assert query["amount"] == ["65000"]


@vietinbank_only
@pytest.mark.parametrize("variant", ["code_and_content", "null_code", "bank_added_text", "code_only"])
def test_vietinbank_raw_webhook_variants_and_replay(payment_api, variant):
    api = payment_api
    order, base = create(api)
    attempt = qr(api, base)
    code = attempt["payment_code"]
    assert code.startswith("SS") and len(code) == 26 and code[2:].isdigit()
    assert not code.startswith("SEVQR")
    body = webhook(attempt, gateway="VietinBank", content="SEVQR " + code)
    if variant == "null_code":
        body["code"] = None
    elif variant == "bank_added_text":
        body.update(code=None, content="VIETINBANK REF: SYNTHETIC. ND: SEVQR " + code + " - KHACH CHUYEN TIEN")
    elif variant == "code_only":
        body["content"] = "SEVQR bank reference without an order token"
    for _ in range(2):
        response = send(api, body)
        assert response.status_code == 200 and response.json() == {"success": True}
    assert state(api, base)["payment_status"] == "paid"
    rows = receipts(api)
    assert len(rows) == 1 and rows[0].outcome == "matched"
    assert json.loads(rows[0].raw_payload) == body
    with Session(api[1]) as db:
        saved = db.get(PaymentAttempt, attempt["id"])
        assert saved.payment_code == code
        assert saved.bank == "VietinBank" and saved.account_number == "0000123456789"


@vietinbank_only
def test_vietinbank_conflicting_valid_codes_and_duplicate_do_not_pay(payment_api):
    api = payment_api
    _, base1 = create(api)
    _, base2 = create(api)
    first, second = qr(api, base1), qr(api, base2)
    body = webhook(first, code=first["payment_code"], content="BANK REF SEVQR " + second["payment_code"])
    for _ in range(2):
        assert send(api, body).json() == {"success": True}
    assert state(api, base1)["payment_status"] == state(api, base2)["payment_status"] == "pending"
    assert len(receipts(api)) == 1 and receipts(api)[0].outcome == "ambiguous_code"


@vietinbank_only
@pytest.mark.parametrize("extra", ["leading_letter", "extra_digit", "multiple_codes"])
def test_vietinbank_does_not_match_partial_or_ambiguous_content(payment_api, extra):
    api = payment_api
    _, base = create(api)
    attempt = qr(api, base)
    code = attempt["payment_code"]
    content = "SEVQR X" + code if extra == "leading_letter" else "SEVQR " + code + "1"
    if extra == "multiple_codes":
        content = "SEVQR " + code + " SS000000000000000000000000"
    assert send(api, webhook(attempt, code=None, content=content)).status_code == 200
    assert state(api, base)["payment_status"] == "pending"
    assert receipts(api)[0].outcome == ("ambiguous_code" if extra == "multiple_codes" else "unknown_code")


@vietinbank_only
def test_bank_switch_preserves_each_attempt_snapshot(payment_api, monkeypatch):
    api = payment_api
    settings = get_settings()
    _, base = create(api)
    monkeypatch.setattr(settings, "sepay_bank", "MB")
    old = qr(api, base)
    assert api[0].post(base + f"/payments/{old['id']}/cancel", headers=api[3]).status_code == 200
    monkeypatch.setattr(settings, "sepay_bank", "VietinBank")
    monkeypatch.setattr(settings, "sepay_account_number", "0000999999999")
    new = qr(api, base)
    old_replay = qr(api, base, old["request_id"])
    old_query = parse_qs(urlparse(old_replay["qr_url"]).query)
    new_query = parse_qs(urlparse(new["qr_url"]).query)
    assert old_query["bank"] == ["MB"] and old_query["acc"] == ["0000123456789"]
    assert old_query["des"] == [old["payment_code"]]
    assert new_query["bank"] == ["VietinBank"] and new_query["acc"] == ["0000999999999"]
    assert new_query["des"] == ["SEVQR " + new["payment_code"]]
    assert old_replay["payment_code"] == old["payment_code"] and new["payment_code"] != old["payment_code"]
    assert state(api, base)["payment_status"] == "pending"
