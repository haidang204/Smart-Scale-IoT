"""Historical Legacy protocol demo; valid POSTs now return terminal HTTP410.

Not the supported Order + Payment workflow. Do not use for new sales.
"""

import argparse
import json
import math
import os
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

from dotenv import load_dotenv


DEFAULT_BACKEND_URL = "http://127.0.0.1:8000"


class SimulatorError(Exception):
    """A configuration, input, or API error suitable for display to the user."""


def format_vnd(value: int) -> str:
    return f"{value:,}".replace(",", ".") + " ₫"


def api_request(base_url: str, device_key: str, path: str, payload: dict[str, object] | None = None) -> object:
    headers = {"X-Device-Key": device_key}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    request = Request(base_url + path, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urlopen(request, timeout=10) as response:
            return json.load(response)
    except HTTPError as error:
        try:
            response = json.load(error)
            detail = response.get("detail") if isinstance(response, dict) else None
        except (ValueError, UnicodeDecodeError):
            detail = None
        if error.code == 401:
            message = "DEVICE_API_KEY thiếu hoặc không đúng. Kiểm tra environment hoặc .env."
        elif error.code == 404:
            message = "Sản phẩm không tồn tại."
        elif error.code == 400 and detail == "Product is inactive":
            message = "Sản phẩm đang ngừng bán."
        elif error.code == 400 and detail == "Product is deleted":
            message = "Sản phẩm đã bị xóa khỏi danh mục."
        elif error.code == 422:
            message = "Dữ liệu cân hoặc confidence không hợp lệ."
        else:
            message = f"Backend trả lỗi HTTP {error.code}: {detail or error.reason}"
        raise SimulatorError(message) from None
    except (URLError, TimeoutError, OSError):
        raise SimulatorError(f"Không kết nối được backend tại {base_url}. Kiểm tra server đang chạy.") from None
    except (ValueError, UnicodeDecodeError):
        raise SimulatorError("Backend trả dữ liệu không phải JSON hợp lệ.") from None


def parse_measurement(weight_text: str, confidence_text: str) -> tuple[float, float]:
    try:
        weight = float(weight_text)
        confidence = float(confidence_text)
    except ValueError:
        raise SimulatorError("Weight và confidence phải là số.") from None
    if not math.isfinite(weight) or weight <= 0:
        raise SimulatorError("Weight (g) phải lớn hơn 0.")
    if not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise SimulatorError("Confidence phải nằm trong khoảng 0 đến 1.")
    return weight, confidence


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Giả lập Raspberry Pi gửi giao dịch cân lên Smart Scale backend")
    parser.add_argument("product_code", nargs="?", help="Mã sản phẩm, ví dụ banana")
    parser.add_argument("weight_g", nargs="?", help="Khối lượng tính bằng gram")
    parser.add_argument("confidence", nargs="?", help="Độ tin cậy từ 0 đến 1")
    parser.add_argument("--confirm-sale", action="store_true", help="Explicitly confirm a completed manual sale (never use for STABLE)")
    parser.add_argument("--transaction-id", type=UUID, help="Reuse this UUID only when retrying the exact same sale")
    args = parser.parse_args(argv)
    if not args.confirm_sale:
        parser.error("--confirm-sale is required; a stable weight alone is not a completed sale")
    supplied = (args.product_code, args.weight_g, args.confidence)
    if any(value is not None for value in supplied) and not all(value is not None for value in supplied):
        parser.error("Cần truyền đủ product_code, weight_g và confidence, hoặc không truyền đối số để nhập tương tác.")

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    base_url = os.getenv("BACKEND_BASE_URL", DEFAULT_BACKEND_URL).rstrip("/") or DEFAULT_BACKEND_URL
    device_key = os.getenv("DEVICE_API_KEY", "")
    if not device_key.strip():
        print("Lỗi: Chưa cấu hình DEVICE_API_KEY trong environment hoặc .env.", file=sys.stderr)
        return 1

    try:
        products = api_request(base_url, device_key, "/device/products")
        if not isinstance(products, list):
            raise SimulatorError("Danh sách sản phẩm từ backend không hợp lệ.")
        print("Sản phẩm đang bán:")
        for product in products:
            if not isinstance(product, dict):
                raise SimulatorError("Danh sách sản phẩm từ backend không hợp lệ.")
            print(f"  {product['code']}: {product['name']} — {format_vnd(product['price_per_kg'])}/kg")
        sys.stdout.flush()
        if not products:
            print("Chưa có sản phẩm đang bán.")
            return 1

        if all(value is not None for value in supplied):
            code_text, weight_text, confidence_text = supplied
        else:
            code_text = input("Product code: ")
            weight_text = input("Weight (g): ")
            confidence_text = input("Confidence: ")
        product_code = code_text.strip().lower()
        if not product_code:
            raise SimulatorError("Product code không được để trống.")
        weight, confidence = parse_measurement(weight_text, confidence_text)
        selected = next((item for item in products if item["code"] == product_code), None)
        if selected is None:
            raise SimulatorError("Product code is not in the active device catalog")
        identity = str(args.transaction_id or uuid4())
        print(f"Checkout UUID: {identity}", flush=True)
        transaction = api_request(base_url, device_key, "/device/transactions", {
            "client_transaction_id": identity,
            "sale_confirmed": True,
            "expected_price_per_kg": selected["price_per_kg"],
            "product_code": product_code,
            "weight_g": weight,
            "confidence": confidence,
            "image_path": "images/simulator.jpg",
        })
        if not isinstance(transaction, dict):
            raise SimulatorError("Phản hồi giao dịch từ backend không hợp lệ.")
        print("\nTransaction created")
        print(f"ID: {transaction['id']}")
        print(f"Product: {transaction['product_name']}")
        print(f"Weight: {transaction['weight_g']:g} g")
        print(f"Price/kg: {format_vnd(transaction['price_per_kg'])}")
        print(f"Total: {format_vnd(transaction['total_price'])}")
        return 0
    except (EOFError, KeyboardInterrupt):
        sys.stdout.flush()
        print("\nĐã hủy.", file=sys.stderr)
    except SimulatorError as error:
        sys.stdout.flush()
        print(f"Lỗi: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
