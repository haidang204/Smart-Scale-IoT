"""Confirm-only cart mutations; fake UART/AI and zero live backend writes."""
from unittest.mock import Mock

import pytest

from cart_service import CartService
from kiosk_flow import KioskFlow
from product_catalog import normalize_products
from ui_server import UIState

PRODUCTS = normalize_products([
    {"id": 1, "code": "banana", "name": "Chuối", "ai_label": "banana", "price_per_kg": 32000},
    {"id": 2, "code": "carrot", "name": "Cà rốt", "ai_label": "carrot", "price_per_kg": 20000}])


def setup(cart=None):
    ui = UIState(cart=cart)
    backend = Mock()
    backend.create_transaction.side_effect = AssertionError('No per-item POST allowed')
    return KioskFlow(ui, backend, PRODUCTS, require_confirmation=False, save_samples=False), ui, backend


def weigh(flow, label='banana', weight=500, empty=True):
    if empty:
        flow.empty()
    flow.moving()
    cycle = flow.begin(weight)
    flow.recognized(cycle, {"class_name": label, "confidence": .9}, 'images/test.jpg')
    return cycle


def action(flow, ui, name, **extra):
    s = ui.get_state()
    return flow.dispatch_action(name, {"session_id": s['session_id'], 'revision': s['revision'],
                                       'cycle_token': s['cycle_token'], **extra})


def test_three_weighings_repeated_stable_and_clicks():
    flow, ui, backend = setup()
    for label, weight in [('banana', 500), ('carrot', 1000), ('banana', 1000)]:
        cycle = weigh(flow, label, weight)
        assert flow.phase == 'PREVIEW'
        before = ui.get_state()['grand_total']
        for _ in range(10):
            assert flow.begin(weight) is None
            flow.recognized(cycle, {"class_name": label, "confidence": .9}, 'images/test.jpg')
        assert ui.get_state()['grand_total'] == before
        assert action(flow, ui, 'confirm')
        assert not action(flow, ui, 'confirm')
        flow.moving()
        assert flow.begin(weight) is None  # MOVING does not unlock an added object.
    s = ui.get_state()
    assert [(i['weight_g'], i['addition_count']) for i in s['items']] == [('1500', 2), ('1000', 1)]
    assert s['total_weight_g'] == '2500' and s['grand_total'] == 68000
    backend.create_transaction.assert_not_called()


def test_select_corrects_preview_before_add_and_stale_cycle_cannot_confirm():
    flow, ui, _ = setup()
    weigh(flow)
    old = ui.get_state()
    assert action(flow, ui, 'choose_again')
    assert action(flow, ui, 'select', product_code='carrot')
    assert not ui.get_state()['items']
    flow.moving()  # Weight changed before confirmation: invalidate old candidate.
    assert not flow.dispatch_action('confirm', old)
    cycle = flow.begin(1000)
    flow.recognized(cycle, {'class_name': 'carrot', 'confidence': .9}, 'images/2.jpg')
    assert action(flow, ui, 'confirm')
    assert ui.get_state()['items'][0]['weight_g'] == '1000'


@pytest.mark.parametrize('operation', ['cancel_session', 'complete_session'])
def test_finish_once_no_backend_and_no_edit_of_finished_order(operation):
    flow, ui, backend = setup()
    weigh(flow)
    assert action(flow, ui, 'confirm')
    previous = ui.get_state()
    assert action(flow, ui, operation)
    assert not flow.dispatch_action(operation, previous)
    assert not flow.dispatch_action('remove_item', {**previous, 'product_code': 'banana'})
    assert flow.begin(500) is None  # Still on scale.
    flow.empty()
    assert ui.get_state()['items'] == []
    assert ui.get_state()['session_id'] != previous['session_id']
    assert not flow.dispatch_action('cancel_session', previous)
    backend.create_transaction.assert_not_called()


def test_remove_all_and_undo_while_active():
    flow, ui, _ = setup()
    for label, weight in [('banana', 500), ('carrot', 1000), ('banana', 1000)]:
        weigh(flow, label, weight)
        assert action(flow, ui, 'confirm')
    assert action(flow, ui, 'undo_item', product_code='banana')
    assert ui.get_state()['items'][0]['weight_g'] == '500'
    assert action(flow, ui, 'remove_item', product_code='carrot')
    assert len(ui.get_state()['items']) == 1
    assert action(flow, ui, 'remove_item', product_code='banana')
    assert ui.get_state()['grand_total'] == 0
    assert not action(flow, ui, 'complete_session')
    assert not flow.confirm()  # Removed item cannot be resurrected by replay.


def test_restart_recovers_cart_but_requires_empty_before_new_measurement(tmp_path):
    db = tmp_path / 'cart.db'
    cart = CartService(db)
    flow, ui, _ = setup(cart)
    weigh(flow)
    assert action(flow, ui, 'confirm')
    before = ui.get_state()['items']
    cart.close()
    flow, ui, _ = setup(CartService(db))
    assert ui.get_state()['items'] == before
    assert flow.begin(500) is None and not flow.confirm()
    weigh(flow, weight=1000)
    assert action(flow, ui, 'confirm')
    assert ui.get_state()['items'][0]['weight_g'] == '1500'


def test_cancel_when_scale_already_empty_ready_for_next_weighing():
    flow, ui, backend = setup()
    weigh(flow)
    assert action(flow, ui, 'confirm')
    flow.empty()
    sid = ui.session_id()
    assert action(flow, ui, 'cancel_session')
    assert ui.session_id() != sid
    flow.moving()
    assert flow.begin(1000) is not None
    backend.create_transaction.assert_not_called()


def test_price_snapshot_visible_and_missing_catalog_price_never_adds():
    flow, ui, _ = setup()
    weigh(flow)
    assert action(flow, ui, 'confirm')
    flow.products = [{**p, 'price_per_kg': 99000} for p in PRODUCTS]
    weigh(flow)
    assert ui.get_state()['product']['price_per_kg'] == 32000
    assert ui.get_state()['price_snapshot']
    assert action(flow, ui, 'confirm')
    assert ui.get_state()['grand_total'] == 32000
    flow.products = [{**p, 'price_per_kg': None} for p in PRODUCTS]
    weigh(flow, 'carrot')
    assert not action(flow, ui, 'confirm')
    assert len(ui.get_state()['items']) == 1
