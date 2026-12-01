"""Process-pinned Backend address, credential-free discovery and deferred changes.

V2.0 has no cryptographic server identity endpoint. Health is reachability only;
new addresses require an authenticated local operator's same-server attestation.
No application service, hardware, or SQLite writer is initialized here.
"""
from contextlib import closing
import errno
import ipaddress
import json
import math
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / 'data/backend-connection.json'
DB_PATH = ROOT / 'data/carts.sqlite3'


class ConnectionError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def manual_url(ip, port=8000):
    try:
        if not isinstance(ip, str) or ip != ip.strip():
            raise ValueError()
        address = ipaddress.IPv4Address(ip)
        if address.is_unspecified or address.is_multicast or str(address) == '255.255.255.255':
            raise ValueError()
        if type(port) is bool or not re_port(port):
            raise ValueError()
        return f'http://{address}:{int(port)}'
    except (ValueError, TypeError, ipaddress.AddressValueError):
        raise ConnectionError('INVALID_ADDRESS', 'Nhập IPv4 hợp lệ và port từ 1 đến 65535.') from None


def re_port(port):
    return (type(port) is int or isinstance(port, str) and port.isascii() and port.isdecimal()) and 1 <= int(port) <= 65535


def legacy_url(url):
    """Preserve existing http/https hostnames; reject ambiguous URL components."""
    try:
        value = url.rstrip('/')
        parsed = urlsplit(value)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.path
                or parsed.query or parsed.fragment or parsed.username or parsed.password
                or parsed.port == 0 or any(c.isspace() for c in value)):
            raise ValueError()
        return value
    except (ValueError, TypeError, AttributeError):
        raise ConnectionError('INVALID_ADDRESS', 'BACKEND_BASE_URL không hợp lệ.') from None


def network_routes():
    """At most the default-route candidates; prefer Wi-Fi, never scan a subnet."""
    try:
        result = subprocess.run(['ip', '-j', '-4', 'route', 'show', 'default'],
                                capture_output=True, text=True, timeout=2, check=True)
        rows = json.loads(result.stdout)
        routes = []
        for row in rows:
            gateway = str(ipaddress.IPv4Address(row['gateway']))
            interface = row['dev']
            if not isinstance(interface, str) or not interface:
                continue
            manual_url(gateway)
            routes.append({'gateway': gateway, 'interface': interface,
                           'metric': int(row.get('metric', 0))})
        return sorted(routes, key=lambda x: (not x['interface'].startswith(('wl', 'wlan')), x['metric'], x['interface']))
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return []


def probe(url):
    """GET /health only, no proxies, redirects, cookies, keys or auth handlers."""
    request = Request(url + '/health', headers={'Accept': 'application/json'}, method='GET')
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=3) as response:
            body = response.read(4097)
            if response.status != 200 or len(body) > 4096 or json.loads(body) != {'status': 'ok'}:
                return {'code': 'WRONG_SERVICE', 'message': 'Dịch vụ trả lời không đúng health contract; chưa xác minh danh tính.'}
        return {'code': 'IDENTITY_UNVERIFIED', 'reachable': True,
                'message': 'Kết nối được. Chưa xác minh danh tính; đối chiếu trực tiếp trên laptop qua kênh tin cậy.'}
    except (TimeoutError, socket.timeout):
        return {'code': 'TIMEOUT', 'message': 'Backend phản hồi quá chậm. Kiểm tra mạng và thử lại.'}
    except HTTPError as exc:
        exc.close()
        return {'code': 'WRONG_SERVICE', 'message': 'Backend trả HTTP lỗi hoặc chuyển hướng; không gửi Device key.'}
    except URLError as exc:
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            code = 'TIMEOUT'
        elif getattr(reason, 'errno', None) in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN):
            code = 'NO_NETWORK'
        elif getattr(reason, 'errno', None) == errno.ECONNREFUSED:
            code = 'BACKEND_NOT_RUNNING'
        else:
            code = 'NETWORK_ERROR'
        messages = {'TIMEOUT': 'Hết thời gian chờ Backend.', 'NO_NETWORK': 'Không có đường mạng tới Backend.',
                    'BACKEND_NOT_RUNNING': 'Chưa có Backend lắng nghe. Kiểm tra Windows Startup Manager.',
                    'NETWORK_ERROR': 'Không kết nối được Backend. Kiểm tra Wi-Fi, IP và firewall.'}
        return {'code': code, 'message': messages[code]}
    except (OSError, ValueError, UnicodeError):
        return {'code': 'WRONG_SERVICE', 'message': 'Phản hồi không hợp lệ; chưa xác minh danh tính Backend.'}


def safety_check(path=DB_PATH):
    """A read-only snapshot; no CartService, schema creation or state mutations."""
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            current = db.execute('SELECT document FROM carts JOIN cart_current USING(session_id)').fetchall()
            if len(current) != 1:
                raise ValueError()
            cart = json.loads(current[0][0])
            if not isinstance(cart, dict) or not isinstance(cart.get('items'), list):
                raise ValueError('Invalid cart state')
            if cart['status'] != 'ACTIVE' or cart['items']:
                return 'CHECKOUT_ACTIVE'
            for state, until, token in db.execute('SELECT state,lease_until,lease_token FROM order_outbox'):
                if until != 0 or token is not None:
                    return 'OUTBOX_LEASE'
                if state != 'SYNCED':
                    return 'OUTBOX_UNRESOLVED'
            for document, until, token in db.execute('SELECT document,lease_until,lease_token FROM payment_sessions'):
                p = json.loads(document)
                if not isinstance(p, dict):
                    raise ValueError('Invalid payment state')
                if until != 0 or token is not None:
                    return 'PAYMENT_LEASE'
                if p.get('phase') != 'SUCCESS' or p.get('payment_status') != 'paid' or p.get('sync_status') != 'SYNCED':
                    return 'PAYMENT_UNRESOLVED'
            return None
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        return 'STATE_UNAVAILABLE'


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_config(value):
    if not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != 1:
        raise ValueError('Invalid connection config')
    for key in ('active', 'last_known_good'):
        item = value.get(key)
        if not isinstance(item, dict) or not isinstance(item.get('url'), str):
            raise ValueError('Invalid address')
        if item['url'] and legacy_url(item['url']) != item['url']:
            raise ValueError('Noncanonical address')
        if (item.get('mode') not in ('AUTO', 'MANUAL') or
                item.get('trust') not in ('V2_ENV_OPERATOR_CONFIGURED', 'OPERATOR_SAME_BACKEND')):
            raise ValueError('Invalid binding')
    pending = value.get('pending')
    if pending is not None:
        if not isinstance(pending, dict) or not isinstance(pending.get('url'), str):
            raise ValueError('Invalid approval')
        parsed = urlsplit(pending['url'])
        if pending['url'] != manual_url(parsed.hostname, parsed.port or 8000):
            raise ValueError('Invalid pending address')
        expires = pending.get('expires_at')
        if (pending.get('mode') not in ('AUTO', 'MANUAL') or pending.get('trust') != 'OPERATOR_SAME_BACKEND'
                or type(expires) not in (int, float) or not math.isfinite(expires)
                or not isinstance(pending.get('network'), list)):
            raise ValueError('Invalid approval')
    return value


class ConnectionManager:
    def __init__(self, fallback, *, path=CONFIG_PATH, db_path=DB_PATH, checker=None,
                 routes=network_routes, prober=probe, clock=time.time, activate_pending=True):
        self.path, self.db_path = Path(path), Path(db_path)
        self.checker = checker if checker is not None else lambda: safety_check(self.db_path)
        self.routes, self.prober, self.clock = routes, prober, clock
        self.lock = threading.RLock()
        self.checked = {}
        self.notice = ''
        try:
            self.fallback = legacy_url(fallback) if fallback else ''
        except ConnectionError:
            self.fallback = ''
            self.notice = 'BACKEND_BASE_URL không hợp lệ; chỉ dùng cấu hình đã lưu hợp lệ.'
        initial = {'url': self.fallback, 'mode': 'AUTO', 'trust': 'V2_ENV_OPERATOR_CONFIGURED'}
        self.config = {'version': 1, 'active': initial, 'last_known_good': dict(initial), 'pending': None}
        self.config_valid = True
        try:
            self.config = validate_config(json.loads(self.path.read_text()))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            self.notice = 'Cấu hình lỗi; giữ cấu hình tốt trước đó. Cần operator kiểm tra.'
            self.config_valid = False
            try:
                self.config = validate_config(json.loads(self.path.with_suffix('.lkg.json').read_text()))
                self.config['pending'] = None
            except (OSError, ValueError, KeyError, TypeError):
                pass
        self.active_url = self.config['active']['url']
        # Pin once before any worker starts. Never hot-switch a running process.
        pending = self.config.get('pending')
        if activate_pending and self.config_valid and pending:
            if not 0 < pending['expires_at'] - self.clock() <= 600:
                self.notice = 'Phê duyệt đổi IP đã hết hạn; giữ cấu hình cũ.'
            elif pending['network'] != self.routes():
                self.notice = 'Mạng đã đổi sau phê duyệt; giữ cấu hình cũ, cần kiểm tra lại.'
            elif self.checker():
                self.notice = 'Còn giao dịch/outbox cần xử lý; chưa áp dụng địa chỉ mới.'
            elif not self.prober(pending['url']).get('reachable'):
                self.notice = 'Địa chỉ mới chưa kết nối được; giữ cấu hình cũ.'
            else:
                updated = dict(self.config, last_known_good=dict(self.config['active']),
                               active={k: pending[k] for k in ('url', 'mode', 'trust')}, pending=None)
                try:
                    atomic_json(self.path, updated)
                    self.config = updated
                    self.active_url = updated['active']['url']
                    self.notice = 'Đã áp dụng IP được operator xác nhận cùng Backend; HTTP LAN chưa có xác thực mật mã.'
                except OSError:
                    self.notice = 'Không lưu được cấu hình; giữ cấu hình cũ.'

    def status(self):
        with self.lock:
            return {'active_url': self.active_url, 'mode': self.config['active']['mode'],
                    'last_known_good_url': self.config['last_known_good']['url'],
                    'pending_url': (self.config.get('pending') or {}).get('url'),
                    'restart_required': bool(self.config.get('pending')), 'notice': self.notice,
                    'identity': 'OPERATOR_ATTESTATION_ONLY', 'automatic_identity_available': False,
                    'config_valid': self.config_valid}

    def discover(self, owner=''):
        routes = self.routes()
        candidates = [self.active_url, self.config['last_known_good']['url'], self.fallback]
        if routes:
            candidates.append(manual_url(routes[0]['gateway']))
        urls = list(dict.fromkeys(x for x in candidates if x))[:4]
        return {'candidates': [self.check_url(url, 'AUTO', owner) for url in urls],
                'network': 'DEFAULT_GATEWAY_FOUND' if routes else 'NO_DEFAULT_GATEWAY',
                'message': 'AUTO chỉ đề xuất. Health OK không chứng minh đúng Backend.'}

    def check(self, ip, port=8000, *, owner=''):
        return self.check_url(manual_url(ip, port), 'MANUAL', owner)

    def check_url(self, url, mode='MANUAL', owner=''):
        with self.lock:
            # A failed repeat check invalidates any older success for this address.
            self.checked = {key: value for key, value in self.checked.items()
                            if value['url'] != url and 0 <= self.clock() - value['at'] <= 120}
            network = self.routes()
            result = dict(self.prober(url), url=url, identity_verified=False)
            if network != self.routes():
                return {'code': 'NETWORK_CHANGED', 'url': url, 'message': 'Mạng vừa đổi; cần kiểm tra lại.'}
            if result.get('reachable'):
                nonce = secrets.token_urlsafe(24)
                if len(self.checked) >= 8:
                    self.checked.clear()
                self.checked[nonce] = {'url': url, 'mode': mode, 'owner': owner,
                                       'at': self.clock(), 'network': network}
                result['check_id'] = nonce
            return result

    def save(self, check_id, mode, same_backend_confirmed, *, ip, port=8000, owner=''):
        url = manual_url(ip, port)
        with self.lock:
            checked = self.checked.get(check_id) if isinstance(check_id, str) else None
            if not self.config_valid:
                raise ConnectionError('CONFIG_CORRUPT', 'File cấu hình lỗi; dùng khôi phục cấu hình tốt trước đó.')
            if (mode not in ('AUTO', 'MANUAL') or not checked
                    or checked['url'] != url or checked['mode'] != mode or checked['owner'] != owner
                    or not 0 <= self.clock() - checked['at'] <= 120):
                raise ConnectionError('CHECK_REQUIRED', 'IP, port hoặc chế độ đã đổi; cần kiểm tra lại trước khi lưu.')
            if same_backend_confirmed is not True:
                raise ConnectionError('IDENTITY_UNVERIFIED', 'Chưa xác nhận đúng cùng Backend V2.0 qua kênh tin cậy.')
            if self.routes() != checked['network']:
                raise ConnectionError('NETWORK_CHANGED', 'Mạng vừa thay đổi; cần kiểm tra lại.')
            if not self.prober(url).get('reachable'):
                self.checked.pop(check_id, None)
                raise ConnectionError('CHECK_FAILED', 'Backend không còn kết nối được; giữ cấu hình cũ.')
            if self.routes() != checked['network']:
                raise ConnectionError('NETWORK_CHANGED', 'Mạng vừa thay đổi; cần kiểm tra lại.')
            blocked = self.checker()
            if blocked:
                raise ConnectionError(blocked, 'Không đổi kết nối khi có giỏ/checkout, payment, outbox hoặc dữ liệu cần đối soát: ' + blocked)
            pending = {'url': url, 'mode': mode, 'trust': 'OPERATOR_SAME_BACKEND',
                       'expires_at': self.clock() + 600, 'network': checked['network']}
            updated = dict(self.config, pending=pending)
            validate_config(updated)
            baseline = dict(self.config, pending=None)
            atomic_json(self.path.with_suffix('.lkg.json'), baseline)
            atomic_json(self.path, updated)
            self.config = updated
            self.checked.clear()
            return dict(self.status(), message='Đã lưu yêu cầu. Chưa đổi kết nối đang chạy; operator dừng an toàn và mở lại Main trong 10 phút.')

    def repair_lkg(self):
        with self.lock:
            if self.config_valid:
                return self.status()
            try:
                restored = validate_config(json.loads(self.path.with_suffix('.lkg.json').read_text()))
                restored['pending'] = None
                if restored['active']['url'] != self.active_url:
                    raise ValueError('Active address mismatch')
                atomic_json(self.path, restored)
            except (OSError, ValueError, KeyError, TypeError):
                raise ConnectionError('RECOVERY_UNAVAILABLE', 'Không có last-known-good hợp lệ; cần operator kiểm tra file private tại Pi.') from None
            self.config, self.config_valid = restored, True
            self.notice = 'Đã khôi phục file cấu hình tốt; không đổi địa chỉ đang chạy.'
            return self.status()

    def cancel_pending(self):
        with self.lock:
            if not self.config_valid:
                raise ConnectionError('CONFIG_CORRUPT', 'Cần khôi phục last-known-good trước.')
            updated = dict(self.config, pending=None)
            atomic_json(self.path, updated)
            self.config = updated
            return self.status()


_managers = {}
_managers_lock = threading.Lock()


def get_manager(fallback, *, activate_pending=False):
    # Main and every newly created BackendService share this process-pinned URL.
    with _managers_lock:
        key = (str(CONFIG_PATH), str(DB_PATH), fallback, activate_pending)
        if key not in _managers:
            _managers[key] = ConnectionManager(fallback, path=CONFIG_PATH, db_path=DB_PATH, activate_pending=activate_pending)
        return _managers[key]
