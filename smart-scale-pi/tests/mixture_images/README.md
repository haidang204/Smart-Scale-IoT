# Bộ ảnh ground truth cho hỗn hợp — chưa thu thập

`manifest.example.json` là danh sách **phải chụp**, không phải kết quả đã chạy.
Hiện chưa có bộ ảnh Tỏi + Ớt trộn thật đã được gán nhãn, ảnh cân rỗng tương ứng,
và hai bộ enrollment hợp lệ để chứng minh khả năng phân biệt hỗn hợp.
Ảnh catalog Tỏi/Cam và các ảnh cân cũ không tự chứng minh được SKU, thành phần
hỗn hợp hay cấu hình nền; không gán nhãn suy đoán cho chúng.

## Thu thập

1. Cố định camera, ánh sáng, exposure/AWB và khay. Chụp cân **rỗng thật** tại
   `captures/empty-tray.jpg`; ghi ROI khay bằng tọa độ chuẩn hóa. ROI phải bao hết
   vùng có thể đặt hàng, chừa mép nền rỗng. Không tự lấy frame bất kỳ khi cân báo
   EMPTY làm calibration: còn tay/vật thể sẽ làm sai nền.
2. Chụp riêng nhóm A và riêng nhóm B; nhân viên xác nhận đúng SKU. Lưu một ảnh
   cho mỗi SKU trong `captures/enrollment/` để đánh giá one-shot đúng nghĩa.
   Các mẫu bổ sung chỉ thuộc enrollment, không trộn query vào để làm đẹp kết quả.
3. Chụp **ảnh mới** cho mọi case trong manifest, ở `captures/query/`. Ghi lại số
   lượng, thành phần, bố trí, mức che khuất, ánh sáng, ngày/camera/khay trong
   trường `notes` tùy chọn. Người đặt hàng xác nhận ground truth, không lấy nhãn
   từ YOLO hoặc chính Memory. Case che khuất được gán `uncertain_mixture` khi
   nhân viên cũng không thể xác minh các dấu hiệu nhìn thấy.
4. Mỗi bố trí nên có ít nhất 10 ảnh độc lập, đổi vị trí/hướng/kích thước và phiên
   chụp; thêm nhiều cặp SKU bất kỳ, 3+ SKU, hàng tương tự nhau, nền ướt/bóng đổ,
   tỷ lệ thiểu số 5–10%, SKU chưa học, vật thể sát mép, tay và túi đựng. Tách tập
   chỉnh ngưỡng khỏi tập nghiệm thu theo phiên chụp.
5. Copy manifest thành `manifest.local.json`, sửa đường dẫn và ROI theo ảnh đã
   có. Giữ `yolo_detections: []` cho bài kiểm tra bắt buộc không phụ thuộc YOLO.
   `source_type=real_capture` chỉ dành cho ảnh chụp nguyên cảnh; ảnh ghép và hình
   tổng hợp phải ghi `synthetic_composite`/`synthetic_pixels`.

## Chạy offline trên Pi

Từ thư mục gốc dự án:

```bash
PYTHONPATH=. .venv/bin/python evaluate_mixtures.py \
  tests/mixture_images/manifest.local.json \
  --output mixture_debug/evaluation.json --repeat 5 \
  --debug-dir mixture_debug/evaluation
```

Tạo thư mục output trước nếu không dùng `--debug-dir`. Công cụ không mở camera,
không chạy YOLO, không gọi backend hoặc thêm giỏ hàng. Nó tạo Product Memory
tạm từ enrollment và xóa cache tạm khi kết thúc. Query trùng byte với enrollment
bị từ chối. Thời gian đọc JPEG và xây enrollment không nằm trong query latency;
background embedding được cache sau lượt đầu. `repeat` đo lặp cùng ảnh, không
làm tăng số ảnh nghiệm thu độc lập.

Báo cáo tách theo nguồn ảnh, ghi SKU đã nhận, lý do từ chối, exact match,
`unsafe_single_acceptance`, số lần abstain, p50/p95 và từng bước latency. Exit
code 1 nghĩa là có kết quả khác ground truth; `UNCERTAIN_MIXTURE` cho ảnh hỗn hợp
được kỳ vọng MULTI_CLASS vẫn là một lần **không nhận đủ**, dù đã chặn bán an toàn.
`production_validated` luôn false: script không tự cấp phép bật production.

Tiêu chí nghiệm thu cần được cửa hàng duyệt: ưu tiên không có mixed/uncertain
query nào được nhận single, kiểm tra kỹ mọi false MULTI_CLASS trên ảnh đơn,
đo false reject và p95 khi kiosk/YOLO/camera cùng hoạt động. Mọi MULTI_CLASS cần
có bằng chứng vùng cho từng SKU; kiểm tra overlay bằng mắt, không chỉ tổng điểm.
