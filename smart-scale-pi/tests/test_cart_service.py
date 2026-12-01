"""Local orders: arithmetic, persistence, immutable history and concurrency."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from cart_service import CartService, CartError

BANANA = {"id": 1, "product_code": "banana", "name": "Chuối", "price_per_kg": 32000}
CARROT = {"id": 2, "product_code": "carrot", "name": "Cà rốt", "price_per_kg": 20000}


def add(cart, product, weight, token):
    return cart.add(product, weight, token, cart.snapshot()["session_id"])


def test_500_banana_1000_carrot_1000_banana_delete_undo():
    cart = CartService(":memory:")
    add(cart, BANANA, 500, "b1")
    add(cart, CARROT, 1000, "c1")
    s = add(cart, BANANA, 1000, "b2")
    assert s["item_count"] == 2 and s["total_weight_g"] == "2500"
    assert s["total_amount"] == 68000
    assert [(i["product_code"], i["weight_g"], i["addition_count"]) for i in s["items"]] == [
        ("banana", "1500", 2), ("carrot", "1000", 1)]
    s = cart.remove("banana", s["session_id"], undo=True)
    assert s["items"][0]["weight_g"] == "500" and s["total_amount"] == 36000
    s = cart.remove("carrot", s["session_id"])
    assert s["item_count"] == 1 and s["total_weight_g"] == "500"
    s = cart.remove("banana", s["session_id"])
    assert s["items"] == [] and s["total_amount"] == 0
    with pytest.raises(CartError):
        add(cart, BANANA, 500, "b1")  # Delete never unlocks a consumed weighing.


def test_decimal_grams_and_snapshot_price_survive_delete_readd():
    cart = CartService(":memory:")
    add(cart, BANANA, 0.1, "a")
    add(cart, BANANA, 0.2, "b")
    s = add(cart, {**BANANA, "price_per_kg": 99000}, 0.1, "c")
    assert Decimal(s["items"][0]["weight_g"]) == Decimal("0.4")
    assert s["items"][0]["price_per_kg"] == 32000
    assert s["total_amount"] == 13  # Round aggregated amount, half even in VND.
    cart.remove("banana", s["session_id"])
    assert add(cart, {**BANANA, "price_per_kg": 99000}, 1000, "d")["total_amount"] == 32000


@pytest.mark.parametrize("weight", [0, -1, float('nan'), float('inf'), 'bad', '0.0001'])
def test_invalid_weights_do_not_change_cart(weight):
    cart = CartService(":memory:")
    with pytest.raises(CartError):
        add(cart, BANANA, weight, "bad")
    assert cart.snapshot()["revision"] == 0


def test_same_names_labels_different_skus_do_not_merge():
    cart = CartService(":memory:")
    add(cart, BANANA, 500, "a")
    s = add(cart, {**BANANA, "id": 2, "product_code": "banana_2"}, 700, "b")
    assert s["item_count"] == 2


@pytest.mark.parametrize("cancel", [False, True])
def test_restart_and_final_history_cannot_be_edited(tmp_path, cancel):
    path = tmp_path / 'carts.db'
    cart = CartService(path)
    s = add(cart, BANANA, '500.1', 'cycle')
    cart.close()
    cart = CartService(path)
    assert cart.snapshot() == s
    result = cart.finish(s["session_id"], s["revision"], cancel=cancel)
    assert result["status"] == ('CANCELLED' if cancel else 'COMPLETED')
    assert result["payment_status"] == 'UNPAID' and result["order_id"] is None
    assert result["sync_status"] == ('NOT_CONFIGURED' if cancel else 'PENDING_SYNC')
    with pytest.raises(CartError):
        cart.finish(s["session_id"], cancel=cancel)
    with pytest.raises(CartError):
        cart.remove('banana', s["session_id"])
    new = cart.ensure_active()
    assert new["session_id"] != s["session_id"] and new["items"] == []
    assert cart.history(s["session_id"]) == result
    with pytest.raises(CartError):
        cart.remove('banana', s["session_id"])


def test_duplicate_concurrent_confirm_and_stale_revision(tmp_path):
    path = tmp_path / 'cart.db'
    cart, other = CartService(path), CartService(path)
    sid = cart.snapshot()["session_id"]
    def confirm(c):
        try:
            c.add(BANANA, 500, 'same-cycle', sid, revision=0)
            return True
        except CartError:
            return False
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(confirm, [cart, other])) == [False, True]
    assert cart.snapshot()["items"][0]["weight_g"] == '500'
    with pytest.raises(CartError):
        cart.remove('banana', sid, revision=0)


def test_sqlite_rollback_preserves_all_cart_state(tmp_path, monkeypatch):
    cart = CartService(tmp_path / 'atomic.db')
    before = cart.snapshot()
    write = cart._write
    def fail_after_write(document):
        write(document)
        raise RuntimeError('simulated process failure before commit')
    with monkeypatch.context() as scoped:
        scoped.setattr(cart, '_write', fail_after_write)
        with pytest.raises(RuntimeError):
            add(cart, BANANA, 500, 'cycle')
    assert cart.snapshot() == before
    assert add(cart, BANANA, 500, 'cycle')['total_amount'] == 16000
