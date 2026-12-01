"""Real localhost HTTP with synthetic weights and a backend that must never write."""
import json
import sqlite3
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from kiosk_flow import KioskFlow
from ui_server import UIServer
from test_cart_flow import PRODUCTS, weigh


def context(ui):
    s = ui.get_state()
    return {k: s[k] for k in ('session_id', 'revision', 'cycle_token')}


def post(ui, path, body):
    request = Request(ui.url + '/api/' + path, data=json.dumps(body).encode(), method='POST')
    try:
        with urlopen(request, timeout=2) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


@pytest.fixture
def server():
    ui, backend = UIServer(port=0), Mock()
    backend.create_transaction.side_effect = AssertionError('Never POST individual transactions')
    flow = KioskFlow(ui, backend, PRODUCTS, save_samples=False)
    ui.set_action_handler(flow)
    ui.start()
    try:
        yield ui, flow, backend
    finally:
        ui.stop()
        ui.cart.close()


def test_aggregate_delete_undo_finish_and_request_replays(server):
    ui, flow, backend = server
    for label, grams in [('banana', 500), ('carrot', 1000), ('banana', 1000)]:
        weigh(flow, label, grams)
        body = context(ui)
        assert post(ui, 'confirm-product', body)[0] == 200
        assert post(ui, 'confirm-product', body)[0] == 409
    s = ui.get_state()
    assert s['grand_total'] == 68000 and s['total_weight_g'] == '2500'
    assert post(ui, 'undo-item', {**context(ui), 'product_code': 'banana'})[0] == 200
    assert ui.get_state()['items'][0]['weight_g'] == '500'
    assert post(ui, 'remove-item', {**context(ui), 'product_code': 'carrot'})[0] == 200
    assert ui.get_state()['grand_total'] == 16000
    body = context(ui)
    assert post(ui, 'complete-session', body)[0] == 200
    assert post(ui, 'complete-session', body)[0] == 409
    assert post(ui, 'remove-item', {**context(ui), 'product_code': 'banana'})[0] == 409
    assert ui.get_state()['cart_status'] == 'COMPLETED'
    assert ui.get_state()['payment_status'] == 'UNPAID'
    flow.empty()
    assert post(ui, 'cancel-session', body)[0] == 409
    backend.create_transaction.assert_not_called()


def test_cancel_no_completed_sale_and_invalid_bodies(server):
    ui, flow, backend = server
    weigh(flow)
    assert post(ui, 'confirm-product', {})[0] == 400
    assert post(ui, 'confirm-product', {**context(ui), 'cycle_token': 'stale'})[0] == 409
    assert post(ui, 'confirm-product', context(ui))[0] == 200
    sid = ui.session_id()
    assert post(ui, 'cancel-session', context(ui))[0] == 200
    assert ui.cart.history(sid)['status'] == 'CANCELLED'
    assert ui.get_state()['grand_total'] == 0
    assert ui.get_state()['payment_status'] == 'UNPAID'
    backend.create_transaction.assert_not_called()


def test_disk_error_keeps_cart_and_allows_safe_retry(server):
    ui, flow, backend = server
    weigh(flow)
    body = context(ui)
    with patch.object(ui.cart, 'add', side_effect=sqlite3.OperationalError('disk full')):
        assert post(ui, 'confirm-product', body)[0] == 503
    assert not ui.get_state()['items']
    assert post(ui, 'confirm-product', body)[0] == 200
    assert len(ui.get_state()['items']) == 1
    backend.create_transaction.assert_not_called()
