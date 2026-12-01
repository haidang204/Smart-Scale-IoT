# Third-party notices và trạng thái quyền phân phối

Tài liệu này nhận diện dependency và nguồn giấy phép; **không phải giấy phép mới cho toàn project hoặc chứng nhận đủ quyền publish**. Owner chưa chọn/xác nhận root LICENSE. Không tự áp MIT, Apache, GPL hay giấy phép khác lên source đồ án. Không vendoring node_modules, venv, framework/toolchain, model hoặc cloudflared binary trong repository.

## Frontend: metadata của package-lock.json hiện có

Đây là nhãn license trong lockfile của đúng phiên bản khóa, chưa thay cho review đầy đủ distribution và dependency bắc cầu:

| Package | Version locked | License metadata |
|---|---|---|
| axios | 1.20.0 | MIT |
| lucide-react | 1.56.0 | ISC |
| react | 19.3.0 | MIT |
| react-dom | 19.3.0 | MIT |
| react-router-dom | 7.18.4 | MIT |
| @types/node | 24.19.2 | MIT |
| @types/react | 19.3.0 | MIT |
| @types/react-dom | 19.3.0 | MIT |
| @vitejs/plugin-react | 5.2.0 | MIT |
| typescript | 5.9.3 | Apache-2.0 |
| vite | 7.3.7 | MIT |

Nguồn gốc chính: [React](https://github.com/facebook/react/blob/main/LICENSE), [TypeScript](https://github.com/microsoft/TypeScript/blob/main/LICENSE.txt), [Vite](https://github.com/vitejs/vite/blob/main/LICENSE), [Axios](https://github.com/axios/axios/blob/v1.x/LICENSE), [Lucide](https://github.com/lucide-icons/lucide/blob/main/LICENSE), [React Router](https://github.com/remix-run/react-router/blob/main/LICENSE.md). Lockfile/nguồn package thực tế phải được đối chiếu lại khi build bản phân phối.

## Backend và database: các dependency quan trọng

| Dependency | Giấy phép upstream đã nhận diện | Nguồn primary |
|---|---|---|
| FastAPI | MIT | [LICENSE](https://github.com/fastapi/fastapi/blob/master/LICENSE) |
| SQLAlchemy | MIT | [LICENSE](https://github.com/sqlalchemy/sqlalchemy/blob/main/LICENSE) |
| Alembic | MIT | [LICENSE](https://github.com/sqlalchemy/alembic/blob/main/LICENSE) |
| Uvicorn | BSD-3-Clause | [LICENSE](https://github.com/encode/uvicorn/blob/master/LICENSE.md) |
| Pydantic | MIT | [LICENSE](https://github.com/pydantic/pydantic/blob/main/LICENSE) |
| psycopg | LGPL-3.0; xem cả notices của binary/libpq đi kèm | [LICENSE](https://github.com/psycopg/psycopg/blob/master/LICENSE.txt) |
| PyJWT | MIT | [LICENSE](https://github.com/jpadilla/pyjwt/blob/master/LICENSE) |
| pwdlib | MIT; kiểm tra riêng argon2 dependency khi đóng gói | [LICENSE](https://github.com/frankie567/pwdlib/blob/main/LICENSE) |
| python-dotenv | BSD-3-Clause | [LICENSE](https://github.com/theskumar/python-dotenv/blob/main/LICENSE) |
| python-multipart | Apache-2.0 ở upstream được đối chiếu; xác minh lại exact release do requirements dùng range | [LICENSE](https://github.com/Kludex/python-multipart/blob/master/LICENSE.txt) |
| PostgreSQL | PostgreSQL License | [License](https://www.postgresql.org/about/licence/) |

Backend requirements có version ranges. Danh sách này đối chiếu upstream hiện tại (2026-12-01), không phải SBOM của môi trường được khóa hoặc kết luận tương thích giấy phép cho mọi phiên bản cũ/tương lai. Các dependency bắc cầu, optional ops/dev và distribution binaries phải được kiểm tra ở bản release cụ thể.

## Raspberry Pi và AI worker

| Dependency | Giấy phép upstream/điểm cần lưu ý | Nguồn primary |
|---|---|---|
| Ultralytics | AGPL-3.0 và lựa chọn Enterprise; owner phải xác định điều khoản áp dụng cho cách phân phối/sử dụng thực tế | [Licensing](https://www.ultralytics.com/license) |
| NCNN | BSD-3-Clause, có thành phần bên thứ ba/zlib theo notices | [LICENSE](https://github.com/Tencent/ncnn/blob/master/LICENSE.txt) |
| PyTorch | BSD-style cùng notices/thành phần đi kèm; kiểm tra wheel cụ thể | [LICENSE](https://github.com/pytorch/pytorch/blob/main/LICENSE) |
| torchvision | BSD-3-Clause | [LICENSE](https://github.com/pytorch/vision/blob/main/LICENSE) |
| OpenCV | Apache-2.0 ở upstream được đối chiếu; wheel có dependency/notice riêng | [LICENSE](https://github.com/opencv/opencv/blob/4.x/LICENSE) |
| NumPy | BSD-3-Clause; binary distributions có notices đi kèm | [LICENSE](https://github.com/numpy/numpy/blob/main/LICENSE.txt) |
| Pillow | MIT-CMU | [LICENSE](https://github.com/python-pillow/Pillow/blob/main/LICENSE) |
| PyYAML | MIT | [LICENSE](https://github.com/yaml/pyyaml/blob/main/LICENSE) |
| pyserial | BSD-3-Clause | [LICENSE](https://github.com/pyserial/pyserial/blob/master/LICENSE.txt) |
| Picamera2 | BSD-2-Clause | [LICENSE](https://github.com/raspberrypi/picamera2/blob/main/LICENSE) |

Pi OS/libcamera/Chromium/Python/Tk và các thư viện hệ thống có notices riêng; không có OS image hoặc browser binary được kèm. Nguồn trusted và giấy phép wheel ARM64 của bộ phiên bản lịch sử vẫn cần xác minh. Nhánh nghiên cứu tùy chọn có thể cần thêm package/assets chưa nằm trong runtime Main; không mặc định cho phép phân phối chúng.

## Firmware và executable hỗ trợ

PlatformIO dùng platform ststm32/Arduino STM32 và ARM toolchain cài riêng. [STM32duino upstream](https://github.com/stm32duino/Arduino_Core_STM32) gồm nhiều thành phần có notices khác nhau; chưa chốt exact framework/toolchain version/license inventory trong monorepo. Trước khi phân phối firmware binary, owner cần review notices của framework, ST/CMSIS và toolchain đúng phiên bản, cùng nguồn gốc source HX711. Hai header HX711 được giữ nguyên, không được tự coi có một license từ tên thư viện. Repository hiện chỉ chứa source dự án, không framework hoặc firmware binary.

[cloudflared](https://github.com/cloudflare/cloudflared/blob/master/LICENSE) có upstream Apache-2.0; executable **không được kèm**. Việc nhận diện upstream license không phải quyết định phân phối binary; người cài tự lấy từ Cloudflare theo [tools setup](tools/README.md).

## Model/dataset và quyết định còn chờ

Toàn bộ custom model bundle gồm weights/graph/metadata/generated loader bị loại; xem [MODEL_SETUP](smart-scale-pi/MODEL_SETUP.md). Không có grant đã xác minh cho custom dataset/weights; hash và class contract không cấp quyền phân phối. Không tự thêm model, dataset, ảnh calibration/debug hoặc pretrained artifacts. Repository Private không giải quyết các quyền này.

**Publish HOLD cho đến khi owner xác nhận:** quyền với source đồ án, lựa chọn giấy phép project, điều khoản Ultralytics áp dụng, nguồn/license wheel và notices cần thiết cho hình thức phân phối. Không có kết luận rằng toàn bộ project đã đủ điều kiện public. Danh mục này là tài liệu review kỹ thuật có giới hạn, không thay thế quyết định của chủ sở hữu quyền.
