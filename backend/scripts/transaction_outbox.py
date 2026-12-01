"""Durable Device API delivery adapter, independent of camera, AI and UART.

Call enqueue only from an explicit checkout confirmation, with one persisted UUID
per sale. Repeatedly call flush from the application scheduler. No hardware hooks.
Only Python's standard library is needed when copying this module to a Pi.
"""

import argparse
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TransactionOutbox:
    def __init__(self, path: str | Path, base_url: str, device_key: str, timeout: float = 5):
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Set BACKEND_BASE_URL to an HTTP(S) URL without credentials")
        if not device_key.strip() or timeout <= 0:
            raise ValueError("A device key and positive timeout are required")
        self.path = str(path)
        self.base_url = base_url.rstrip("/")
        self.device_key = device_key
        self.timeout = timeout
        self.opener = build_opener(NoRedirect())
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS outbox (
                client_transaction_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt REAL NOT NULL DEFAULT 0, last_status INTEGER,
                backend_id INTEGER
            )""")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    def enqueue(self, payload: dict) -> str:
        if not isinstance(payload, dict):
            raise ValueError("Checkout payload must be a JSON object")
        if payload.get("sale_confirmed") is not True:
            raise ValueError("Checkout confirmation is required; never enqueue from STABLE")
        identity = str(UUID(payload["client_transaction_id"]))
        if type(payload.get("expected_price_per_kg")) is not int or payload["expected_price_per_kg"] < 0:
            raise ValueError("The confirmed price must be an integer VND/kg amount")
        content = json.dumps({**payload, "client_transaction_id": identity}, sort_keys=True, allow_nan=False)
        with self._connect() as db:
            db.execute("INSERT OR IGNORE INTO outbox(client_transaction_id,payload) VALUES (?,?)", (identity, content))
            stored = db.execute("SELECT payload FROM outbox WHERE client_transaction_id=?", (identity,)).fetchone()
            if stored["payload"] != content:
                raise ValueError("The checkout UUID already belongs to a different payload")
        return identity

    def entries(self) -> list[dict]:
        with self._connect() as db:
            return [dict(row) for row in db.execute("SELECT client_transaction_id,state,attempts,next_attempt,last_status,backend_id FROM outbox ORDER BY rowid")]

    def _send(self, payload: dict) -> dict:
        request = Request(self.base_url + "/device/transactions", method="POST",
                          data=json.dumps(payload, allow_nan=False).encode("utf-8"),
                          headers={"Content-Type": "application/json", "X-Device-Key": self.device_key})
        with self.opener.open(request, timeout=self.timeout) as response:
            if response.status not in (200, 201):
                raise ValueError("Unexpected transaction response")
            result = json.load(response)
        if not isinstance(result, dict) or result.get("client_transaction_id") != payload["client_transaction_id"] or type(result.get("id")) is not int or result["id"] <= 0:
            raise ValueError("Invalid checkout acknowledgement")
        return result

    def flush(self, limit: int = 20) -> dict[str, int]:
        if limit < 1:
            raise ValueError("limit must be positive")
        counts = {"synced": 0, "pending": 0, "blocked": 0}
        with self._connect() as db:
            rows = db.execute("SELECT * FROM outbox WHERE state='pending' AND next_attempt<=? ORDER BY rowid LIMIT ?", (time.time(), limit)).fetchall()
        for row in rows:
            state, http_status, backend_id = "pending", None, None
            try:
                result = self._send(json.loads(row["payload"]))
                state, backend_id = "synced", result["id"]
            except HTTPError as error:
                http_status = error.code
                # Auth/configuration, stale price and invalid payload need review.
                if 300 <= error.code < 500 and error.code not in (408, 429):
                    state = "blocked"
                error.close()
            except (URLError, OSError, TimeoutError, ValueError, HTTPException):
                # Includes lost responses and malformed JSON after a DB commit.
                pass
            attempts = row["attempts"] + 1
            next_attempt = time.time() + min(300, 2 ** min(attempts, 9))
            with self._connect() as db:
                # Other flushers may already have received an acknowledgement.
                db.execute("""UPDATE outbox SET state=?,attempts=?,next_attempt=?,last_status=?,backend_id=?
                              WHERE client_transaction_id=? AND state='pending'""",
                           (state, attempts, next_attempt, http_status, backend_id, row["client_transaction_id"]))
            counts[state] += 1
        return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["enqueue", "flush", "status"])
    parser.add_argument("--payload", type=Path, help="Confirmed checkout JSON (enqueue only)")
    args = parser.parse_args()
    try:
        outbox = TransactionOutbox(os.environ["TRANSACTION_OUTBOX_PATH"], os.environ["BACKEND_BASE_URL"], os.environ["DEVICE_API_KEY"])
        if args.command == "enqueue":
            if args.payload is None:
                parser.error("enqueue requires --payload")
            print(outbox.enqueue(json.loads(args.payload.read_text(encoding="utf-8"))))
        elif args.command == "flush":
            print(json.dumps(outbox.flush()))
        else:
            print(json.dumps(outbox.entries()))
    except (KeyError, ValueError, OSError):
        parser.exit(1, "Check environment configuration, outbox path and checkout payload.\n")


if __name__ == "__main__":
    main()
