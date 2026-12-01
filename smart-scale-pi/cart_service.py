"""Durable local carts. No network calls and no production order IDs."""

from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import threading
import time

from order_payload import build_payload, amount
import notifications
from uuid import uuid4
from money import POLICY, decimal_number, sum_grams, line_amount, has_milligram_precision

DEFAULT_DB = Path(__file__).resolve().parent / "data" / "carts.sqlite3"


class CartError(ValueError):
    pass


def decimal_value(value):
    try:
        return decimal_number(value)
    except ValueError as exc:
        raise CartError("Giá trị cân/giá không hợp lệ") from exc


def new_cart():
    return {"session_id": str(uuid4()), "order_id": None, "status": "ACTIVE",
            "payment_status": "UNPAID", "sync_status": "NOT_CONFIGURED",
            "revision": 0, "items": [], "price_snapshots": {}, "consumed_cycles": [],
            "pricing_policy": POLICY}


def totals(cart):
    """All calculations use Decimal grams and snapshot VND/kg, never float."""
    weight = Decimal(0)
    amount = 0
    for item in cart["items"]:
        grams = sum_grams(a["weight_g"] for a in item["additions"])
        item["weight_g"] = str(grams)
        item["addition_count"] = len(item["additions"])
        item["total_price"] = line_amount(grams, item["price_per_kg"])
        weight = sum_grams((weight, grams))
        amount += item["total_price"]
    cart["total_weight_g"] = str(weight)
    cart["total_amount"] = amount
    cart["item_count"] = len(cart["items"])
    return cart


def require_current_pricing(cart):
    if cart.get("pricing_policy") != POLICY:
        raise CartError("Giỏ hàng cần nhân viên kiểm tra trước khi tiếp tục.")


def project_add(cart, product, weight_g, cycle_token, **evidence):
    """Shared Add reducer on a detached document. No UUIDs, SQL or side effects."""
    require_current_pricing(cart)
    if cart["status"] != "ACTIVE":
        raise CartError("Giỏ đã thay đổi hoặc đã đóng. Vui lòng kiểm tra lại.")
    weight = decimal_value(weight_g)
    if weight <= 0 or weight > Decimal("1000000") or not has_milligram_precision(weight):
        raise CartError("Khối lượng phải > 0, <= 1000000 g và có tối đa 3 số lẻ")
    price = decimal_value(product.get("price_per_kg"))
    if price < 0 or price != price.to_integral_value() or price > Decimal("1000000000"):
        raise CartError("Catalog thiếu đơn giá VND/kg hợp lệ")
    code = product.get("product_code")
    if not isinstance(code, str) or not code.strip() or not cycle_token:
        raise CartError("Thiếu SKU chính thức hoặc mã lượt cân")
    if cycle_token in cart["consumed_cycles"]:
        raise CartError("Lượt cân này đã được thêm")
    result = deepcopy(cart)
    price = result["price_snapshots"].setdefault(code, int(price))
    item = next((i for i in result["items"] if i["product_code"] == code), None)
    if item is None:
        item = {"product_code": code, "product_id": product.get("id"),
                "product_name": product["name"], "price_per_kg": price, "additions": []}
        result["items"].append(item)
    else:
        price = item["price_per_kg"]
    item["additions"].append({"addition_id": cycle_token, "weight_g": str(weight),
                              "price_per_kg": price, **evidence})
    result["consumed_cycles"].append(cycle_token)
    result["revision"] += 1
    return totals(result)


def preview_add(cart, product, weight_g, cycle_token):
    projected = project_add(cart, product, weight_g, cycle_token)
    # Calculate both sides from additions using the same primitive, without writes.
    before = totals(deepcopy(cart))["total_amount"]
    item = next(i for i in projected["items"] if i["product_code"] == product["product_code"])
    return dict(preview_increment_amount_vnd=projected["total_amount"]-before,
                preview_sku_total_after_add_vnd=item["total_price"],
                preview_cart_total_after_add_vnd=projected["total_amount"],
                preview_context=dict(session_id=cart["session_id"], revision=cart["revision"],
                    cycle_token=cycle_token, product_code=product["product_code"],
                    weight_g=str(decimal_value(weight_g)), snapshot_price_per_kg=item["price_per_kg"]))


FROZEN_MONEY_KEYS = ("session_id", "items", "price_snapshots", "consumed_cycles",
                     "total_amount", "total_weight_g", "item_count", "checkout_total_amount",
                     "client_order_uuid", "pricing_policy")


class CartService:
    def __init__(self, path=DEFAULT_DB):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("CREATE TABLE IF NOT EXISTS carts (session_id TEXT PRIMARY KEY, document TEXT NOT NULL)")
        self._db.execute("CREATE TABLE IF NOT EXISTS cart_current (singleton INTEGER PRIMARY KEY CHECK(singleton=1), session_id TEXT NOT NULL)")
        self._db.execute("""CREATE TABLE IF NOT EXISTS order_outbox (
            client_order_uuid TEXT PRIMARY KEY, session_id TEXT NOT NULL UNIQUE,
            payload TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            next_retry_at REAL NOT NULL DEFAULT 0, lease_until REAL NOT NULL DEFAULT 0,
            lease_token TEXT, last_http_status INTEGER, last_error TEXT,
            response TEXT, created_at REAL NOT NULL)""")
        self._db.execute("CREATE INDEX IF NOT EXISTS outbox_due ON order_outbox(state, next_retry_at, lease_until)")
        self._db.execute("""CREATE TRIGGER IF NOT EXISTS order_payload_immutable
            BEFORE UPDATE OF payload, client_order_uuid, session_id ON order_outbox
            BEGIN SELECT RAISE(ABORT, 'Order payload is immutable'); END""")
        with self._transaction():
            import retired_orders
            retired_orders.initialize(self._db)
            notifications.initialize(self._db)
            if self._db.execute("SELECT session_id FROM cart_current").fetchone() is None:
                self._create()

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def _read(self):
        row = self._db.execute("SELECT document FROM carts JOIN cart_current USING(session_id)").fetchone()
        return json.loads(row[0])

    def _write(self, cart):
        row = self._db.execute("SELECT document FROM carts WHERE session_id=?", (cart["session_id"],)).fetchone()
        previous = json.loads(row[0]) if row else None
        if previous and previous["status"] != "ACTIVE":
            if any(previous.get(k) != cart.get(k) for k in FROZEN_MONEY_KEYS):
                raise CartError("Không được thay đổi số tiền hoặc sản phẩm của đơn đã chốt.")
        elif cart["status"] == "ACTIVE" and cart.get("pricing_policy") == POLICY:
            totals(cart)
        # Locked/historical or unconverted legacy documents are metadata-only.
        self._db.execute("INSERT OR REPLACE INTO carts VALUES (?, ?)",
                         (cart["session_id"], json.dumps(cart, ensure_ascii=False)))

    def _create(self):
        cart = new_cart()
        self._write(cart)
        self._db.execute("INSERT OR REPLACE INTO cart_current VALUES (1, ?)", (cart["session_id"],))
        return cart

    def snapshot(self):
        with self._lock:
            return self._read()

    def history(self, session_id):
        with self._lock:
            row = self._db.execute("SELECT document FROM carts WHERE session_id=?", (session_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def ensure_active(self):
        with self._transaction():
            cart = self._read()
            if cart["status"] in {"COMPLETED", "CANCELLED"}:
                # A payment receipt stays on screen until an explicit new session.
                if self._db.execute("SELECT 1 FROM sqlite_master WHERE name='payment_sessions'").fetchone():
                    row = self._db.execute('SELECT document FROM payment_sessions WHERE session_id=?',
                                           (cart['session_id'],)).fetchone()
                    if row and not json.loads(row[0]).get('acknowledged'):
                        return cart
                cart = self._create()
            return cart

    def _editable(self, session_id, revision=None, require_pricing=True):
        cart = self._read()
        if (cart["session_id"] != session_id or cart["status"] != "ACTIVE" or
                revision is not None and cart["revision"] != revision):
            raise CartError("Giỏ đã thay đổi hoặc đã đóng. Vui lòng kiểm tra lại.")
        if require_pricing:
            require_current_pricing(cart)
        return cart

    def add(self, product, weight_g, cycle_token, session_id, revision=None, **evidence):
        with self._transaction():
            cart = self._editable(session_id, revision)
            cart = project_add(cart, product, weight_g, cycle_token, **evidence)
            self._write(cart)
            return cart

    def remove(self, product_code, session_id, revision=None, undo=False):
        with self._transaction():
            cart = self._editable(session_id, revision)
            item = next((i for i in cart["items"] if i["product_code"] == product_code), None)
            if item is None:
                raise CartError("Sản phẩm không còn trong giỏ")
            if undo and len(item["additions"]) > 1:
                item["additions"].pop()
            else:
                cart["items"].remove(item)
            # Never unconsume cycle tokens, including after delete/undo.
            cart["revision"] += 1
            self._write(cart)
            return cart

    def finish(self, session_id, revision=None, cancel=False, products=None, device_id=None):
        with self._transaction():
            cart = self._editable(session_id, revision, require_pricing=not cancel)
            if not cancel and not cart["items"]:
                raise CartError("Giỏ trống")
            if cancel:
                cart["status"] = "CANCELLED"
                # Preserve archived contents; active UI hides cancelled lines.
            else:
                client_uuid = str(uuid4())
                payload = build_payload(cart, client_uuid, products, device_id)
                self._db.execute("""INSERT INTO order_outbox
                    (client_order_uuid, session_id, payload, state, created_at)
                    VALUES (?, ?, ?, 'PENDING_SYNC', ?)""", (client_uuid, session_id,
                    json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False), time.time()))
                notifications.upsert(self._db, client_uuid)
                cart.update(status="COMPLETED", sync_status="PENDING_SYNC",
                            client_order_uuid=client_uuid, checkout_total_amount=amount(payload['items']))
            cart["revision"] += 1
            self._write(cart)
            return cart

    def outbox_records(self):
        with self._lock:
            self._db.row_factory = sqlite3.Row
            try:
                return [dict(r) for r in self._db.execute("SELECT * FROM order_outbox ORDER BY created_at DESC")]
            finally:
                self._db.row_factory = None

    def checkout_summary(self):
        """Includes closed orders after the current cart has moved to a new session."""
        with self._lock:
            self._db.row_factory = sqlite3.Row
            try:
                records = [dict(r) for r in self._db.execute("""SELECT * FROM order_outbox
                    WHERE state!='SYNCED' OR client_order_uuid IN
                    (SELECT client_order_uuid FROM order_outbox WHERE state='SYNCED' ORDER BY created_at DESC LIMIT 5)
                    ORDER BY created_at DESC""")]
            finally:
                self._db.row_factory = None
        return [{"client_order_uuid": r["client_order_uuid"], "session_id": r["session_id"],
                 "sync_status": r["state"], "attempts": r["attempts"],
                 "last_http_status": r["last_http_status"], "last_error": r["last_error"],
                 "backend_order_id": (json.loads(r["response"]) if r["response"] else {}).get("id"),
                 "order_code": (json.loads(r["response"]) if r["response"] else {}).get("order_code"),
                 "payment_status": (json.loads(r["response"]) if r["response"] else {}).get("payment_status", "unpaid"),
                 "backend_status": (json.loads(r["response"]) if r["response"] else {}).get("status"),
                 "total_amount_vnd": amount(json.loads(r["payload"])["items"])}
                for r in records]

    def claim_outbox(self, now=None):
        now = time.time() if now is None else now
        with self._transaction():
            row = self._db.execute("""SELECT client_order_uuid, payload, attempts FROM order_outbox
                WHERE state='PENDING_SYNC' AND next_retry_at<=? AND lease_until<=?
                AND NOT EXISTS (SELECT 1 FROM local_retired_orders r WHERE r.client_order_uuid=order_outbox.client_order_uuid)
                ORDER BY created_at LIMIT 1""", (now, now)).fetchone()
            if row is None:
                return None
            token = str(uuid4())
            self._db.execute("""UPDATE order_outbox SET lease_until=?, lease_token=?, attempts=attempts+1
                WHERE client_order_uuid=?""", (now+30, token, row[0]))
            return {"uuid": row[0], "payload": json.loads(row[1]), "attempts": row[2]+1, "lease_token": token}

    def resolve_outbox(self, claim, state, *, response=None, error=None, http_status=None, next_retry_at=0):
        with self._transaction():
            result = self._db.execute("""UPDATE order_outbox SET state=?, response=?, last_error=?,
                last_http_status=?, next_retry_at=?, lease_until=0, lease_token=NULL
                WHERE client_order_uuid=? AND lease_token=? AND state='PENDING_SYNC'""",
                (state, json.dumps(response) if response else None, error, http_status,
                 next_retry_at, claim['uuid'], claim['lease_token']))
            if result.rowcount != 1:
                return False
            row = self._db.execute("SELECT document FROM carts WHERE session_id=?",
                                   (claim['payload']['session_id'],)).fetchone()
            cart = json.loads(row[0])
            cart['sync_status'] = state
            if response:
                cart.update(order_id=response['id'], order_code=response['order_code'],
                            backend_status=response['status'], payment_status=response['payment_status'].upper())
            # Status updates must not recompute or rewrite historical cart amounts.
            self._db.execute("UPDATE carts SET document=? WHERE session_id=?",
                             (json.dumps(cart, ensure_ascii=False), cart['session_id']))
            notifications.upsert(self._db, claim['uuid'])
            return True

    def resume_blocked(self, client_uuid):
        """Explicit operator action after reconciliation; NEVER change UUID/payload."""
        with self._transaction():
            import retired_orders
            if retired_orders.blocked(self._db,client_uuid):
                return False
            if self._db.execute("SELECT 1 FROM sqlite_master WHERE name='payment_sessions'").fetchone() and self._db.execute(
                    'SELECT 1 FROM payment_sessions p JOIN order_outbox o USING(session_id) WHERE o.client_order_uuid=?',(client_uuid,)).fetchone():
                return False
            r = self._db.execute("""UPDATE order_outbox SET state='PENDING_SYNC', next_retry_at=0
                WHERE client_order_uuid=? AND state='BLOCKED'""", (client_uuid,))
            if r.rowcount == 1:
                sid = self._db.execute("SELECT session_id FROM order_outbox WHERE client_order_uuid=?", (client_uuid,)).fetchone()[0]
                row = self._db.execute("SELECT document FROM carts WHERE session_id=?", (sid,)).fetchone()
                document = json.loads(row[0])
                document['sync_status'] = 'PENDING_SYNC'
                self._db.execute("UPDATE carts SET document=? WHERE session_id=?", (json.dumps(document), sid))
                notifications.upsert(self._db, client_uuid)
            return r.rowcount == 1

    def order_guarded(self, client_uuid):
        import retired_orders
        with self._lock:
            return retired_orders.blocked(self._db,client_uuid)

    def quarantine_order(self, client_uuid, classification, source='BACKEND_ORDER_ERROR'):
        import retired_orders
        with self._transaction():
            retired_orders.record(self._db,client_uuid,classification=classification,
                                  source=source,reason=classification)

    def notification_receipt(self, session_id):
        with self._lock:
            return notifications.receipt(self._db, session_id)

    def notification_meta(self):
        with self._lock:
            return notifications.metadata(self._db)

    def notifications(self, page=0):
        with self._lock:
            return notifications.listing(self._db, page)

    def read_notifications(self, entries):
        with self._transaction():
            return notifications.mark_read(self._db, entries)

    def close(self):
        with self._lock:
            self._db.close()
