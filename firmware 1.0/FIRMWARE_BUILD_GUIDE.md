# Build và nạp firmware SmartCharge 2.1

Firmware dùng ESP-IDF 5.5.1, ESP32-WROOM-32 và flash 4 MB. OTA/Recovery đã bị loại bỏ. Broker cố định là `mqtts://broker.hivemq.com:8883`, TLS luôn xác minh bằng certificate bundle của ESP-IDF.

## Build và kiểm thử

```powershell
Set-ExecutionPolicy -Scope Process Bypass -Force
Set-Location 'D:\Capstone-project-latest\firmware 1.0'
. .\load-esp-idf.ps1
idf.py --version
idf.py -B build-smartcharge build
python tools\verify_builds.py
python -m unittest discover -s tests -v
idf.py -B build-smartcharge size
```

Không dùng `sdkconfig.ota`, không build Recovery. `HEADLESS_TEST_MODE` chỉ dành cho board trần; GPIO25 luôn OFF và không có số đo giả.

## Menu nạp nhanh trên Windows

Mở `smartcharge-menu.cmd` trong thư mục firmware. Chọn **1** để build. Nếu ESP
đã có layout SmartCharge 4 MB, chọn **2** để nạp nhanh app, giữ nguyên NVS.
Với board mới hoặc layout cũ, chọn **3** để sao lưu toàn bộ flash rồi nạp
bootloader, bảng phân vùng và app. Mục này giữ vùng NVS.

Mục **4** tạo `provisioning/device/nvs.bin` từ `provisioning/device.json`. Nếu đã có
ảnh NVS, có thể dùng ảnh đó hoặc chọn đường dẫn đầu ra mới có tên `nvs.bin`.
Mục **5** sao lưu NVS cũ rồi nạp riêng NVS. Chỉ dùng khi cần thay cấu hình:
ảnh mới thay Wi-Fi, alias, khóa và dữ liệu phiên lưu trong NVS. Nếu cấp lại
thiết bị đã chạy thanh toán, dùng alias mới để tránh xung đột bộ đếm phiên.
Cả hai loại bản sao lưu nằm trong `provisioning/`. Mục **6** mở serial monitor.

## Provision ban đầu

Wi-Fi có thể để trống để ESP32 tự vào Setup Mode. Tạo file local, không commit:

```powershell
New-Item -ItemType Directory -Force provisioning | Out-Null
Copy-Item provision.example.json provisioning\device.json
notepad provisioning\device.json
python tools\provision.py --config provisioning\device.json --out provisioning\device
```

`device-secret.json`, `nvs.csv` và `nvs.bin` chứa bí mật. Backend cần cùng `key_hex` để ký `START_CHARGE`; không đưa key lên GitHub hay MQTT.

Tool in một dòng không nhạy cảm `MQTT_PUBLIC_TEST_DEVICE=SC_TEST_<16-hex>`. Sao chép đúng alias này vào `.env` của Web:

```dotenv
MQTT_PUBLIC_TEST_MODE=true
MQTT_PUBLIC_TEST_DEVICE=SC_TEST_0123456789abcdef
MQTT_PUBLIC_TEST_LOGICAL_DEVICE=ESP32_001
MQTT_BROKER=broker.hivemq.com
MQTT_PORT=8883
```

Khi nâng cấp, giữ nguyên NVS để dùng lại alias, khóa, và Wi-Fi đã lưu. Với dữ liệu cũ chưa có alias, firmware tạo alias khi boot và lưu bền vững vào NVS. Xem alias không bí mật bằng UART dòng `Public route alias=...` hoặc lệnh `STATUS`.

## Migration từ layout Recovery + OTA

NVS vẫn ở `0x9000` kích thước `0x4000`; `phy_init` vẫn ở `0xF000`. App mới là factory duy nhất tại `0x10000`, kích thước `0x3F0000`. Không dùng lại lệnh nạp Main cũ tại `0x110000`.

Trước khi nạp: ngắt tải điện, xác nhận relay OFF và đóng serial monitor. Tool dưới đây luôn đọc backup 4 MB trước, không erase toàn flash. Bỏ `--nvs` để giữ nguyên NVS hiện có:

```powershell
python tools\initial_flash.py --port COM3 `
  --backup "provisioning\flash-before-single-app-$(Get-Date -Format yyyyMMdd-HHmmss).bin"
```

Chỉ thêm `--nvs provisioning\device\nvs.bin` khi chủ động thay NVS. Không có lệnh flash nào chạy trong build hoặc test.

## Đổi Wi-Fi bằng điện thoại

Khi chưa có Wi-Fi hoặc kết nối thất bại đủ số lần, LCD hiện SSID `SmartCharge-XXXXXX` và mật khẩu cố định `12345678`. Dùng mật khẩu này để kết nối điện thoại vào mạng của ESP. Mở `http://192.168.4.1`, chọn Wi-Fi 2.4 GHz và chỉ nhập mật khẩu của mạng đã chọn.

Firmware thử kết nối trước. Chỉ sau khi nhận IP mới ghi Wi-Fi vào NVS. Mật khẩu Wi-Fi cũ không hiển thị lại. Setup Mode mặc định hết hạn sau 10 phút và relay luôn OFF. Có thể đổi timeout/số lần thử trong `Component config -> SmartCharge`.

## Monitor

```powershell
idf.py -B build-smartcharge -p COM3 monitor
```

UART 115200. MQTT tự reconnect; telemetry/heartbeat mỗi 10 giây. QoS 1 có PUBACK và Application ACK. ACK trên broker công cộng chỉ để chẩn đoán, không cấp quyền bật relay. Lệnh sạc phải đúng device, HMAC-SHA256, thời hạn và sequence chống replay.

Public topic contract:

```text
iot/charge_station/test/<alias>/telemetry
iot/charge_station/test/<alias>/logs
iot/charge_station/test/<alias>/heartbeat
iot/charge_station/test/<alias>/ack
```

Payload dùng `device=<alias>` để định tuyến và `logical_device=ESP32_001` cho danh tính nghiệp vụ. Web xử lý telemetry IDLE, log allowlist và heartbeat trên các topic giám sát. VietQR sử dụng namespace thanh toán riêng trên cùng broker công cộng.

## VietQR trên broker công cộng

Django và ESP cùng dùng `broker.hivemq.com:8883`. Trong Web, đặt
`STATION_PAYMENT_MODE=live`, để trống `STATION_PAYMENT_MQTT_BROKER`, đặt alias
và mã logic theo thiết bị đã provision rồi nhập cùng khóa `key_hex` dưới
`STATION_PAYMENT_KEY_<mã logic>`. Cấu hình SePay và gán trụ cho bản ghi có alias
đúng trong Admin. ESP cần xác nhận gán trụ rồi báo READY trước khi Web tạo mã
VietQR 10.000đ. LCD dùng cùng mã với Web, chuyển sang Live Monitor sau START
hợp lệ và trở lại trang thanh toán sau khi Web xác nhận DONE.
