"""Bounded background delivery of immutable orders, independent of UART/AI/UI."""
import logging
import random
import threading
import time

from backend_service import BackendService, BackendServiceError, BackendHTTPError
from order_payload import validate_response, OrderContractError


class OrderSyncWorker:
    def __init__(self, cart, backend_factory=BackendService, clock=time.time):
        self.cart, self.backend_factory, self.clock = cart, backend_factory, clock
        self._wake, self._stop = threading.Event(), threading.Event()
        self._thread = None

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name='order-outbox', daemon=True)
        self._thread.start()

    def notify(self):
        self._wake.set()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=12)
            if self._thread.is_alive():
                raise RuntimeError('Outbox worker has not stopped; database must stay open')
            self._thread = None

    def _run(self):
        while not self._stop.is_set():
            self._wake.clear()
            try:
                if self.sync_once():
                    continue
            except Exception:
                # Avoid logging raw server bodies/credentials. Lease recovers after crash/failure.
                logging.error('Order outbox local processing failed; retained for recovery')
            self._wake.wait(1)

    def sync_once(self):
        claim = self.cart.claim_outbox(self.clock())
        if claim is None:
            return False
        if self.cart.order_guarded(claim['uuid']):
            return True
        try:
            try:
                backend = self.backend_factory()
            except BackendServiceError:
                self.cart.resolve_outbox(claim, 'BLOCKED', error='Cấu hình URL/Device key không hợp lệ; cần người vận hành xử lý')
                return True
            response = None
            if claim['attempts'] > 1:
                try:
                    response = backend.get_order(claim['uuid'])
                except BackendHTTPError as exc:
                    if exc.status != 404:
                        raise
            if response is None:
                if self.cart.order_guarded(claim['uuid']):
                    return True
                response = backend.create_order(claim['payload'])
            validate_response(response, claim['payload'])
            status = getattr(backend, 'last_http_status', None)
            self.cart.resolve_outbox(claim, 'SYNCED', response=response,
                                     http_status=status if type(status) is int else None)
        except BackendHTTPError as exc:
            from retired_orders import outcome
            terminal = outcome(exc,claim['uuid'])
            if terminal:
                self.cart.quarantine_order(claim['uuid'],terminal)
                return True
            if exc.status in {400, 401, 403, 404, 409, 422} or 400 <= exc.status < 500 and exc.status != 429:
                descriptions = {400: 'Sản phẩm inactive/đã xóa; cần đối soát catalog',
                    401: 'Sai/thiếu Device key; sửa cấu hình rồi đối soát',
                    403: 'Thiết bị không được phép gửi đơn', 404: 'Product ID/endpoint không tồn tại',
                    409: 'Xung đột UUID/payload hoặc giá catalog; cần đối soát, không đổi UUID',
                    422: 'Payload không hợp lệ; cần xử lý tích hợp'}
                self.cart.resolve_outbox(claim, 'BLOCKED', http_status=exc.status,
                                         error=descriptions.get(exc.status, 'HTTP client error; cần đối soát'))
            else:
                self._retry(claim, exc.status)
        except OrderContractError:
            self.cart.resolve_outbox(claim, 'BLOCKED', error='Response không khớp đơn đã chốt; cần đối soát UUID/payload')
        except BackendServiceError:
            self._retry(claim)
        return True

    def _retry(self, claim, status=None):
        delay = min(60, 2 ** min(claim['attempts']-1, 6) + random.uniform(0, 1))
        self.cart.resolve_outbox(claim, 'PENDING_SYNC', http_status=status,
                                 error='Chưa nhận xác nhận Backend; sẽ tra UUID rồi gửi lại nguyên payload',
                                 next_retry_at=self.clock()+delay)
