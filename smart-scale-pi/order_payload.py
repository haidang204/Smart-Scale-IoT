"""The device Order contract. No network, cart mutations, or guessed IDs."""
from money import decimal_number, basket_amount, sum_grams, has_milligram_precision
import re
from uuid import UUID


class OrderContractError(ValueError):
    pass


def number(value):
    try:
        return decimal_number(value)
    except Exception as exc:
        raise OrderContractError("Số gram không hợp lệ") from exc


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def amount(items):
    try:
        return basket_amount((number(i['weight_g']), i['expected_price_per_kg_vnd']) for i in items)
    except ValueError as exc:
        raise OrderContractError("Số gram/giá không hợp lệ") from exc


def build_payload(cart, client_uuid, products=None, device_id=None):
    UUID(client_uuid)
    if device_id is not None and (not isinstance(device_id, str) or not 1 <= len(device_id) <= 100):
        raise OrderContractError("DEVICE_ID phải dài 1–100 ký tự")
    if not 1 <= len(cart['items']) <= 100:
        raise OrderContractError("Đơn phải có 1–100 dòng sản phẩm")
    by_code = {p['product_code']: p for p in products or []}
    grouped = {}
    for item in cart['items']:
        pid = item.get('product_id')
        product = by_code.get(item['product_code'])
        if product:
            if pid is not None and pid != product.get('id'):
                raise OrderContractError("ID/SKU trong giỏ khác catalog Order; cần đối soát")
            pid = product.get('id')
        if not integer(pid, 1, 2147483647):
            raise OrderContractError(f"SKU {item['product_code']} thiếu product_id từ catalog Order; hãy cân lại với catalog mới")
        price = item['price_per_kg']
        if not integer(price, 0, 2147483647):
            raise OrderContractError("Giá snapshot không hợp lệ")
        grams = number(item['weight_g'])
        if grams <= 0 or grams > 1000000000 or not has_milligram_precision(grams):
            raise OrderContractError("Gram ngoài giới hạn hợp đồng Order")
        count = item['addition_count']
        if not integer(count, 1, 1000000):
            raise OrderContractError("Số lượt thêm không hợp lệ")
        if pid in grouped:
            line = grouped[pid]
            if line['expected_price_per_kg_vnd'] != price:
                raise OrderContractError("Một product_id có nhiều giá snapshot")
            grams = sum_grams((grams, line['weight_g']))
            count += line['additions_count']
            if grams > 1000000000 or count > 1000000:
                raise OrderContractError("Tổng sản phẩm vượt giới hạn Order")
        grouped[pid] = {'product_id': pid, 'weight_g': str(grams),
                        'expected_price_per_kg_vnd': price, 'additions_count': count}
    items = [grouped[pid] for pid in sorted(grouped)]
    if amount(items) > 9007199254740991:
        raise OrderContractError("Tổng tiền vượt giới hạn Order")
    return {'client_order_uuid': client_uuid, 'session_id': cart['session_id'],
            'device_id': device_id, 'items': items}


def validate_response(response, payload):
    """UUID alone is insufficient: reconcile the full normalized order snapshot."""
    if not isinstance(response, dict):
        raise OrderContractError('Response Order không hợp lệ')
    for key in ('client_order_uuid', 'session_id', 'device_id'):
        if response.get(key) != payload.get(key):
            raise OrderContractError('Response không khớp UUID/session/device đã chốt')
    if (not integer(response.get('id'), 1, 2147483647) or
            not re.fullmatch(r'SS-[A-F0-9]{32}', str(response.get('order_code', ''))) or
            response.get('status') not in {'recorded', 'confirmed', 'cancelled'} or
            response.get('payment_status') not in {'unpaid', 'pending', 'paid', 'expired', 'cancelled', 'needs_review'}):
        raise OrderContractError('Response thiếu ID/mã/trạng thái Order hợp lệ')
    expected = {i['product_id']: i for i in payload['items']}
    lines = response.get('items')
    if not isinstance(lines, list) or len(lines) != len(expected):
        raise OrderContractError('Response không khớp số dòng Order')
    seen = set()
    for line in lines:
        pid = line.get('product_id')
        if type(pid) is not int or pid in seen or pid not in expected:
            raise OrderContractError('Response có product_id không khớp')
        seen.add(pid)
        item = expected[pid]
        if (type(line.get('price_per_kg_snapshot')) is not int or
                type(line.get('additions_count')) is not int or
                number(line.get('weight_g')) != number(item['weight_g']) or
                line.get('price_per_kg_snapshot') != item['expected_price_per_kg_vnd'] or
                line.get('additions_count') != item['additions_count'] or
                type(line.get('line_total_vnd')) is not int or line['line_total_vnd'] != amount([item])):
            raise OrderContractError('Response khác gram/giá/số lượt/thành tiền đã chốt')
    if (type(response.get('total_amount_vnd')) is not int or
            response['total_amount_vnd'] != amount(payload['items']) or
            number(response.get('total_weight_g')) != sum_grams(i['weight_g'] for i in payload['items'])):
        raise OrderContractError('Response khác tổng Order đã chốt')
    return response
