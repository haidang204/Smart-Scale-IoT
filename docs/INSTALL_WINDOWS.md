# Cài đặt môi trường Windows riêng

## Backend và database

Tạo venv và cài requirements theo [README](../README.md). `requirements.txt` dùng FastAPI/SQLAlchemy/psycopg/Alembic/PyJWT/pwdlib và các dependency runtime; `requirements-dev.txt` bổ sung pytest/httpx. `requirements-ops.txt` chỉ bổ sung công cụ QR tùy chọn, không cần cho API cơ bản. Chưa có lockfile Python; kiểm tra resolver và versions trên môi trường mới, không suy ra tái lập tuyệt đối từ ranges.

Tạo PostgreSQL database và role riêng bằng công cụ quản trị bạn dùng. Sao chép `backend/.env.example` thành `.env` rồi thay mọi `REPLACE_*` bằng giá trị local. Tạo JWT secret, Device API Key và webhook key ngẫu nhiên, độc lập nhau; không dùng placeholder như khóa thật. Ví dụ tạo secret mà không ghi vào source:

```powershell
backend/.venv/Scripts/python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
```

Trong `backend/`, chỉ trên database mới do bạn chủ động tạo:

```powershell
.venv/Scripts/python.exe -m alembic upgrade head
.venv/Scripts/python.exe -m scripts.create_admin --username local_admin
```

Lệnh admin hỏi mật khẩu tương tác. Migrations 0001–0009 được giữ nguyên; launcher không tự migrate. Các lệnh trên là hướng dẫn cài mới, chưa được thực hiện trong đợt chuẩn bị export. Không trỏ các công cụ test/seed/cleanup đến production.

## Admin Web

Trong `admin-web/`, chạy `npm ci` theo `package-lock.json`, sao chép `.env.example` thành `.env`, đặt `VITE_API_BASE_URL` tương ứng. Không đặt secret vào biến VITE vì bundle gửi cho browser. Build bằng `npm run build`; dev bằng `npm run dev`. Thay `.env` cần restart dev server do operator thực hiện. Nếu thay dependencies phải cập nhật cả manifest và lockfile.

## Cloudflare

Theo [tools/README](../tools/README.md), tải executable Windows phù hợp từ Cloudflare, đặt đúng `tools/cloudflared.exe`. Không có binary kèm theo. Giữ riêng token/certificate/JSON credentials nếu dùng named tunnel. Launcher hiện dùng Quick Tunnel không yêu cầu nhúng token vào BAT.

## Launcher

Chạy `start-all.bat` từ root sau khi cấu hình xong. `start-backend.bat` và `start-admin.bat` là launcher thành phần; `start-sepay.bat` quản lý Receiver/Tunnel. Chuỗi helper: BAT → `scripts/windows/start-services.ps1` → `StartupManager.psm1` → `service-console.ps1` và `backend/scripts/startup_readiness.py`. Root được suy ra từ vị trí script; không cần tên ổ đĩa hoặc thư mục cố định. PowerShell phải cho phép chạy script theo policy của máy.

Probe kiểm tra schema ở chế độ read-only, cần revision `0009_retired_orders`. READY chỉ xuất hiện khi các dependency/identity/readiness checks thỏa mãn; template rỗng chưa thể READY. Không dùng `-InspectOnly` như một thao tác hoàn toàn offline: nó vẫn có thể đọc process/HTTP và probe DB. Bản chuẩn bị chỉ kiểm tra helper tĩnh, không gọi launcher.

## Kiểm thử riêng

Cài requirements-dev trong venv riêng. Chỉ chạy test sau khi kiểm tra fixture sử dụng SQLite memory hoặc PostgreSQL test database riêng. Những script `verify-*.mjs`, live payment/seed và PostgreSQL verification có thể ghi DB hoặc gọi HTTP; không phải smoke check an toàn cho production. Không có chỉ thị chạy full regression tự động khi cài đặt.
