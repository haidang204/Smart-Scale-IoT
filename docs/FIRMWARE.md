# Firmware STM32 và HX711

Project PlatformIO: `firmware/platformio.ini`, environment `bluepill_f103c8`, platform `ststm32`, board `bluepill_f103c8`, framework Arduino, upload protocol ST-Link. Serial monitor 115200; tự chọn COM đúng trên máy của bạn (không cố định COM9). Platform chưa pin version, nên cần ghi lại toolchain/framework versions của môi trường mới khi nghiệm thu build.

Source: `src/main.cpp`, `src/hx711.cpp`, header hoạt động `include/hx711.h`. Cấu hình build đặt include/ trước src/; không có header hx711.h trong src/. Bản `lib/hx711.h` khác nội dung và được giữ nguyên để bảo toàn source; file trực tiếp trong lib/ không phải một thư viện PlatformIO riêng và không nằm trong include build list hiện có. Không tự đổi include order hoặc thay header chỉ vì trùng tên.

PA1 là DOUT, PA0 là SCK; USART1 PA9/PA10 theo source, cần kiểm tra điện áp mức logic và wiring trước khi đấu nối. Không dùng hướng dẫn này thay cho đối chiếu sơ đồ mạch thực tế. [Calibration](../firmware/CALIBRATION.md) mô tả thao tác; bản chuẩn bị không thay hệ số, không flash, không xác nhận kết quả cân vật lý.

```powershell
Set-Location firmware
pio run -e bluepill_f103c8
```

Lệnh trên chỉ build; upload là thao tác hardware riêng do operator thực hiện khi được phép. Không chạy build hoặc upload trong source production chỉ để chuẩn bị GitHub. Host tests nằm trong `test/host/` và runner cần compiler C++ phù hợp. Kết quả host mock không chứng minh timing điện hoặc độ chính xác load cell.
