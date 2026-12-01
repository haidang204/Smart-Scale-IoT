# Mạng cho môi trường mới

| Thành phần | Bind mặc định | Client |
|---|---|---|
| Backend | 0.0.0.0:8000 | Pi dùng IP LAN của máy Windows; browser local dùng loopback |
| Admin | 127.0.0.1:5173 | Browser trên Windows |
| SePay Receiver | 127.0.0.1:8001 | Tunnel forward tới loopback |
| PostgreSQL | Theo cài đặt local | Backend; không public trực tiếp |

Cấu hình `DATABASE_URL`, `CORS_ORIGINS` và `VITE_API_BASE_URL` cho môi trường mới. IP động có thể đổi sau khi chuyển Wi-Fi/LAN; cập nhật cấu hình riêng và địa chỉ Backend trên Pi sau khi source Pi đã được tích hợp. Không dùng IP/hostname cũ trong tài liệu production. Nếu cần Admin trên LAN, operator phải chủ động thay bind, cấu hình CORS/firewall và đánh giá quyền truy cập; launcher mặc định vẫn loopback.

Quick Tunnel xuất URL HTTPS mới; endpoint công khai là `<URL-của-tunnel>/api/webhooks/sepay`. Chỉ operator cấu hình SePay của môi trường mới. Không công bố URL live, token hoặc tài khoản ngân hàng trong Git. Không mở trực tiếp PostgreSQL hoặc toàn bộ API qua tunnel webhook.

Hai clone dùng cùng cổng sẽ xung đột. Startup Manager kiểm tra identity theo root và không kill dịch vụ của clone khác. Cài đặt tại thư mục mới không tự đổi các cổng mặc định.
