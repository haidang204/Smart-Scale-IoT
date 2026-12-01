# Smart Scale V2.1 — Development

Hệ thống cân thông minh kết hợp đo khối lượng, nhận diện rau củ/quả và quản lý bán hàng. Đồ án sử dụng STM32/HX711, Raspberry Pi 4, Camera IMX219, YOLO11n NCNN, Backend FastAPI/PostgreSQL và Admin Web React.

**V2.0 Stable đã có checkpoint riêng trên Windows và Pi. V2.1 là bản Development, chưa nghiệm thu đầy đủ khi đổi Wi-Fi và chưa được tuyên bố Stable.** Repository này hợp nhất source Windows đã review với export V2.1 từ Pi thực tế; không chứa lịch sử Git cũ, database, credentials hoặc model weights. Không công bố số liệu accuracy, sai số cân hoặc hiệu năng khi chưa có bằng chứng nghiệm thu.

## Kiến trúc hệ thống

```mermaid
flowchart LR
    Load[Load Cell] --> HX[HX711]
    HX --> MCU[STM32F103C8T6]
    MCU -->|UART 115200| Pi[Raspberry Pi 4 - Main]
    Cam[Camera IMX219] --> Pi
    Pi <-->|JSON lines| AI[YOLO11n NCNN worker]
    AI -.-> Model[Model cung cấp riêng]
    Pi <--> Local[(SQLite - cart / outbox / payment / retired ledger)]
    UI[Chromium Kiosk - local UI] <--> Pi
    Pi <-->|HTTP / catalog sync / orders| API[FastAPI Backend]
    Admin[React Admin Web] <--> API
    API <--> PG[(PostgreSQL)]
    SePay[SePay] -->|Webhook qua tunnel| Receiver[SePay Receiver]
    Receiver --> PG
```

## Hardware và nhận diện

| Thành phần | Vai trò |
|---|---|
| Load Cell + HX711 | Đo tín hiệu tải, chuyển đổi để STM32 xử lý |
| STM32F103C8T6 Blue Pill | Lấy mẫu, tare/calibration, UART; PlatformIO/Arduino, ST-Link |
| Raspberry Pi 4 | Main, camera, AI worker, UI, SQLite/outbox và đồng bộ Backend |
| Camera v2 IMX219 | Ảnh camera và ROI theo khay cân thực tế |
| YOLO11n NCNN | Detect CPU; model contract 640×640, sáu class bên dưới |

| ID | Class |
|---:|---|
| 0 | banana |
| 1 | carrot |
| 2 | chilli |
| 3 | cucumber |
| 4 | mango |
| 5 | tomato |

Tên class phải khớp `ai_label`/SKU trong catalog. Không dùng pretrained model khác để thay thế bundle sáu class. [MODEL_SETUP](smart-scale-pi/MODEL_SETUP.md) ghi tên file và SHA256 của bundle cần cung cấp riêng; quyền phân phối model/dataset chưa được xác minh nên không có weights, NCNN graph, metadata hoặc generated loader trong Git.

STM32 dùng HX711 DOUT PA1/SCK PA0 và USART1 PA9/PA10; Pi source dùng `/dev/ttyAMA5`, 115200 baud. Phải đối chiếu sơ đồ dây/overlay thực tế; tên tty không đủ để suy ra chân GPIO Pi. Không thay calibration chỉ để cài source. Xem [firmware](docs/FIRMWARE.md).

## Luồng nhận diện, xác nhận và tính tiền

1. STM32 đọc khối lượng và gửi trạng thái/khối lượng qua UART. Pi nhận ảnh trong ROI đã cấu hình.
2. Worker YOLO11n NCNN đưa ra nhận diện; Main áp dụng policy. Người dùng xác nhận sản phẩm trước khi thêm vào giỏ theo cấu hình hiện hành.
3. Khối lượng và giá theo catalog được dùng để lập đơn/snapshot. SQLite giữ trạng thái cục bộ; outbox hỗ trợ gửi lại có kiểm soát khi đồng bộ Backend.
4. Tiền mặt cần xác nhận đã nhận tiền. SePay QR tạo payment attempt và chỉ hoàn tất khi có ACK/trạng thái phù hợp từ Backend; ảnh QR hoặc UI callback không tự chứng minh đã nhận tiền.
5. Backend lưu đơn/thanh toán vào PostgreSQL, Admin theo dõi sản phẩm, đơn, giao dịch và báo cáo. Retired UUID guard/ledger chặn replay; legacy write gate vẫn giữ.

Outbox không đồng nghĩa mọi tình huống bán offline đều an toàn: catalog/giá, payment state và guard vẫn phải hợp lệ. Không reset SQLite, xóa WAL/SHM, retired ledger hoặc outbox để gỡ lỗi giao dịch.

## Các thành phần phần mềm

- **Backend:** FastAPI, SQLAlchemy/PostgreSQL, Alembic 0001–0009, JWT Admin, Device API Key, catalog/reporting/orders/payments và receiver riêng cho webhook.
- **Admin Web:** React/TypeScript/Vite; manifest và `package-lock.json` được giữ cùng nhau.
- **Pi:** Main/Kiosk, Picamera2/libcamera, UART, AI worker tách process, SQLite cart/payment/outbox/notifications/retired ledger và Dynamic Backend Connection. Source nghiên cứu còn được import được giữ để tương thích; Main bình thường dùng `run(research=False)`.
- **Startup Windows:** quản lý Backend 8000, Admin 5173, Receiver loopback 8001 và Cloudflare Quick Tunnel. Không chạy Main Pi.

## Cài đặt Windows

Theo [INSTALL_WINDOWS](docs/INSTALL_WINDOWS.md): tạo venv Backend, cài requirements, tạo PostgreSQL/role riêng, sao chép `.env.example` thành `.env` private, tạo secret/admin riêng và áp dụng migrations **chỉ trên database mới do operator chủ động tạo**. Launcher không tự migrate. Các lệnh cài đặt là hướng dẫn cho môi trường mới, chưa được chạy lên production trong khâu tích hợp.

```powershell
py -3.14 -m venv backend/.venv
backend/.venv/Scripts/python.exe -m pip install -r backend/requirements.txt
Copy-Item backend/.env.example backend/.env
Set-Location admin-web
npm ci
Copy-Item .env.example .env
Set-Location ..
```

Điền placeholder trước khi chạy. Backend requirements có version ranges, chưa có Python lockfile. Vite lockfile yêu cầu Node `^20.19.0 || >=22.12.0`; chọn runtime tương thích. `npm run build` là lệnh build frontend; không phải npm test.

Cloudflare executable **không được kèm repository**. Tải từ [Cloudflare chính thức](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/) rồi đặt tại `<repo>/tools/cloudflared.exe` theo [hướng dẫn](tools/README.md).

```powershell
.\start-all.bat
```

Các BAT và helper suy ra root theo vị trí file, dùng được ở thư mục clone khác. Startup Manager kiểm tra dependency/process identity/readiness; không kill hoặc restart dịch vụ của clone khác. Hai clone dùng cùng cổng có thể báo BLOCKED. `start-backend.bat`, `start-admin.bat`, `start-sepay.bat` là các entrypoint thành phần. READY từ mock test không phải nghiệm thu runtime thật. [NETWORK](docs/NETWORK.md) và [PAYMENTS](docs/PAYMENTS.md) mô tả cấu hình môi trường mới; không tái sử dụng webhook/credentials production.

## Cài đặt và chạy Pi Main/Kiosk

Theo [Pi DEPLOYMENT](smart-scale-pi/docs/DEPLOYMENT.md). Baseline lịch sử là Pi OS/Debian trixie ARM64, Python 3.13.5; clean install chưa được chứng nhận. Cần Pi OS packages phù hợp cho Picamera2/libcamera, numpy/Pillow/PyYAML, Tk và Chromium, UART5 permissions/overlay đúng hardware.

```bash
cd /path/to/Smart-Scale-IoT/smart-scale-pi
python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install -r requirements-main.txt
cp .env.example .env
chmod 600 .env
```

Điền Backend LAN URL/Device API Key private. AI worker hiện giữ interpreter cố định `/home/pi/fruit_cam_test/.venv/bin/python`; cần tạo venv riêng tại đúng đường dẫn tương thích này và cấp dependencies theo `requirements-ai.txt`. Không coi nó là một thư mục source cũ cần copy. Nguồn wheel ARM64 của các phiên bản torch/torchvision lịch sử chưa được xác minh; dừng cài nếu không có nguồn trusted phù hợp, không tự thay inference stack. [Model setup](smart-scale-pi/MODEL_SETUP.md) là điều kiện trước khi nhận diện chạy được.

Trên **thiết bị mới**, enroll operator password bằng `operator_access.py` theo hướng dẫn Pi. Không có default operator password; không reset enrollment/DB của thiết bị hiện hữu. Sau khi model, cấu hình, catalog, hardware và operator setup đã sẵn sàng, không có Main trùng:

```bash
.venv/bin/python -u main.py
# Terminal desktop/VNC khác, khi local UI sẵn sàng:
sh start_kiosk.sh
```

Kiosk mở `http://127.0.0.1:8080`. Dùng `sh` vì executable permission không được giả định còn nguyên khi source đi qua Windows. Lệnh trên không được thực thi trong đợt tích hợp. Không chạy production Main/Backend từ bản export để kiểm tra source.

## Dynamic Backend Connection và đổi mạng

Pi dùng **IP LAN của máy Backend**, không dùng loopback Windows từ Pi. Cấu hình CORS/API URL, firewall và mạng tin cậy phù hợp; không public PostgreSQL. Admin mặc định loopback. Khóa thiết bị không được gửi trong discovery. HTTP LAN trust còn là giới hạn.

Trong local Kiosk settings, unlock bằng operator password. AUTO đề xuất saved/default-route candidates; MANUAL nhận IPv4/port. Health chỉ chứng minh reachability, **không chứng minh cùng Backend/database**. Operator phải đối chiếu instance trên máy Windows trước khi xác nhận.

Save ghi pending runtime config có guard, không hot-switch và không tự sửa `.env`. Phải giải quyết cart/payment/review/outbox/lease đang chặn; controlled restart trong cửa sổ hợp lệ mới áp dụng pending. Active/LKG tiếp tục bảo vệ khi pending không hợp lệ. Không bypass guard hoặc reset dữ liệu để đổi địa chỉ. **AUTO/MANUAL sau đổi Wi-Fi thực tế chưa được nghiệm thu đầy đủ ở V2.1.** Không tự cài firewall/NAT từ repository.

## Project structure

```text
backend/             FastAPI, ORM, migrations 0001–0009, scripts, tests
admin-web/           React/TypeScript/Vite, package-lock.json
smart-scale-pi/      Main/Kiosk, UART/camera/AI, connection, SQLite/outbox, tests
firmware/            STM32/HX711, PlatformIO, host tests; giữ hai header
docs/                Kiến trúc, cài đặt Windows, mạng, firmware, thanh toán
scripts/windows/     Startup Manager và offline mocks
tools/               Hướng dẫn cài cloudflared; không chứa binary
THIRD_PARTY_NOTICES.md  Nguồn giấy phép và các quyết định còn chờ owner
start-*.bat          Launcher Windows
```

## Known limitations và quyền phân phối

- V2.1 Development; V2.0 Stable có checkpoint riêng. Chưa nghiệm thu đầy đủ đổi Wi-Fi, cold start và toàn bộ hardware flow của monorepo mới.
- Model bundle/dataset không được phân phối; cần owner-approved provisioning và review Ultralytics/third-party terms. Không có license grant mới cho project; xem [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES.md).
- Backend/Pi requirements và PlatformIO platform chưa khóa toàn bộ môi trường. ARM64 wheel origin, clean install và framework/toolchain cụ thể cần xác minh ở môi trường mới.
- Header hoạt động là `firmware/include/hx711.h`; bản `firmware/lib/hx711.h` vẫn giữ nguyên. Không thay firmware/calibration hoặc ROI để che lỗi cài đặt.
- Không có benchmark/accuracy/sai số cân mới, không chạy full regression/inference/Main/Backend, không tạo giao dịch thật trong đợt tích hợp.
- `.env`, operator hash, connection runtime JSON, SQLite/WAL/SHM, payment captures, backups/logs/browser profiles, private evidence và model artifacts không thuộc source GitHub, kể cả repository Private.

Giấy phép và quyền publish toàn bộ source vẫn chờ owner approval. Chuẩn bị sạch về mặt kỹ thuật không tự cấp quyền phân phối.
