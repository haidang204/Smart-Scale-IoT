"""Local operator enrollment and short-lived settings sessions, separate from Device key.

Enrollment is explicitly run once at the Pi console. No default PIN and no
network enrollment endpoint. The connection config itself contains no secrets.
"""
import getpass
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import threading
import time

from backend_connection import ROOT, atomic_json
import operator_diagnostics as diag

OPERATOR_PATH = ROOT / 'data/operator-access.json'


class OperatorAccess:
    def __init__(self, path=OPERATOR_PATH, clock=time.monotonic):
        self.path, self.clock = Path(path), clock
        self.lock = threading.Lock()
        self.sessions = {}
        self.failures = []

    def login(self, password):
        with self.lock:
            now = self.clock()
            self.failures = [x for x in self.failures if now - x < 60]
            if len(self.failures) >= 5:
                diag.record(reason='RATE_LIMIT', auth='denied')
                return None
            self.failures.append(now)
            if not isinstance(password, str) or not 8 <= len(password) <= 128:
                diag.record(reason='PASSWORD_FORMAT', auth='denied')
                return None
            try:
                value = json.loads(self.path.read_text())
                if value['version'] != 1:
                    diag.record(reason='CREDENTIAL_FILE_INVALID', auth='denied')
                    return None
                actual = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(value['salt']), 240000).hex()
                if not hmac.compare_digest(actual, value['hash']):
                    diag.record(reason='PASSWORD_MISMATCH', auth='denied')
                    return None
            except FileNotFoundError:
                diag.record(reason='CREDENTIAL_FILE_MISSING', auth='denied')
                return None
            except OSError:
                diag.record(reason='CREDENTIAL_FILE_UNREADABLE', auth='denied')
                return None
            except (ValueError, KeyError, TypeError):
                diag.record(reason='CREDENTIAL_FILE_INVALID', auth='denied')
                return None
            self.failures.clear()
            # One console session; never persist the token or expose it in a URL.
            token = secrets.token_urlsafe(32)
            if self.sessions:
                diag.record(reason='SESSION_REPLACED', auth='invalidated')
            self.sessions = {token: now + 600}
            diag.record(reason='SESSION_CREATED', auth='created')
            return token

    def authorized(self, token):
        with self.lock:
            valid = isinstance(token, str) and self.clock() < self.sessions.get(token, 0)
            reason = ('SESSION_VALID' if valid else 'SESSION_MISSING' if not token else
                      'SESSION_EXPIRED' if isinstance(token, str) and token in self.sessions else 'SESSION_UNKNOWN')
            diag.record(reason=reason, auth='valid' if valid else 'denied')
            return valid

    def logout(self, token):
        with self.lock:
            self.sessions.pop(token, None)
            diag.record(reason='LOGOUT', auth='invalidated')


def enroll(path=OPERATOR_PATH):
    path = Path(path)
    if path.exists():
        raise SystemExit('Operator access already enrolled; retain it. Reset requires a separate local operator action.')
    password = getpass.getpass('Mật khẩu operator (8–128 ký tự, không dùng Device API Key): ')
    if not 8 <= len(password) <= 128 or password != getpass.getpass('Nhập lại: '):
        raise SystemExit('Mật khẩu không hợp lệ hoặc không khớp; chưa lưu.')
    salt = secrets.token_bytes(16)
    atomic_json(path, {'version': 1, 'salt': salt.hex(),
                      'hash': hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 240000).hex()})
    print('Đã tạo operator access private; không đổi .env hoặc Device API Key.')


if __name__ == '__main__':
    enroll()
