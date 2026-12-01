# Backend Smart Scale

FastAPI + SQLAlchemy/PostgreSQL; Alembic migrations 0001–0009. Entry API `app.main:app`; receiver `app.webhook_main:app`. Giữ catalog/reporting, orders/payment/webhook, legacy write gate và retired order guard.

Xem [cài đặt](../docs/INSTALL_WINDOWS.md), [kiến trúc](../docs/ARCHITECTURE.md), [thanh toán](../docs/PAYMENTS.md). Sao chép `.env.example` thành `.env` rồi thay placeholder bằng cấu hình local. Không có dữ liệu production hoặc mật khẩu admin mặc định trong repository.

`requirements.txt`: runtime; `requirements-dev.txt`: tests; `requirements-ops.txt`: QR tooling tùy chọn. Chưa có Python lockfile. Tests có SQLite fixtures và PostgreSQL tests cần DB riêng; không trỏ test về production. Scripts seed/live payment/clone cleanup chỉ chạy khi chủ động hiểu tác động. Công cụ cleanup dựa cohort/private evidence của lần vận hành cũ đã được loại khỏi public export; runtime guard và migrations vẫn giữ đầy đủ.
