"""Local, dependency-free customer display for the Raspberry Pi kiosk."""

import json
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from product_image_cache import cached_image_filename
from cart_service import CartService, CartError, preview_add
from money import POLICY
from recognition_policy import valid_stable_weight
from order_payload import amount, OrderContractError
from connection_http import ConnectionHTTP
import operator_diagnostics as operator_diag


def send_ui_response(handler, status, content_type, body):
    """Handle only peer disconnects at the response boundary; never retry writes."""
    operator_diag.record(reason='RESPONSE', status=status)
    try:
        handler.send_response(status)
        handler.send_header('Content-Type', content_type)
        handler.send_header('Content-Length', str(len(body)))
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('X-Content-Type-Options', 'nosniff')
        handler.send_header('X-Frame-Options', 'DENY')
        if operator_diag.enabled():
            handler.send_header('X-Operator-Diagnostics', '1')
        handler.end_headers()
        handler.wfile.write(body)
        return True
    except (BrokenPipeError, ConnectionResetError):
        operator_diag.record(reason='CLIENT_DISCONNECT', status=status, client_disconnect=True)
        return False


ROOT = Path(__file__).resolve().parent
UI_DIR = ROOT / "ui"
PRODUCT_IMAGE_DIR = ROOT / "product_images"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/connection.js": ("connection.js", "text/javascript; charset=utf-8"),
    "/connection.css": ("connection.css", "text/css; charset=utf-8"),
}
IMAGE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*\.(?:jpg|jpeg|png|webp)\Z")
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".png": "image/png", ".webp": "image/webp"}
_MISSING_IMAGE_URL = object()


def product_image_url(product_code: str, image_url=_MISSING_IMAGE_URL) -> str | None:
    """Return only a local cached URL for Backend images."""
    code = product_code.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", code):
        return None
    if image_url is not _MISSING_IMAGE_URL:
        if not image_url:
            return None
        filename = cached_image_filename(code, PRODUCT_IMAGE_DIR / "cache")
        return f"/product-images/cache/{filename}" if filename else None
    # Keep support for existing local images when UIState is used without a catalog.
    for extension in IMAGE_TYPES:
        filename = f"{code}{extension}"
        path = PRODUCT_IMAGE_DIR / filename
        if path.is_file() and path.resolve().parent == PRODUCT_IMAGE_DIR.resolve():
            return f"/product-images/{filename}"
    return None


def display_product(product):
    return {"product_code": product["product_code"], "name": product["name"],
            "ai_label": product.get("ai_label"),
            "price_per_kg": product["price_per_kg"],
            "product_image_url": product_image_url(product["product_code"], product.get("image_url"))}


class UIState:
    """Thread-safe, local cart and nonblocking display transitions."""

    def __init__(self, result_seconds: float = 4.0, thank_you_seconds: float = 2.0,
                 clock=time.monotonic, cart=None) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._result_seconds = result_seconds
        self._thank_you_seconds = thank_you_seconds
        self._current: dict = {"state": "IDLE"}
        self._pending: dict | None = None
        self._result_until = 0.0
        self._thank_you_until = 0.0
        self.cart = cart if cart is not None else CartService(":memory:")
        self._cycle_token = None
        self._image_sources: dict[str, str | None] = {}
        self._catalog_products = None
        self._catalog_status = {"state":"STARTING","revision":None}
        self._learning_status = None
        self.payments = None

    def set_catalog(self, products) -> None:
        with self._lock:
            self._catalog_products = {p["product_code"]:dict(p) for p in products}
            self._current.pop('suggestions',None)
            self._image_sources = {product["product_code"]: product.get("image_url")
                                   for product in products}

    def set_catalog_status(self, status):
        with self._lock:self._catalog_status = dict(status)

    def set_recognition_notice(self, message):
        with self._lock:self._current["recognition_notice"] = message

    def set_recognition_context(self, uncertainty_kind, scene_status, image_quality_status):
        with self._lock:
            self._current.update(uncertainty_kind=uncertainty_kind,scene_status=scene_status,
                                 image_quality_status=image_quality_status)

    def set_learning_status(self, status):
        with self._lock:self._learning_status=dict(status)

    def set_suggestions(self, rows, cycle_id):
        with self._lock:
            self._current['suggestions']=[{**display_product(r['product']),
                'product_id':r['product'].get('id'),'evidence':r['evidence']} for r in rows]
            self._current['recognition_cycle']=cycle_id

    def session_id(self):
        return self.cart.snapshot()["session_id"]

    def set_cycle_token(self, token):
        with self._lock:
            self._cycle_token = token

    def _refresh(self, now: float) -> None:
        if self._current["state"] == "THANK_YOU":
            if now >= self._thank_you_until:
                self._current = {"state": "IDLE"}
                self._thank_you_until = 0.0
            return
        if self._current["state"] == "RESULT" and now >= self._result_until:
            self._current = self._pending or {"state": "IDLE"}
            self._pending = None
            if self._current["state"] == "RESULT":
                self._result_until = now + self._result_seconds

    def _set(self, snapshot: dict) -> None:
        with self._lock:
            now = self._clock()
            self._refresh(now)
            if self._current["state"] == "THANK_YOU":
                return
            if self._current["state"] == "RESULT" and now < self._result_until and snapshot["state"] in {"IDLE", "WEIGHING", "RECOGNIZING", "RESULT"}:
                # A completed next item takes priority over subsequent EMPTY packets.
                if self._pending is None or self._pending["state"] != "RESULT" or snapshot["state"] == "RESULT":
                    self._pending = snapshot
            else:
                self._current = snapshot
                self._pending = None
                self._result_until = now + self._result_seconds if snapshot["state"] == "RESULT" else 0.0

    def get_state(self) -> dict:
        with self._lock:
            self._refresh(self._clock())
            snapshot = self._current.copy()
            candidate = snapshot.pop('_preview_product', None)
            preview_origin = snapshot.pop('_preview_origin', None)
            snapshot['learning_status']=self._learning_status
            cart = self.cart.snapshot()
            items = cart["items"] if cart["status"] in {"ACTIVE", "PAYMENT"} else []
            snapshot["items"] = [{**item, "total_price": amount([{
                "weight_g": item["weight_g"], "expected_price_per_kg_vnd": item["price_per_kg"]}]),
                "product_image_url": product_image_url(
                item["product_code"], self._image_sources.get(item["product_code"], _MISSING_IMAGE_URL))}
                for item in items]
            snapshot["manual_selection_available"] = bool(self._cycle_token and cart["status"]=="ACTIVE"
                and valid_stable_weight(snapshot.get("weight_g")) and snapshot["state"] in {
                    "PREVIEW","SELECT_PRODUCT","LOW_CONFIDENCE","UNCERTAIN_MIXTURE"})
            snapshot["catalog_status"] = dict(self._catalog_status)
            warnings=[]
            if self._catalog_products is not None:
                for item in items:
                    product=self._catalog_products.get(item["product_code"])
                    if product is None or product.get("id")!=item.get("product_id"):
                        warnings.append(item["product_name"]+": hiện không bán hoặc danh mục đã thay đổi")
                    elif product["price_per_kg"]!=item["price_per_kg"]:
                        warnings.append(item["product_name"]+": giá đã đổi; giỏ giữ giá cũ, cần kiểm tra trước khi hoàn tất")
            snapshot["cart_warnings"]=warnings
            snapshot["pricing_ready"] = cart.get("pricing_policy") == POLICY
            if cart["status"] == "ACTIVE" and not snapshot["pricing_ready"]:
                warnings.append("Giỏ hàng cần nhân viên kiểm tra trước khi tiếp tục.")
            snapshot.update({"session_id": cart["session_id"], "order_id": cart["order_id"],
                             "cart_status": cart["status"], "payment_status": cart["payment_status"],
                             "sync_status": cart["sync_status"], "revision": cart["revision"],
                             "cycle_token": self._cycle_token,
                             "grand_total": sum(i["total_price"] for i in snapshot["items"]),
                             "total_weight_g": cart["total_weight_g"] if items else "0",
                             "checkout_notice": "Chọn tiền mặt hoặc QR; chỉ xác nhận sau khi nhận tiền.",
                             "payment": self.payments.snapshot() if self.payments else None,
                             "cash_outbox": self.payments.pending_cash() if self.payments else [],
                             "notifications": self.cart.notification_meta(),
                             "orders": self.cart.checkout_summary()})
            snapshot.update(preview_increment_amount_vnd=None,
                            preview_sku_total_after_add_vnd=None,
                            preview_cart_total_after_add_vnd=None, preview_context=None)
            if (snapshot["state"] == "PREVIEW" and candidate and self._cycle_token
                    and preview_origin == (cart["session_id"], self._cycle_token)
                    and snapshot["manual_selection_available"]):
                current = self._catalog_products.get(candidate["product_code"]) if self._catalog_products is not None else candidate
                if current and current.get("id") == candidate.get("id"):
                    try:
                        # cart is the SAME detached snapshot that supplied session/revision.
                        snapshot.update(preview_add(cart, current, snapshot["weight_g"], self._cycle_token))
                        snapshot["product"] = {**snapshot["product"],
                            "price_per_kg": snapshot["preview_context"]["snapshot_price_per_kg"]}
                    except (CartError, ValueError, KeyError):
                        pass  # Unknown is distinct from a valid increment of zero.
            return snapshot

    def set_idle(self) -> None:
        self._set({"state": "IDLE"})

    def set_weighing(self) -> None:
        self._set({"state": "WEIGHING"})

    def set_recognizing(self, weight_g: float | None = None) -> None:
        snapshot = {"state": "RECOGNIZING"}
        if weight_g is not None:
            snapshot["weight_g"] = weight_g
        self._set(snapshot)

    def set_select_product(self, products, ai_label, weight_g):
        self._set({"state": "SELECT_PRODUCT", "ai_label": ai_label,
                   "weight_g": weight_g, "products": [display_product(p) for p in products]})

    def set_manual_catalog(self, products, weight_g):
        self._set({"state": "MANUAL_CATALOG", "weight_g": weight_g,
                   "products": [display_product(p) for p in products]})

    def set_preview(self, product, weight_g, ai_label, memory_info=None):
        snapshot = {"state": "PREVIEW", "ai_label": ai_label,
                    "weight_g": weight_g, "product": display_product(product)}
        cart = self.cart.snapshot()
        prices = cart["price_snapshots"]
        snapshot['_preview_product'] = dict(product)
        snapshot['_preview_origin'] = (cart['session_id'], self._cycle_token)
        if product["product_code"] in prices:
            snapshot["product"]["price_per_kg"] = prices[product["product_code"]]
            snapshot["price_snapshot"] = True
        if memory_info:
            snapshot["memory"] = memory_info
        self._set(snapshot)

    def set_low_confidence(self, products, weight_g, ai_label=None, confidence=None,
                           show_retry=True):
        snapshot = {"state": "LOW_CONFIDENCE", "weight_g": weight_g,
                    "ai_label": ai_label, "confidence": confidence,
                    "show_retry": show_retry}
        if show_retry:
            snapshot["products"] = [display_product(p) for p in products]
        self._set(snapshot)

    def set_multi_class(self, weight_g=None):
        self._set({"state": "MULTI_CLASS", "weight_g": weight_g})

    def set_uncertain_mixture(self, weight_g=None):
        self._set({"state": "UNCERTAIN_MIXTURE", "weight_g":weight_g})

    def set_submitting(self):
        self._set({"state": "SUBMITTING"})

    def clear_added(self):
        with self._lock:
            self._current = {"state": "IDLE"}
            self._pending = None
            self._result_until = 0.0

    def show_added(self, item):
        item = {**item, "total_price": amount([{
            "weight_g": item["weight_g"], "expected_price_per_kg_vnd": item["price_per_kg"]}])}
        self._set({"state": "RESULT", **item,
                   "product_image_url": product_image_url(item["product_code"],
                       self._image_sources.get(item["product_code"], _MISSING_IMAGE_URL))})

    def add_item(self, product_code, product_name, weight_g, price_per_kg,
                 total_price=None, session_id=None, product_id=None):
        """Local demo compatibility; production additions go through KioskFlow."""
        from uuid import uuid4
        try:
            cart = self.cart.add({"id": product_id, "product_code": product_code, "name": product_name,
                                  "price_per_kg": price_per_kg}, weight_g, str(uuid4()),
                                 session_id or self.session_id())
            self.show_added(next(i for i in cart["items"] if i["product_code"] == product_code))
            return True
        except CartError:
            return False

    def set_error(self, message: str, hint: str = "Vui lòng thử lại.") -> None:
        self._set({"state": "ERROR", "message": message, "hint": hint})

    def complete_session(self) -> bool:
        try:
            self.cart.finish(self.session_id())
        except (CartError, OrderContractError):
            return False
        self.show_closed()
        return True

    def show_closed(self, cancelled=False):
        with self._lock:
            self._pending = None
            self._result_until = 0.0
            self._current = {"state": "IDLE"}
            self._thank_you_until = 0.0



class UIServer(UIState):
    def __init__(self, host: str = "127.0.0.1", port: int = 8080,
                 result_seconds: float = 4.0, thank_you_seconds: float = 2.0,
                 clock=time.monotonic, cart=None) -> None:
        super().__init__(result_seconds=result_seconds, thank_you_seconds=thank_you_seconds, clock=clock, cart=cart)
        self.host = host
        self.port = port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._action_handler = None
        self.connection_manager = None
        self.connection_http = ConnectionHTTP()

    def set_action_handler(self, handler):
        self._action_handler = handler

    @property
    def url(self) -> str:
        port = self._server.server_port if self._server is not None else self.port
        return f"http://{self.host}:{port}"

    def start(self) -> None:
        if self._server is not None:
            return
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format: str, *_args) -> None:
                pass

            def do_GET(self) -> None:
                with operator_diag.request('GET', self.path, self.headers.get('X-Operator-Request-ID')):
                    self._get()

            def _get(self) -> None:
                path = urlsplit(self.path).path
                if path.startswith('/api/operator/'):
                    state.connection_http.handle(self, state.connection_manager, 'GET', path)
                    return
                if path == "/api/state":
                    body = json.dumps(state.get_state(), ensure_ascii=False).encode("utf-8")
                    self._send(200, "application/json; charset=utf-8", body)
                elif path == "/api/notifications":
                    try:
                        page = int(parse_qs(urlsplit(self.path).query).get("page", ["0"])[0])
                        result = state.cart.notifications(page)
                        self._send(200, "application/json; charset=utf-8", json.dumps(result, ensure_ascii=False).encode())
                    except (ValueError, sqlite3.Error):
                        self._send(400, "application/json", b'{"message":"Notifications unavailable"}')
                elif path in STATIC_FILES:
                    filename, content_type = STATIC_FILES[path]
                    try:
                        body = (UI_DIR / filename).read_bytes()
                    except OSError:
                        self._send(500, "text/plain; charset=utf-8", b"UI file unavailable")
                    else:
                        self._send(200, content_type, body)
                elif path.startswith("/product-images/"):
                    image_path = path.removeprefix("/product-images/")
                    cached = image_path.startswith("cache/")
                    filename = image_path.removeprefix("cache/") if cached else image_path
                    if not IMAGE_NAME.fullmatch(filename):
                        self._send(404, "text/plain; charset=utf-8", b"Not found")
                        return
                    directory = PRODUCT_IMAGE_DIR / "cache" if cached else PRODUCT_IMAGE_DIR
                    file_path = directory / filename
                    if (file_path.resolve().parent != directory.resolve()
                            or cached and cached_image_filename(file_path.stem, directory) != filename):
                        self._send(404, "text/plain; charset=utf-8", b"Not found")
                        return
                    try:
                        body = file_path.read_bytes()
                    except OSError:
                        self._send(404, "text/plain; charset=utf-8", b"Not found")
                    else:
                        self._send(200, IMAGE_TYPES[file_path.suffix], body)
                else:
                    self._send(404, "text/plain; charset=utf-8", b"Not found")

            def do_POST(self) -> None:
                with operator_diag.request('POST', self.path, self.headers.get('X-Operator-Request-ID')):
                    self._post()

            def _post(self) -> None:
                path = urlsplit(self.path).path
                if path.startswith('/api/operator/'):
                    state.connection_http.handle(self, state.connection_manager, 'POST', path)
                    return
                actions = {"/api/select-product": "select", "/api/confirm-product": "confirm",
                           "/api/choose-again": "choose_again", "/api/open-catalog": "open_catalog",
                           "/api/retry": "retry", "/api/confirm-single-type": "confirm_single_type", "/api/remove-item": "remove_item",
                           "/api/undo-item": "undo_item", "/api/cancel-session": "cancel_session",
                           "/api/complete-session": "complete_session"}
                actions.update({"/api/payment/start": "payment_start",
                                "/api/payment/cash-confirm": "payment_cash_confirm",
                                "/api/payment/cancel": "payment_cancel_qr",
                                "/api/payment/cash": "payment_choose_cash",
                                "/api/payment/qr": "payment_choose_qr",
                                "/api/payment/recreate": "payment_recreate_qr",
                                "/api/payment/refresh": "payment_refresh",
                                "/api/payment/new-session": "payment_new_session"})
                if path == "/api/notifications/read":
                    try:
                        length = int(self.headers.get("Content-Length", "0"))
                        if not 0 < length <= 2048:
                            raise ValueError()
                        payload = json.loads(self.rfile.read(length))
                        result = state.cart.read_notifications(payload["entries"])
                        status = 200
                    except (ValueError, KeyError, TypeError, AttributeError):
                        status, result = 400, {"message": "Thông báo không hợp lệ"}
                    except sqlite3.Error:
                        status, result = 503, {"message": "Không thể cập nhật thông báo"}
                    self._send(status, "application/json; charset=utf-8", json.dumps(result).encode())
                    return
                if path not in actions:
                    self._send(404, "text/plain; charset=utf-8", b"Not found")
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 2048:
                        raise ValueError("Missing action context")
                    payload = json.loads(self.rfile.read(length))
                    if (not isinstance(payload, dict) or not isinstance(payload.get("session_id"), str)
                            or type(payload.get("revision")) is not int):
                        raise ValueError("Missing session/revision")
                    if actions[path] in {"select", "remove_item", "undo_item"}:
                        code = payload.get("product_code")
                        if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", code):
                            raise ValueError("Invalid product_code")
                    accepted = bool(state._action_handler and
                                    state._action_handler.dispatch_action(actions[path], payload))
                    result = {"accepted": accepted, "completed": accepted and path == "/api/complete-session" and state.payments is None,
                              "message": "" if accepted else "Thao tác đã cũ hoặc không hợp lệ. Vui lòng kiểm tra lại giỏ."}
                    if result["completed"]:
                        result.update(state.cart.notification_receipt(payload["session_id"]))
                    status = 200 if accepted else 409
                except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                    status, result = 400, {"accepted": False, "message": str(exc)}
                except (OSError, sqlite3.Error):
                    status, result = 503, {"accepted": False, "message": "Không thể lưu giỏ. Vui lòng thử lại."}
                self._send(status, "application/json; charset=utf-8",
                           json.dumps(result, ensure_ascii=False).encode("utf-8"))

            def _send(self, status: int, content_type: str, body: bytes) -> None:
                send_ui_response(self, status, content_type, body)

        server = ThreadingHTTPServer((self.host, self.port), Handler)
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, name="smart-scale-ui", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        server, thread = self._server, self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=2)
