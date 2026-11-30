# SmartCharge ESP32 firmware 2.10

LCD ILI9341 320×240. Sau khi Wi-Fi và MQTT kết nối, ESP báo heartbeat. Web gửi
gán trụ qua MQTT đã ký. ESP xác nhận gán trụ để web tạo VietQR. Khi đã kết nối MQTT và chưa nhận gán trụ, LCD hiện `Chua tao tru sac tren web`. Khi đã gán, LCD hiện mã thiết bị và VietQR 10.000đ; web dùng cùng
payload sau khi ESP báo `QR_DISPLAYED`. Khi nhận lệnh START đúng phiên, LCD
chuyển sang Live Monitor với mã thiết bị, điện áp, dòng điện, công suất và Wh.
Kết thúc phiên, ESP tắt relay, báo DONE và trở về trang thanh toán sau khi web xác nhận.

## Cấu hình và build trên Windows

Mở PowerShell với ESP-IDF 5.5.1. Trong `menuconfig → Example Configuration`, nhập
SSID/mật khẩu Wi-Fi, MQTT TLS URI riêng (ví dụ `mqtts://mqtt.example.com:8883`),
tài khoản MQTT của ESP, mã duy nhất dạng `ESP_0001` và khóa HMAC riêng 64 ký tự hex.
Broker phải có chứng chỉ được ESP-IDF certificate bundle tin cậy. Cho phép NTP
để ESP xác thực thời hạn bản tin. Đổi COM3 nếu máy nhận cổng khác.

```powershell
. "C:\Espressif\tools\Microsoft.v5.5.1.PowerShell_profile.ps1"
Set-Location D:\Capstone-project-latest\firmware
idf.py -B build-esp32 menuconfig
idf.py -B build-esp32 build
idf.py -B build-esp32 -p COM3 flash monitor
```

Nếu PowerShell chặn profile, mở một PowerShell dành riêng cho ESP-IDF với
`powershell -ExecutionPolicy Bypass` rồi chạy lại các lệnh trên trong cửa sổ đó.
Cấu hình dự án cũ cần bật **LVGL QR code** (`CONFIG_LV_USE_QRCODE=y`) và đặt
**Main task stack size** là 8192 byte. Bản cấu hình mới lấy hai giá trị này từ
`sdkconfig.defaults`. Không đưa `sdkconfig` hoặc khóa thật lên git.

Mặc định năng lượng mỗi phiên là 900 mWh theo ngưỡng thử nghiệm cũ. Cấu hình
`SC_TARGET_MWH` theo nghiệp vụ và xác nhận đo năng lượng bằng phần cứng thật trước
khi chạy có tải. GPIO25 dùng relay active-high; kiểm tra lần đầu với tải ngắt
khỏi relay. Dùng `Ctrl + ]` để thoát monitor.

## Đồng bộ với web

Đặt `MQTT_PUBLIC_TEST_MODE=false`. Dùng cùng broker TLS cho heartbeat và thanh toán.
Web dùng tài khoản backend; ESP dùng tài khoản và ACL của riêng nó. Ví dụ với
`ESP_0001`, cấp ESP quyền publish `iot/charge_station/v1/heartbeat` và các
topic `iot/charge_station/v1/payment/ESP_0001/{state,sync,ack}`; cấp subscribe cho
`{station,qr,start,ack}` trong namespace thanh toán của chính nó. Web cần quyền
đối ứng và quyền ACK heartbeat.

Đặt `STATION_PAYMENT_MODE=live`, `STATION_PAYMENT_ROUTES={"ESP_0001":"ESP_0001"}`
và `STATION_PAYMENT_KEY_ESP_0001` giống khóa HMAC của ESP. Cấu hình SePay theo
[hướng dẫn Web](../../smartcharge/WEB_BUILD_GUIDE.md#thanh-toán-vietqr-theo-trụ)
và chạy cả Django lẫn `python mqtt_subscriber.py`. Khi thiết bị xuất hiện trong
admin, tạo **Trụ sạc** bằng đúng mã `ESP_0001`. Mã `SC_TEST_…` của firmware
giám sát cũ thuộc chế độ broker công cộng. Trong hệ thống mới, gán trụ cho bản ghi
`ESP_0001` mà firmware 2.10 đăng ký.

Xem [giao thức MQTT](../../MQTT_PAYMENT_PROTOCOL.md) để biết schema và mẫu HMAC.
