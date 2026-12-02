# Hướng dẫn chạy SmartCharge Web trên Windows

## 1. Tạo môi trường Python

Mở PowerShell trong thư mục `smartcharge` chứa `manage.py`. Dùng Python 3.11 trở lên.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (!(Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

Tạo giá trị ngẫu nhiên cho `DJANGO_SECRET_KEY` và dán vào `.env`. Giữ riêng tệp `.env` và các tệp SQLite.

```powershell
.\.venv\Scripts\python.exe -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"
```

## 2. Chọn chế độ MQTT

### Public Test

Dùng alias chính xác đã cấp cho ESP32. Giá trị dưới đây là ví dụ. Alias gồm tiền tố `SC_TEST_` và đúng 16 ký tự hex viết thường.

```dotenv
MQTT_PUBLIC_TEST_MODE=true
MQTT_PUBLIC_TEST_DEVICE=SC_TEST_0123456789abcdef
MQTT_PUBLIC_TEST_LOGICAL_DEVICE=ESP32_001
```

Subscriber kết nối TLS ẩn danh đến `broker.hivemq.com:8883`, nhận ba topic `telemetry`, `logs` và `heartbeat` dưới `iot/charge_station/test/<alias>/`. ACK phát trên `iot/charge_station/test/<alias>/ack`. Payload `device` phải trùng alias. Firmware legacy vẫn dùng được khi gửi telemetry và log lên topic của alias. Chế độ này dùng `db-public-test.sqlite3`. OTA và lệnh sạc cũ không chạy ở chế độ công cộng. VietQR và lệnh sạc HMAC dùng chung broker khi cấu hình `STATION_PAYMENT_MODE=live` như bên dưới.

Firmware 2.1 trong `firmware 1.0/` giữ alias đã cấp và lưu trong NVS. Đặt cùng alias vào `MQTT_PUBLIC_TEST_DEVICE` và đặt `MQTT_PUBLIC_TEST_LOGICAL_DEVICE` đúng theo mã logic đã provision, ví dụ `ESP32_001`.

Live test tùy chọn dùng alias thử riêng, sau khi đã chạy migration:

```powershell
python manage.py migrate
python scripts\test_public_mqtt_e2e.py
```

Script dùng TLS CA store, publish telemetry/log/heartbeat mô phỏng lên EMQX, chạy chính ingestion callback của Django và chỉ PASS khi nhận đủ ba Application ACK sau database commit. Không chạy script này trong unit test hoặc với alias của thiết bị đang nối tải.

### Secure

Điền hostname broker TLS riêng và thông tin đăng nhập backend do quản trị broker cấp.

```dotenv
MQTT_PUBLIC_TEST_MODE=false
MQTT_BROKER=mqtt.example.com
MQTT_PORT=8883
MQTT_USERNAME=smartcharge-backend
MQTT_PASSWORD=THAY_BANG_MAT_KHAU_BACKEND
MQTT_DEVICE_ID=ESP32_001
DEVICE_STALE_SECONDS=30
```

Broker phải có chứng chỉ TLS hợp lệ và ACL giới hạn quyền publish theo vai trò. Backend subscriber cần quyền đọc `iot/charge_station/v1/{telemetry,logs,status,heartbeat}` và `iot/charge_station/v1/ota/status`, cùng quyền ghi `iot/charge_station/v1/ack/+`. ESP32 đăng ký ACK theo Device ID của nó, ví dụ `iot/charge_station/v1/ack/ESP32_001`. Thêm thiết bị phụ trong Django Admin trước khi gửi v2. Thiết bị mặc định lấy từ `MQTT_DEVICE_ID`. Chế độ Secure dùng `db.sqlite3`.

Nếu sử dụng SePay hoặc OTA, điền các biến tương ứng trong `.env.example` theo cấu hình triển khai. Dùng tài khoản broker riêng cho Secure mode và bảo vệ thông tin thanh toán, khóa OTA và chứng chỉ.

## 3. Khởi động Web và subscriber

Chạy từng lệnh từ thư mục `smartcharge`. Sau khi đổi chế độ, chạy lại migration và tạo tài khoản quản trị cho database của chế độ đó.

```powershell
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py createsuperuser
.\.venv\Scripts\python.exe manage.py collectstatic --noinput
.\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000
```

Mở PowerShell thứ hai trong cùng thư mục. Chạy một tiến trình subscriber cho mỗi môi trường.

```powershell
.\.venv\Scripts\python.exe mqtt_subscriber.py
```

- Đăng nhập tại [Django Admin](http://127.0.0.1:8000/admin/).
- Xem sức khỏe thiết bị tại [Device Dashboard](http://127.0.0.1:8000/dashboard/devices/).
- Xem, lọc và phân trang kết quả MQTT tại [Device Logs](http://127.0.0.1:8000/dashboard/logs/). Bộ lọc thời gian dùng giờ Việt Nam (UTC+7). Trang hiển thị tối đa 10.000 kết quả mới nhất trong 7 ngày.

## 4. Kiểm tra với ESP32

1. Bật ESP32 ở chế độ đã chọn. Sau `[MQTT] CONNECTED` và `[MQTT] SUBSCRIBED`, kiểm tra `[RX] TYPE=HEARTBEAT` khoảng 10 giây một lần. Dashboard hiển thị firmware, heap, RSSI và thời điểm heartbeat gần nhất.
2. Với heartbeat hợp lệ, đối chiếu Message ID trong Device Logs và trên ESP32. Subscriber ghi `[DB] COMMIT SUCCESS`, `[TX] ACK SUCCESS` rồi `[MQTT] ACK PUBACK`. Trạng thái `BROKER_CONFIRMED` xác nhận broker đã phản hồi. Kiểm tra log hoặc MQTT client phía ESP32 để xác nhận thiết bị đã nhận ACK.
3. Gửi heartbeat với ID hợp lệ mới và `relay_on` là chuỗi `"false"`. Kết quả phải là `FAILED`, `INVALID_PAYLOAD` và `retryable=false`. Dùng ID có mẫu `0123456789abcdef-00000001` và đúng Device ID để backend có thể định tuyến phản hồi.
4. Gửi lại nguyên payload hợp lệ, gồm cùng Message ID. Kết quả phải là `DUPLICATE` và ACK `SUCCESS`. Đổi một giá trị trên chính payload đó với cùng ID để kiểm tra `MESSAGE_ID_CONFLICT`. Giữ các payload thử nghiệm ở môi trường kiểm thử.
5. Tắt ESP32 hoặc ngắt mạng lâu hơn `DEVICE_STALE_SECONDS`. Dashboard chuyển OFFLINE ở lần làm mới kế tiếp. Thiết bị legacy dùng thời gian hoạt động gần nhất cho đến heartbeat v2 đầu tiên. Dashboard để trống thông số đo của thiết bị HEADLESS.
6. Khi mô phỏng database lỗi tạm thời, kiểm tra ACK `FAILED` với `DATABASE_ERROR` và `retryable=true`. Sau khi database phục hồi, gửi lại nguyên payload. Firmware legacy thiếu Message ID tiếp tục được xử lý theo giao thức cũ.

Bản ghi xử lý phục vụ Device Logs được giữ 7 ngày. Khóa chống trùng được giữ 30 ngày kể từ lần nhận thành công gần nhất của chính bản tin đó. Tiến trình subscriber dọn theo lô. Giữ cửa sổ gửi lại của ESP32 ngắn hơn 30 ngày và tạo Message ID mới cho bản tin mới.

## 5. Khắc phục lỗi

| Dấu hiệu | Kiểm tra |
| --- | --- |
| Chưa có `CONNECTED` | Kiểm tra DNS, kết nối TCP và chứng chỉ TLS. Với broker riêng, kiểm tra hostname, cổng và tài khoản. |
| Có `CONNECTED` nhưng không có `SUBSCRIBED` | Kiểm tra ACL broker và topic. Public Test yêu cầu alias hợp lệ. |
| Đã subscribe nhưng không thấy `RX` | So sánh chế độ, topic và alias ở hai phía. Kiểm tra ESP32 gửi bản tin mới với retain tắt. |
| Có `INVALID_DEVICE`, `UNAUTHORIZED_DEVICE` hoặc `INVALID_MESSAGE_ID` | Kiểm tra Device ID, alias và mẫu Message ID. Bản tin có địa chỉ phản hồi hoặc ID không hợp lệ được ghi lỗi để tra cứu. |
| Có `PUBLISH_FAILED` hoặc ACK đứng ở `QUEUED` | Kiểm tra kết nối và ACL ghi topic ACK. Cho ESP32 gửi lại nguyên payload để nhận ACK mới. |
| Web trống nhưng subscriber nhận bản tin | Kiểm tra cả hai cửa sổ dùng cùng thư mục, `.env` và chế độ. Chạy migration rồi đăng nhập bằng tài khoản có quyền xem telemetry và device log. |

```powershell
Test-NetConnection broker.hivemq.com -Port 8883
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run
.\.venv\Scripts\python.exe manage.py test
```

Xem [hướng dẫn OTA từ build đến phục hồi](WEB_OTA_GUIDE.md) để cấu hình Secure mode, xác minh trust base và triển khai application .bin.

## Thanh toán VietQR theo trụ

1. Chạy `python manage.py migrate`. Migration 0015 thêm mục **Trụ sạc** trong Django Admin.
2. Thiết bị có mã dạng `ESP_0001` tự xuất hiện trong **Thiết bị sạc** sau bản tin hợp lệ trên MQTT riêng. Với broker giám sát công cộng, sử dụng alias đã cấp và khai báo alias bổ sung trong `MQTT_PUBLIC_TEST_EXTRA_DEVICES`. Web chỉ nhận bản tin công cộng từ các alias đã cấu hình.
3. Tạo **Trụ sạc** trong Admin, chọn mã MQTT từ thiết bị đã gửi bản tin (online hoặc offline), nhập tên tùy ý rồi lưu. Trụ sẽ hiện trên trang khách. Danh sách **Thiết bị sạc** dùng để tra cứu. Số cổng nội bộ luôn là 1 cho luồng thanh toán này.
4. `STATION_PAYMENT_MODE=demo` đồng bộ gán trụ và tự gửi QR văn bản thử nghiệm đến LCD sau READY nếu đã có khóa HMAC. QR demo không chứa thông tin chuyển khoản và không kích hoạt sạc. Khi triển khai `live`, cấu hình `STATION_PAYMENT_ROUTES` từ mã logic sang ID định tuyến (ví dụ `{"ESP_0001":"ESP_0001"}`), khóa HMAC riêng `STATION_PAYMENT_KEY_ESP_0001` và MQTT qua TLS. Để trống `STATION_PAYMENT_MQTT_BROKER` trong chế độ công cộng để dùng chung `broker.hivemq.com:8883`; web lấy định tuyến thanh toán từ alias trong `MQTT_PUBLIC_TEST_DEVICE` và `MQTT_PUBLIC_TEST_EXTRA_DEVICES`. Tiến trình subscriber và Web dùng cùng cấu hình và cơ sở dữ liệu. Firmware từ 2.1 trở lên cần triển khai [SC-PAYMENT-1](../MQTT_PAYMENT_PROTOCOL.md).
5. Cấu hình `SEPAY_ACCOUNT_NUMBER` và `STATION_PAYMENT_BANK_BIN`. Nếu đã có `SEPAY_API_TOKEN`, worker đọc giao dịch từ SePay API v1. Nếu dùng webhook, đặt `SEPAY_WEBHOOK_API_KEY` và cấu hình API Key cùng JSON cho đường dẫn HTTPS `/api/sepay/webhook/`. Kiểm tra giao dịch đến có `content` chứa nguyên mã VietQR và `transactionDate` theo giờ Việt Nam.
6. Worker tự tạo QR cho thiết bị đã gán trụ, đang online, báo firmware từ 2.1 trở lên, đã gửi ACK gán trụ và gửi READY có chữ ký. Sau khi LCD báo đã hiển thị, khách nhấn **Thanh toán 10.000đ** để xem cùng mã trên web. Khi ESP báo DONE rồi READY, worker mở đơn mới. Khi nhận đúng tiền và đúng mã, worker gửi START đến đúng thiết bị. Kiểm tra **Station transfers** trong Admin để đối soát giao dịch lệch số tiền, đến muộn hoặc cần xử lý thủ công.
7. Cài phụ thuộc kiểm thử bằng `python -m pip install -r requirements-dev.txt`, sau đó chạy `python manage.py test myapp`. Bộ kiểm thử giải mã QR bằng ZXing và so sánh với dữ liệu MQTT.
