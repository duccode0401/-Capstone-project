# SmartCharge Web

Django dashboard, payment workflow, device telemetry/log history and a standalone MQTT subscriber. Web OTA, mDNS and the local Mosquitto/CA toolchain have been removed. Existing OTA database tables remain as read-only legacy data so upgrades do not delete history.

## MQTT modes

`MQTT_PUBLIC_TEST_MODE=true` is the safe development default. It uses TLS with the operating system's public CA store and the device-specific topics:

```text
iot/charge_station/test/<SC_TEST_alias>/telemetry
iot/charge_station/test/<SC_TEST_alias>/logs
iot/charge_station/test/<SC_TEST_alias>/heartbeat
iot/charge_station/test/<SC_TEST_alias>/ack
```

Firmware 2.1 trong `firmware 1.0/` đọc alias và mã thiết bị từ cấu hình NVS tạo bằng `provisioning/device.json`. Khi nâng cấp, dùng lại alias và mã logic đã cấp cho thiết bị ở Web:

```dotenv
MQTT_PUBLIC_TEST_MODE=true
MQTT_PUBLIC_TEST_DEVICE=SC_TEST_0123456789abcdef
MQTT_PUBLIC_TEST_LOGICAL_DEVICE=ESP32_001
MQTT_BROKER=broker.hivemq.com
MQTT_PORT=8883
```

Payload v2 dùng `device` bằng alias để định tuyến và `logical_device=ESP32_001` cho danh tính nghiệp vụ. ACK trả về đúng topic alias, giữ nguyên `message_id` và `message_type`. TLS luôn dùng CA store hệ điều hành và xác minh hostname `broker.hivemq.com`.

Public monitoring accepts idle telemetry, allow-listed device logs and heartbeats. When station payments run in live mode, the broker also carries signed station assignments, VietQR, START and charging state. Public broker clients can observe payloads and interrupt delivery. Configure a distinct HMAC key per device.

To use a private broker instead, set `MQTT_PUBLIC_TEST_MODE=false`, use a private TLS broker and unique backend credentials. The backend deliberately rejects known public brokers in this mode. Current firmware-compatible operational topics remain `iot/charge_station/v1/telemetry`, `logs`, `heartbeat`, `status`, device ACK and orders topics.

Copy `.env.example` to `.env` and set the broker through `MQTT_BROKER`, `MQTT_PORT`, `MQTT_USERNAME`, `MQTT_PASSWORD` and optional `MQTT_CA_FILE`. Leave `MQTT_CA_FILE` empty for a certificate issued by a public CA. Secrets and databases must not be committed.

## Run on Windows

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
# Set MQTT_PUBLIC_TEST_DEVICE in .env to the provisioned SC_TEST_<16 hex> alias.
.\scripts\Start-SmartCharge.ps1
```

The launcher performs Django checks, verifies migrations, collects static files, performs a harmless MQTT TLS/QoS 1 round trip, and starts exactly one Django process plus one subscriber. It binds to `0.0.0.0:8000` by default and prints current private-LAN URLs; use `-LoopbackOnly` to bind only to `127.0.0.1`. Django dynamically refreshes allowed private IPv4 hosts, so no Wi-Fi IP is hard-coded.

For Ngrok add its hostname to `DJANGO_EXTRA_HOSTS` and its full HTTPS origin to `DJANGO_CSRF_TRUSTED_ORIGINS`. Example: `DJANGO_EXTRA_HOSTS=example.ngrok-free.app` and `DJANGO_CSRF_TRUSTED_ORIGINS=https://example.ngrok-free.app`.

## Checks

```powershell
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test
python manage.py collectstatic --noinput
python manage.py mqtt_health --ping
```

WhiteNoise serves collected CSS/JavaScript when `DEBUG=false`. Subscriber reconnect delay is exponential from 1 to 30 seconds. MQTT audit payloads retain only validated measurements/status fields and redact free-form messages.

## Per-station VietQR checkout

Open `/payment/order/` to select a station enabled in Django Admin. Customers can request a 10,000 VND QR when the station's device is online, reports firmware 2.1 or later, acknowledges the station assignment, and sends a signed READY state. Demo mode sends a non-payable test QR to the LCD and the web. Live mode requires MQTT over TLS, a per-device HMAC key, compatible firmware and SePay. See the [setup and testing guide](WEB_BUILD_GUIDE.md#thanh-toán-vietqr-theo-trụ) and [MQTT payment contract](../MQTT_PAYMENT_PROTOCOL.md).
