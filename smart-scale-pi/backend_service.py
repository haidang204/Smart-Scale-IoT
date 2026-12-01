"""Small Device API client; does not depend on Pi camera or AI packages."""

import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, ProxyHandler, build_opener
from backend_connection import ConnectionError, NoRedirect, get_manager

# Never forward device credentials via redirects or an ambient HTTP proxy.
urlopen = build_opener(ProxyHandler({}), NoRedirect()).open


ENV_FILE = Path(__file__).resolve().parent / ".env"


class BackendServiceError(Exception):
    """A configuration, network, HTTP, or response error from the backend."""


class BackendDeliveryUnknown(BackendServiceError):
    """A POST may have reached the backend even though its response was lost."""


class BackendHTTPError(BackendServiceError):
    def __init__(self, status, *, code=None, client_order_uuid=None, retryable=None, order_uuid=None):
        self.status = status
        self.code, self.client_order_uuid, self.retryable = code, client_order_uuid, retryable
        self.order_uuid = order_uuid
        super().__init__(f"HTTP {status} from Device API")


def _setting(name: str) -> str:
    """Use the process environment first, then an optional local .env file."""
    if name in os.environ:
        return os.environ[name].strip()
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise BackendServiceError("Cannot read Pi .env configuration") from exc

    for line in lines:
        key, separator, value = line.strip().partition("=")
        if separator and key.strip() == name:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value
    return ""


class BackendService:
    def __init__(self, timeout: float = 4.0, *, base_url=None) -> None:
        try:
            base_url = (get_manager(_setting("BACKEND_BASE_URL")).active_url
                        if base_url is None else base_url).rstrip("/")
        except ConnectionError as exc:
            raise BackendServiceError('Invalid Backend connection configuration') from exc
        api_key = _setting("DEVICE_API_KEY")
        try:
            parsed = urlsplit(base_url)
            host = parsed.hostname
            port = parsed.port
        except ValueError as exc:
            raise BackendServiceError("Set a valid BACKEND_BASE_URL in the Pi environment or .env") from exc
        if (parsed.scheme not in {"http", "https"} or not host or parsed.query
                or parsed.fragment or parsed.path or parsed.username or parsed.password or port == 0):
            raise BackendServiceError("Set a valid BACKEND_BASE_URL in the Pi environment or .env")
        if not api_key:
            raise BackendServiceError("Set DEVICE_API_KEY in the Pi environment or .env")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.base_url = base_url
        self.api_key = api_key
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict | None = None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"X-Device-Key": self.api_key, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                self.last_http_status = response.status
                return json.load(response)
        except HTTPError as exc:
            code = exc.code
            fields = {}
            # Only these two endpoints have the retired-order contract.
            import re
            from uuid import UUID
            match = re.fullmatch(r'/device/orders/([0-9A-Fa-f-]{36})', path)
            requested = (payload or {}).get('client_order_uuid') if method == 'POST' and path == '/device/orders' else match[1] if method == 'GET' and match else None
            if requested:
                try:
                    fields['order_uuid'] = str(UUID(str(requested)))
                    detail = json.loads(exc.read(8193)).get('detail')
                    if isinstance(detail, dict):
                        if detail.get('code') in {'ORDER_RETIRED','ORDER_IDENTITY_CONFLICT','ORDER_GUARD_UNAVAILABLE'}:
                            fields['code'] = detail['code']
                        if type(detail.get('retryable')) is bool:fields['retryable'] = detail['retryable']
                        try:fields['client_order_uuid'] = str(UUID(str(detail.get('client_order_uuid'))))
                        except (ValueError,TypeError,AttributeError):pass
                except (ValueError,TypeError,AttributeError,UnicodeError,OSError):
                    pass
            # Legacy shutdown is terminal and has no Order retirement identity.
            if method == 'POST' and path == '/device/transactions' and code == 410:
                try:
                    detail = json.loads(exc.read(8193)).get('detail')
                    if (isinstance(detail, dict) and detail.get('code') == 'LEGACY_TRANSACTION_DISABLED'
                            and detail.get('retryable') is False):
                        fields.update(code='LEGACY_TRANSACTION_DISABLED', retryable=False)
                except (ValueError, TypeError, AttributeError, UnicodeError, OSError):
                    pass
            exc.close()
            raise BackendHTTPError(code, **fields) from None
        except (URLError, TimeoutError, OSError) as exc:
            error = BackendDeliveryUnknown if method == "POST" else BackendServiceError
            raise error("Device API unavailable or timed out") from exc
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise BackendServiceError("Invalid JSON response from Device API") from exc

    def get_products(self) -> list[dict]:
        products = self._request("GET", "/device/products")
        if not isinstance(products, list) or not all(isinstance(item, dict) for item in products):
            raise BackendServiceError("Invalid product catalog response")
        return products

    def get_order_products(self):
        rows = self._request("GET", "/device/order-products")
        if not isinstance(rows, list):
            raise BackendServiceError("Invalid Order catalog")
        ids, codes = set(), set()
        for row in rows:
            if (not isinstance(row, dict) or type(row.get("product_id")) is not int or
                    not 1 <= row["product_id"] <= 2147483647 or
                    not isinstance(row.get("product_code"), str) or not row["product_code"] or
                    type(row.get("price_per_kg_vnd")) is not int or
                    not 0 <= row["price_per_kg_vnd"] <= 2147483647 or
                    row["product_id"] in ids or row["product_code"] in codes):
                raise BackendServiceError("Invalid Order catalog ID/SKU/price")
            ids.add(row["product_id"])
            codes.add(row["product_code"])
        return rows

    def create_order(self, payload):
        order = self._request("POST", "/device/orders", payload)
        if self.last_http_status not in (200, 201):
            raise BackendServiceError("Unexpected Order acknowledgement status")
        return order

    def get_order(self, client_order_uuid):
        from uuid import UUID
        UUID(client_order_uuid)
        order = self._request("GET", f"/device/orders/{client_order_uuid}")
        if self.last_http_status != 200:
            raise BackendServiceError("Unexpected Order lookup status")
        return order

    def _payment_request(self, client_order_uuid, suffix, payload=None, method="POST"):
        from uuid import UUID
        UUID(client_order_uuid)
        result = self._request(method, f"/device/orders/{client_order_uuid}/payments{suffix}", payload)
        if self.last_http_status != 200:
            raise BackendServiceError("Unexpected payment acknowledgement")
        return result

    def create_qr(self, client_order_uuid, request_id):
        return self._payment_request(client_order_uuid, "/qr", {"request_id": request_id})

    def confirm_cash(self, client_order_uuid, request_id):
        return self._payment_request(client_order_uuid, "/cash/confirm",
                                     {"request_id": request_id, "confirmed": True})

    def get_payments(self, client_order_uuid):
        return self._payment_request(client_order_uuid, "", method="GET")

    def cancel_payment(self, client_order_uuid, payment_id):
        if type(payment_id) is not int or payment_id < 1:
            raise ValueError("Invalid PaymentRead.id")
        return self._payment_request(client_order_uuid, f"/{payment_id}/cancel")

    def create_transaction(
        self, product_code: str, weight_g: float, confidence: float, image_path: str
    ) -> dict:
        """Deprecated legacy client; production uses Orders/Payments. No retry/fallback.

        LEGACY_TRANSACTION_DISABLED (410) is terminal, never a paid receipt.
        """
        transaction = self._request(
            "POST",
            "/device/transactions",
            {
                "product_code": product_code.strip().lower(),
                "weight_g": weight_g,
                "confidence": confidence,
                "image_path": image_path,
            },
        )
        if not isinstance(transaction, dict):
            raise BackendServiceError("Invalid transaction response")
        return transaction

    def get_catalog(self, etag=None):
        headers={"X-Device-Key":self.api_key,"Accept":"application/json"}
        if etag:headers['If-None-Match']=etag
        request=Request(self.base_url+'/device/catalog',headers=headers,method='GET')
        try:
            with urlopen(request,timeout=self.timeout) as response:
                if response.status!=200:raise BackendServiceError('Unexpected catalog status')
                return json.load(response),response.headers.get('ETag')
        except HTTPError as exc:
            status=exc.code;exc.close()
            if status==304:return None,etag
            raise BackendHTTPError(status) from None
        except (URLError,TimeoutError,OSError,ValueError) as exc:
            raise BackendServiceError('Catalog unavailable or invalid') from exc

    def open_catalog_events(self, revision=None):
        headers={"X-Device-Key":self.api_key,"Accept":"text/event-stream"}
        if revision:headers['Last-Event-ID']=revision
        try:
            response=urlopen(Request(self.base_url+'/device/catalog/events',headers=headers),timeout=5)
            if response.headers.get_content_type()!='text/event-stream':
                response.close();raise BackendServiceError('Invalid SSE content type')
            response.fp.raw._sock.settimeout(45)
            return response
        except HTTPError as exc:
            status=exc.code;exc.close();raise BackendHTTPError(status) from None
        except (URLError,OSError,AttributeError) as exc:
            raise BackendServiceError('Catalog stream unavailable') from exc
