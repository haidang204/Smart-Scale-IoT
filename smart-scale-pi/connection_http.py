"""Loopback-only operator API for connection settings; independent of Backend availability."""
import ipaddress
import json

from backend_connection import ConnectionError
from operator_access import OperatorAccess
import operator_diagnostics as diag


class ConnectionHTTP:
    def __init__(self, access=None):
        self.access = access if access is not None else OperatorAccess()

    def handle(self, handler, manager, method, path):
        def reply(status, body):
            handler._send(status, 'application/json; charset=utf-8',
                          json.dumps(body, ensure_ascii=False).encode())
        host = handler.headers.get('Host', '')
        port = handler.server.server_port
        allowed = {f'127.0.0.1:{port}', f'localhost:{port}'}
        diag.peer(handler)
        rejected = ('LOCAL_PEER_REJECTED' if not ipaddress.ip_address(handler.client_address[0]).is_loopback else
                    'LOCAL_HOST_REJECTED' if host not in allowed else
                    'LOCAL_FETCH_SITE_REJECTED' if handler.headers.get('Sec-Fetch-Site') == 'cross-site' else
                    'LOCAL_ORIGIN_REJECTED' if method == 'POST' and handler.headers.get('Origin') != 'http://' + host else None)
        if rejected:
            diag.record(reason=rejected, auth='denied', status=403)
            message = ('Kết nối không được nhận là loopback trên Pi. Không thể mở khóa. '
                       'Operator kiểm tra địa chỉ Kiosk và NAT/proxy; không cần đổi mật khẩu.'
                       if rejected == 'LOCAL_PEER_REJECTED' else
                       'Cài đặt chỉ dành cho operator trên màn hình Pi. Kiểm tra địa chỉ và nguồn trang Kiosk.')
            reply(403, {'code': 'LOCAL_ONLY', 'message': message})
            return
        payload = {}
        if method == 'POST':
            try:
                length = int(handler.headers.get('Content-Length', '0'))
                if (not 0 < length <= 4096 or
                        handler.headers.get('Content-Type', '').split(';')[0] != 'application/json'):
                    raise ValueError()
                payload = json.loads(handler.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError()
            except (ValueError, TypeError, UnicodeError):
                reply(400, {'message': 'Yêu cầu cài đặt không hợp lệ.'})
                return
        if method == 'POST' and path == '/api/operator/login':
            token = self.access.login(payload.get('password'))
            reply(200 if token else 403, {'token': token, 'message': 'Đã mở khóa 10 phút.' if token else
                                         'Chưa đăng ký, sai mật khẩu hoặc thử quá nhiều. Kiểm tra tại Pi.'})
            return
        authorization = handler.headers.get('Authorization', '')
        token = authorization.removeprefix('Bearer ') if authorization.startswith('Bearer ') else ''
        if not self.access.authorized(token):
            reply(401, {'code': 'OPERATOR_REQUIRED', 'message': 'Cần mở khóa operator; phiên có thể đã hết hạn.'})
            return
        if method == 'POST' and path == '/api/operator/logout':
            self.access.logout(token)
            reply(200, {'message': 'Đã khóa cài đặt.'})
            return
        if manager is None:
            diag.record(reason='MANAGER_UNAVAILABLE', status=503)
            reply(503, {'message': 'Connection Manager chưa được gắn vào phiên Main này.'})
            return
        try:
            if method == 'GET' and path == '/api/operator/connection':
                result = manager.status()
            elif method == 'POST' and path == '/api/operator/connection/discover':
                result = manager.discover(owner=token)
            elif method == 'POST' and path == '/api/operator/connection/check':
                result = manager.check(payload.get('ip'), payload.get('port', 8000), owner=token)
            elif method == 'POST' and path == '/api/operator/connection/save':
                result = manager.save(payload.get('check_id'), payload.get('mode'),
                                      payload.get('same_backend_confirmed'), ip=payload.get('ip'),
                                      port=payload.get('port', 8000), owner=token)
            elif method == 'POST' and path == '/api/operator/connection/cancel':
                result = manager.cancel_pending()
            elif method == 'POST' and path == '/api/operator/connection/repair':
                result = manager.repair_lkg()
            else:
                reply(404, {'message': 'Không có thao tác cài đặt này.'})
                return
            reply(200, result)
        except ConnectionError as exc:
            reply(409, {'code': exc.code, 'message': str(exc)})
        except (OSError, TypeError, ValueError, KeyError):
            reply(503, {'code': 'CONFIG_UNAVAILABLE', 'message': 'Không đọc/lưu được cấu hình. Giữ địa chỉ đang chạy; kiểm tra lại trạng thái.'})
