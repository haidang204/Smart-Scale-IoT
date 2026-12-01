# Tiền mặt và SePay QR

Source giữ payment service, webhook route, models/schemas, reporting và migrations liên quan. Tiền mặt cần thao tác xác nhận theo API hiện hành. QR tạo payment attempt; chỉ hiển thị QR hoặc nhận callback từ browser không tự xác nhận tiền đã vào.

Trong môi trường mới, giữ `SEPAY_ENABLED=false` cho tới khi operator cấu hình bank code, account number và webhook key trong `.env` riêng. Dùng tài khoản/môi trường phát triển theo điều kiện của nhà cung cấp. Không có bank account, API key hoặc URL webhook production trong bản source này.

Receiver chạy loopback 8001, route `/api/webhooks/sepay`. Launcher dùng Tunnel forward vào receiver và in URL cho operator. Operator tự cấu hình webhook ở môi trường mới; key phải khớp header xác thực mà source yêu cầu. Không đưa key vào URL hoặc tài liệu. Named tunnel example chỉ là template, không được launcher tự nạp.

`live_sepay_test.py`, `operate_sepay_windows.py` và scripts verification là công cụ có tác động khi chủ động chạy; chúng không được chạy trong khâu export. `retired_clone_cleanup.py` được giữ để phục vụ kiểm thử clone tổng hợp và các test guard, không phải giấy phép cleanup production. Những công cụ cleanup gắn cohort/evidence private cũ không nằm trong bản export.
