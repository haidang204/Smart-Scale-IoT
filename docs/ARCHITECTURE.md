# Kiến trúc phần mềm

`backend/app/main.py` tạo FastAPI API chính; `webhook_main.py` tạo receiver tối giản cho webhook. `api/` là route layer; `schemas/` xác thực payload; `services/` xử lý đơn, catalog, thanh toán và guard; `models/` là SQLAlchemy ORM; `core/` chứa config/auth/database và mã định danh. Alembic giữ lịch sử 0001–0009.

JWT dùng cho Admin, Device API Key cho thiết bị và webhook key riêng cho SePay. Tất cả lấy từ cấu hình private. Catalog hỗ trợ revision và event sync. Orders lưu snapshot; payments lưu attempt và đối chiếu webhook. Reporting đọc trạng thái phục vụ Admin. Retired order guard chặn replay UUID đã nghỉ; legacy transaction write endpoints trả lỗi terminal theo hợp đồng hiện có. Không gỡ gate hoặc migrations vì API legacy không còn nhận ghi mới.

Admin là React/TypeScript với Vite, Axios và React Router. Request auth được đưa vào header lúc chạy; tên field password/access_token trong schema và model không phải secret hardcoded. Fixture tests tạo dữ liệu tổng hợp; không dùng dữ liệu ngân hàng thực để demo.

STM32 đọc HX711 qua PA1 (DOUT), PA0 (SCK); UART USART1 PA9/PA10, 115200 baud theo source. Pi nối hardware với Backend; source Pi V2.1 đã được tích hợp; xem [Pi deployment](../smart-scale-pi/docs/DEPLOYMENT.md) và [model setup](../smart-scale-pi/MODEL_SETUP.md). Model không được kèm source; nghiệm thu đổi Wi-Fi vẫn chưa hoàn tất.
