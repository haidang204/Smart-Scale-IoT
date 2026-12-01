# Admin Web

React/TypeScript/Vite. Trong thư mục này chạy `npm ci`, sao chép `.env.example` thành `.env` và cấu hình `VITE_API_BASE_URL`. Scripts: `npm run dev`, `npm run build`, `npm run preview`; chưa có npm test script. `package-lock.json` là nguồn cài dependency chính xác của frontend; không copy node_modules.

Verification scripts trong `scripts/` dùng fixture riêng do `backend/scripts/preview_orders.py` tạo; có thể gọi HTTP và ghi dữ liệu. Không chạy chúng với Backend production. Các username/password tổng hợp phục vụ fixture không phải tài khoản sử dụng thật. Không đưa secret vào VITE variables. Xem [README chung](../README.md).
