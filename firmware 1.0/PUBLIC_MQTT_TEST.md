# Public MQTT bench mode

Firmware kết nối cố định `broker.hivemq.com:8883` qua TLS có xác minh CA. Không dùng IP laptop, mDNS, UDP discovery, CA tự tạo, username hoặc password MQTT.

Broker công cộng có thể bị quan sát hoặc gián đoạn. Alias được lưu trong NVS
và dùng làm định tuyến. Heartbeat, telemetry, log và ACK giám sát dùng
`iot/charge_station/test/<SC_TEST_alias>/`.

Giao thức thanh toán dùng `iot/charge_station/v1/payment/<SC_TEST_alias>/`
trên cùng broker. ESP xác minh HMAC, alias, mã logic, số tiền, phiên, thời hạn,
sequence và trạng thái relay trước khi bắt đầu sạc. ACK giám sát dùng để chẩn
đoán. Web xác nhận thanh toán qua SePay. Xem [schema và HMAC](../MQTT_PAYMENT_PROTOCOL.md).
