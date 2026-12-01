# Calibration và UART

Giữ nguyên thuật toán, hệ số và layout lưu calibration của firmware đã export. Không có phép đo thực nghiệm mới trong đợt chuẩn bị này. Source xử lý tare, raw sampling và lưu calibration; xem `src/main.cpp` để đối chiếu protocol/command chính xác trước khi thao tác thiết bị.

HX711 dùng PA1 DOUT, PA0 SCK; USART1 PA9/PA10 ở 115200 baud. Dùng nguồn/mức logic phù hợp với STM32 và Pi. Chọn cổng serial của máy thực tế thay vì giả định cổng COM cũ.

Calibration vật lý cần mặt cân không tải, vật chuẩn có khối lượng đã biết và kiểm tra ổn định cơ khí/điện. Không suy ra sai số cân từ raw peak-to-peak hoặc từ việc lệnh lưu calibration thành công. Không thay hệ số hay flash chỉ để chuẩn bị repository. Chưa có tuyên bố xác nhận sai số/độ lặp lại trong bản V2.1 development này.

Header build sử dụng `include/hx711.h`; `lib/hx711.h` là bản khác được giữ nguyên, không tự thay thế. Xem [cấu hình firmware](../docs/FIRMWARE.md).
