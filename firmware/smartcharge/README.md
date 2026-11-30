# SmartCharge ESP32 firmware 2.10

LCD ILI9341 320×240. Sau khi Wi-Fi và MQTT kết nối, ESP báo heartbeat. Web gửi
gán trụ qua MQTT đã ký. ESP xác nhận gán trụ để web tạo VietQR. Khi đã kết nối MQTT và chưa nhận gán trụ, LCD hiện `Chua tao tru sac tren web`. Khi đã gán, LCD hiện mã thiết bị và VietQR 10.000đ; web dùng cùng
payload sau khi ESP báo `QR_DISPLAYED`. Khi nhận lệnh START đúng phiên, LCD
chuyển sang Live Monitor với mã thiết bị, điện áp, dòng điện, công suất và Wh.
Kết thúc phiên, ESP tắt relay, báo DONE và trở về trang thanh toán sau khi web xác nhận.

## Cấu hình và build trên Windows

Mở PowerShell với ESP-IDF 5.5.1. Trong `menuconfig → Example Configuration`, nhập
SSID/mật khẩu Wi-Fi, bật **Use public EMQX MQTT over TLS**, nhập alias
`SC_TEST_…` đã cấp, mã logic `ESP_0001` và khóa HMAC riêng 64 ký tự hex.
Broker công cộng dùng `broker.emqx.io:8883`. Cho phép NTP để ESP xác thực
thời hạn bản tin. Đổi COM3 nếu máy nhận cổng khác.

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

Trong `smartcharge/.env`, đặt `MQTT_PUBLIC_TEST_MODE=true`, `MQTT_BROKER=broker.emqx.io`,
`MQTT_PORT=8883`, `MQTT_PUBLIC_TEST_DEVICE` bằng alias đã nhập trên ESP và
`MQTT_PUBLIC_TEST_LOGICAL_DEVICE=ESP_0001`. Để trống `STATION_PAYMENT_MQTT_BROKER`
để dùng chung broker công cộng. Với nhiều ESP, khai báo các alias riêng trong
`MQTT_PUBLIC_TEST_EXTRA_DEVICES`.

Đặt `STATION_PAYMENT_MODE=live`, cấu hình SePay và nhập `STATION_PAYMENT_KEY_ESP_0001`
giống khóa HMAC của ESP. Chạy cả Django và `python mqtt_subscriber.py`. Trong Admin,
gán trụ cho bản ghi thiết bị theo đúng alias `SC_TEST_…`; LCD sẽ hiện mã logic `ESP_0001`.
Broker công cộng có thể làm gián đoạn bản tin và người khác có thể đọc nội dung công khai
trên topic. Khóa HMAC chỉ lưu trong cấu hình ESP và web.

Xem [giao thức MQTT](../../MQTT_PAYMENT_PROTOCOL.md) để biết schema và mẫu HMAC.
