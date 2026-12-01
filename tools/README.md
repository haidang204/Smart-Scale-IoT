# Cài cloudflared trên Windows

Executable không được đóng gói trong source. Theo [Cloudflare Downloads chính thức](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/), tải executable Windows đúng kiến trúc từ [releases của Cloudflare](https://github.com/cloudflare/cloudflared/releases). Chọn phiên bản và kiểm tra checksum/nguồn phát hành theo tài liệu của release bạn tải.

Đổi tên executable thành `cloudflared.exe` và đặt trực tiếp trong thư mục này: `<repo>/tools/cloudflared.exe`. Startup Manager dùng đúng đường dẫn đó; chỉ cài ở PATH chưa đủ. File bị ignore. Sau khi tải, tự kiểm tra `tools/cloudflared.exe --version` tại clone mới. Không copy/ghi đè executable của hệ thống production để phục vụ repository.

Windows cần tự quản lý cập nhật theo hướng dẫn Cloudflare. Không đưa token, certificate, credential JSON hoặc log của tunnel vào Git. Launcher dùng Quick Tunnel, không cần nhúng token vào BAT. Named tunnel example ở Backend là template tùy chọn riêng.
