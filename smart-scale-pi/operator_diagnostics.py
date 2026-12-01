"""Opt-in, bounded diagnostics. Never accept bodies, headers, tokens or exceptions."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import ipaddress
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

LOG_PATH = Path(__file__).resolve().parent / 'data/operator-unlock-diagnostic.jsonl'
_context = ContextVar('operator_diagnostic_context', default={})
_lock = threading.Lock()
_count = 0
_last_poll = 0.0
PATHS = {'/', '/connection.js', '/app.js', '/api/state', '/api/operator/login',
         '/api/operator/logout', '/api/operator/connection'}
REASONS = {'REQUEST', 'RESPONSE', 'CLIENT_DISCONNECT', 'RATE_LIMIT', 'PASSWORD_FORMAT',
           'CREDENTIAL_FILE_MISSING', 'CREDENTIAL_FILE_UNREADABLE', 'CREDENTIAL_FILE_INVALID',
           'PASSWORD_MISMATCH', 'SESSION_CREATED', 'SESSION_REPLACED', 'SESSION_VALID',
           'SESSION_MISSING', 'SESSION_UNKNOWN', 'SESSION_EXPIRED', 'LOGOUT',
           'LOCAL_PEER_REJECTED', 'LOCAL_HOST_REJECTED', 'LOCAL_FETCH_SITE_REJECTED',
           'LOCAL_ORIGIN_REJECTED', 'MANAGER_UNAVAILABLE', 'LOCAL_PEER_CHECK'}


def enabled():
    return os.environ.get('SMART_SCALE_OPERATOR_DIAGNOSTICS') == '1'


def record(*, reason, auth=None, status=None, client_disconnect=False, peer_info=None):
    global _count, _last_poll
    if not enabled():
        return
    row = dict(_context.get())
    row['reason'] = reason if reason in REASONS else 'UNKNOWN'
    if auth in ('created', 'valid', 'denied', 'invalidated'):
        row['auth'] = auth
    if type(status) is int:
        row['status'] = status
    if client_disconnect:
        row['client_disconnect'] = True
    if reason == 'LOCAL_PEER_CHECK' and peer_info is not None:
        row['peer'] = peer_info
    with _lock:
        if _count >= 400:
            return
        if row.get('path') == '/api/state' and not client_disconnect:
            if reason != 'RESPONSE' or time.monotonic() - _last_poll < 10:
                return
            _last_poll = time.monotonic()
        _count += 1
        line = json.dumps(row, separators=(',', ':'), sort_keys=True)
        logging.getLogger('smart_scale.operator').warning('OPERATOR_DIAG %s', line)
        try:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size >= 524288:
                return
            fd = os.open(LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w') as output:
                if os.fstat(output.fileno()).st_mode & 0o077:
                    return
                output.write(line + '\n')
        except OSError:
            # Diagnostic storage failure must not change auth or application behavior.
            pass


def peer(handler):
    """Observe numeric socket addresses only; never inspect HTTP headers or bodies."""
    if not enabled():
        return

    def address(value):
        result = {'type': type(value).__name__ if type(value) in (tuple, list, str) else 'other'}
        if type(value) not in (tuple, list) or len(value) < 2:
            return result
        result['ip_type'] = 'str' if type(value[0]) is str else 'other'
        try:
            ip = ipaddress.ip_address(value[0]) if type(value[0]) is str else None
        except ValueError:
            ip = None
        if ip is not None:
            result.update(ip=str(ip), loopback=ip.is_loopback)
        if type(value[1]) is int and 0 <= value[1] <= 65535:
            result['port'] = value[1]
        return result

    info = {'handler': address(handler.client_address)}
    try:
        info['socket'] = address(handler.connection.getpeername())
        info['local'] = address(handler.connection.getsockname())
    except (AttributeError, OSError):
        info['socket_unavailable'] = True
    record(reason='LOCAL_PEER_CHECK', peer_info=info)


@contextmanager
def request(method, path, request_id=None):
    path = urlsplit(path).path
    safe_path = path if path in PATHS else '/api/operator/<other>' if path.startswith('/api/operator/') else '/other'
    rid = request_id if isinstance(request_id, str) and re.fullmatch('[a-f0-9]{16}', request_id) else secrets.token_hex(8)
    token = _context.set({'method': method if method in ('GET', 'POST') else 'OTHER',
                          'path': safe_path, 'request_id': rid})
    try:
        record(reason='REQUEST')
        yield rid
    finally:
        _context.reset(token)
