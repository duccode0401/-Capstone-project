import json
import logging
import os
import threading
import time

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "smartcharge.settings")

import django

django.setup()

import paho.mqtt.client as mqtt
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError, close_old_connections, transaction
from django.utils import timezone

from myapp.device_identity import public_device_routes
from myapp.iot_services import process_device_log, process_telemetry
from myapp.models import ChargerDevice, ChargingSession
from myapp.mqtt_config import mqtt_connection, public_test_heartbeat_topic, public_test_topics
from myapp.mqtt_ingestion import cleanup, ingest, on_publish
from myapp.sepay import dispatch_paid_orders
from myapp import station_payment


MQTT_TOPIC_STATUS = "iot/charge_station/v1/status"
MQTT_TOPIC_TELEMETRY = "iot/charge_station/v1/telemetry"
MQTT_TOPIC_LOGS = "iot/charge_station/v1/logs"
MQTT_TOPIC_HEARTBEAT = "iot/charge_station/v1/heartbeat"
SUBSCRIPTIONS = [
    (MQTT_TOPIC_HEARTBEAT, 1),
    (MQTT_TOPIC_STATUS, 1),
    (MQTT_TOPIC_TELEMETRY, 1),
    (MQTT_TOPIC_LOGS, 1),
]
PUBLIC_TEST_EVENTS = {
    "BOOT": ("INFO", "Relay OFF; application starting"),
    "CHARGE_COMPLETED": ("INFO", "Charging completed; relay OFF"),
    "CHARGING_STARTED": ("INFO", "Charging session started"),
    "CHARGING_STOPPED": ("WARNING", "Charging stopped; relay OFF"),
    "HEALTHY": ("INFO", "Application startup health checks passed"),
    "HEAP_LOW": ("WARNING", "Internal RAM pressure"),
    "MQTT_ERROR": ("WARNING", "MQTT transport error"),
    "MQTT_CONNECTED": ("INFO", "MQTT session connected"),
    "MQTT_DISCONNECTED": ("WARNING", "MQTT session disconnected"),
    "PAYMENT_ACCEPTED": ("INFO", "Authenticated order accepted"),
    "PAYMENT_REJECTED": ("WARNING", "Order rejected by device"),
    "REBOOT_REASON": ("INFO", "Device restarted"),
    "RELAY_OFF": ("INFO", "Relay OFF"),
    "RELAY_ON": ("INFO", "Relay ON after authenticated command"),
    "SENSOR_ERROR": ("ERROR", "ADC measurement failed; relay OFF"),
    "WATCHDOG_RESET": ("WARNING", "Watchdog reset"),
    "WIFI_CONNECTED": ("INFO", "Wi-Fi obtained IP address"),
    "WIFI_DISCONNECTED": ("WARNING", "Wi-Fi disconnected; reconnecting"),
}
PUBLIC_MEASUREMENTS = (
    "voltage_v", "current_a", "power_w", "energy_total_wh", "energy_delta_wh", "interval_s",
    "heap_free_bytes", "rssi_dbm",
)
ACTIVE_STATUSES = ("assigned", "charging")
MAX_PAYLOAD_BYTES = 4096

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("smartcharge.mqtt_subscriber")


def mark_session_done(device_id, port_no):
    """Đánh dấu session active mới nhất trên đúng device/port là hoàn tất."""
    if not device_id or port_no is None:
        logger.warning("DONE missing device or port: device=%r port=%r", device_id, port_no)
        return None
    try:
        port_no = int(port_no)
    except (TypeError, ValueError):
        logger.warning("DONE has invalid port: device=%r port=%r", device_id, port_no)
        return None

    with transaction.atomic():
        active = list(
            ChargingSession.objects.select_for_update()
            .filter(
                device__device_id=device_id,
                port_no=port_no,
                status__in=ACTIVE_STATUSES,
            )
            .filter(paymentorder__session_code__isnull=True)
            .order_by("-created_at", "-id")[:2]
        )
        now = timezone.now()
        ChargerDevice.objects.filter(device_id=device_id).update(last_seen_at=now)
        if not active:
            latest = (
                ChargingSession.objects.filter(
                    device__device_id=device_id, port_no=port_no
                )
                .order_by("-created_at", "-id")
                .first()
            )
            if latest and latest.status == "done":
                logger.info(
                    "Duplicate/stale DONE ignored for completed session=%s device=%s port=%s",
                    latest.id, device_id, port_no,
                )
            else:
                logger.warning(
                    "DONE ignored: no active session for device=%s port=%s",
                    device_id, port_no,
                )
            return None
        if len(active) > 1:
            logger.error(
                "Multiple active sessions device=%s port=%s; updating newest=%s only",
                device_id, port_no, active[0].id,
            )
        session = active[0]
        session.status = "done"
        session.save(update_fields=["status", "updated_at"])
        logger.info("Session=%s changed to done device=%s port=%s", session.id, device_id, port_no)
        return session


def _subscriptions():
    if settings.MQTT_PUBLIC_TEST_MODE:
        return [(topic, 1) for device in public_device_routes()
                for topic in (*public_test_topics(device), public_test_heartbeat_topic(device))]
    return SUBSCRIPTIONS


def _connection_subscriptions():
    topics = _subscriptions()
    if station_payment.uses_shared_public_broker():
        return [*topics, *station_payment.subscriptions()]
    return topics


def on_connect(client, userdata, connect_flags, reason_code, properties):
    if reason_code != 0:
        logger.error("MQTT connection failed: reason=%s", reason_code)
        return
    subscriptions = _connection_subscriptions()
    result, message_id = client.subscribe(subscriptions)
    logger.info(
        "[MQTT] CONNECTED subscription_request=%s result=%s mid=%s",
        [topic for topic, _ in subscriptions], result, message_id,
    )


def on_subscribe(client, userdata, mid, reason_codes, properties):
    subscriptions = _connection_subscriptions()
    denied = [topic for (topic, _), reason in zip(subscriptions, reason_codes) if reason.is_failure]
    logger.info("[MQTT] SUBSCRIBED %s", [topic for topic, _ in subscriptions if topic not in denied])
    if denied:
        logger.error("Broker denied subscriptions: %s", ", ".join(denied))


def on_disconnect(client, userdata, disconnect_flags, reason_code, properties):
    logger.warning("MQTT disconnected: reason=%s; client will reconnect", reason_code)


def _dispatch_public_test(topic, data):
    device = data["device"]
    telemetry, logs = public_test_topics(device)
    if topic == telemetry and data.get("charging") is False and data.get("status") == "IDLE":
        sample = {key: data.get(key) for key in PUBLIC_MEASUREMENTS}
        if "firmware_version" in data:
            sample["firmware_version"] = data["firmware_version"]
        return process_telemetry(dict(sample, device=device, port=1, charging=False, status="IDLE"))
    if topic == logs:
        event = data.get("event")
        if isinstance(event, str) and event in PUBLIC_TEST_EVENTS:
            level, message = PUBLIC_TEST_EVENTS[event]
            return process_device_log({
                "device": device, "level": level, "event": event,
                "message": message, "uptime_ms": data.get("uptime_ms"),
            })
    raise ValidationError("Unexpected MQTT test message.")


def _dispatch(topic, data):
    if settings.MQTT_PUBLIC_TEST_MODE:
        return _dispatch_public_test(topic, data)
    if topic == MQTT_TOPIC_STATUS:
        if not isinstance(data, dict) or data.get("status") != "DONE":
            raise ValidationError("Unsupported charging status message.")
        return mark_session_done(data.get("device"), data.get("port"))
    if topic == MQTT_TOPIC_TELEMETRY:
        return process_telemetry(data)
    if topic == MQTT_TOPIC_LOGS:
        return process_device_log(data)
    raise ValidationError("Unexpected MQTT topic.")


def on_message(client, userdata, msg):
    if station_payment.uses_shared_public_broker() and msg.topic.startswith(station_payment.wire.PREFIX + "/"):
        on_payment_message(client, userdata, msg)
        return
    if msg.topic not in dict(_subscriptions()) or getattr(msg, "retain", False) is True:
        return
    close_old_connections()
    kind = msg.topic.rsplit("/", 1)[-1]
    try:
        if len(msg.payload) > MAX_PAYLOAD_BYTES:
            raise ValueError("Oversized message")
        data = json.loads(msg.payload.decode("utf-8"), object_pairs_hook=_unique_object)
        if not isinstance(data, dict):
            raise ValueError("JSON object required")
    except (ValueError, RecursionError):
        ingest(client, msg.topic, kind, {}, _dispatch, invalid_json=True)
    else:
        if data.get("message_type") != "ack":
            ingest(client, msg.topic, kind, data, _dispatch)
    finally:
        close_old_connections()


def on_payment_connect(client, userdata, flags, reason_code, properties):
    if reason_code == 0:
        topics = station_payment.subscriptions()
        if topics:
            client.subscribe(topics)
    else:
        logger.warning("Payment MQTT connection failed: reason=%s", reason_code)


def on_payment_message(client, userdata, msg):
    if (msg.topic not in dict(station_payment.subscriptions())
            or getattr(msg, "retain", False) is True or len(msg.payload) > MAX_PAYLOAD_BYTES):
        return
    try:
        data = json.loads(msg.payload.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return
    if isinstance(data, dict):
        close_old_connections()
        try:
            station_payment.receive(client, msg.topic, data)
        finally:
            close_old_connections()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _timeout_worker(payment_client):
    next_maintenance = 0
    while True:
        close_old_connections()
        try:
            if time.monotonic() >= next_maintenance:
                next_maintenance = time.monotonic() + 30
                cleanup()
                if not settings.MQTT_PUBLIC_TEST_MODE:
                    dispatch_paid_orders()
            if payment_client is not None:
                station_payment.pump(payment_client, auto_issue=True, send_bindings=True)
        except (DatabaseError, ValidationError):
            logger.warning("MQTT maintenance deferred")
        finally:
            close_old_connections()
        time.sleep(5 if payment_client is not None else 30)


def _sepay_poll_worker():
    while True:
        close_old_connections()
        try:
            station_payment.poll_transfers(timezone.now())
        except DatabaseError:
            logger.warning("SePay reconciliation deferred; retrying")
        finally:
            close_old_connections()
        time.sleep(5)


def on_connect_fail(client, userdata):
    logger.warning("[MQTT] TCP/TLS connection failed. Check broker hostname, Internet and CA settings.")


def start_payment_mqtt():
    if not station_payment.subscriptions():
        return None
    try:
        config = station_payment.mqtt_connection()
    except (OSError, ValueError):
        logger.error("Payment MQTT TLS configuration is invalid")
        return None
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="" if not config["username"] else "smartcharge-payment-backend")
    if config["username"]:
        client.username_pw_set(config["username"], config["password"])
    client.tls_set_context(config["tls"])
    client.max_queued_messages_set(256)
    client.on_connect = on_payment_connect
    client.on_message = on_payment_message
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    client.connect_async(config["hostname"], config["port"], keepalive=60)
    client.loop_start()
    return client


def start_mqtt_subscriber():
    test_mode = settings.MQTT_PUBLIC_TEST_MODE
    try:
        config = mqtt_connection(subscribe_only=True)
    except ValidationError as exc:
        raise SystemExit(exc.messages[0]) from exc
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                         client_id="" if test_mode else "smartcharge-backend")
    if config["auth"] is not None:
        client.username_pw_set(**config["auth"])
    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_disconnect = on_disconnect
    client.on_connect_fail = on_connect_fail
    client.on_message = on_message
    client.on_publish = on_publish
    client.smartcharge_ack_mids = {}
    client.max_queued_messages_set(256)
    client.tls_set_context(config["tls"])
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    client.connect_async(config["hostname"], config["port"], keepalive=60)
    payment_client = client if station_payment.uses_shared_public_broker() else start_payment_mqtt()
    threading.Thread(target=_timeout_worker, args=(payment_client,), name="subscriber-maintenance",
                     daemon=True).start()
    if station_payment.polling_enabled():
        threading.Thread(target=_sepay_poll_worker, name="sepay-reconciliation", daemon=True).start()
    logger.info(
        "Starting one standalone MQTT subscriber %s:%s (never run inside Django workers)",
        config["hostname"], config["port"],
    )
    try:
        client.loop_forever(retry_first_connection=True)
    finally:
        if payment_client is not None and payment_client is not client:
            payment_client.disconnect()
            payment_client.loop_stop()


if __name__ == "__main__":
    if os.name == "nt":
        import msvcrt

        lock_dir = settings.BASE_DIR / ".run"
        lock_dir.mkdir(exist_ok=True)
        with (lock_dir / "mqtt-subscriber.lock").open("a+b") as lock:
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise SystemExit("[MQTT] Subscriber is already running for this installation.") from None
            start_mqtt_subscriber()
    else:
        start_mqtt_subscriber()
