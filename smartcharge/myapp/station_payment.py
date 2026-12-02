"""Per-station checkout, bank reconciliation and signed MQTT transitions."""
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
from decimal import Decimal
import ssl
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import certifi
import qrcode
import requests
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache

from . import payment_wire as wire
from .device_identity import device_is_online, public_device_routes
from .models import (
    ChargerPort, ChargingSession, ChargingStation, MqttReceipt, PaymentOrder, StationTransfer,
)
from .mqtt_config import PUBLIC_BROKER_HOSTS, PUBLIC_TEST_PORT

AMOUNT = 10000
STATION_ID = re.compile(r"(?:ESP32_[0-9]{3}|ESP_[0-9]{4})")
MINIMUM_FIRMWARE = "2.1"
BINDING_SECONDS = 20
ORDER_LIFETIME = timedelta(minutes=10)
DEMO_LIFETIME = timedelta(minutes=2)
SEPAY_LIST_URL = "https://my.sepay.vn/userapi/transactions/list"
DEMO_CODE = re.compile(r"SCD[A-F0-9]{8}")
MEMO = re.compile(r"(?<![A-Z0-9_])ESP[0-9]{3}_10000_[0-9]{8}_[A-F0-9]{8}(?![A-Z0-9_])")
CURRENT_MEMO = re.compile(r"(?<![A-Z0-9_])(?:ESP32_[0-9]{3}|ESP[0-9]{4})_10000_[A-F0-9]{8}(?![A-Z0-9_])")
COMPACT_MEMO = re.compile(r"(?<![A-Z0-9_])(ESP32[0-9]{3}|ESP[0-9]{4})10000([A-F0-9]{8})(?![A-Z0-9_])")
SHORT_MEMO = re.compile(r"(?<![A-Z0-9_])(ESP[0-9]{3})([0-9]{8})([A-F0-9]{8})(?![A-Z0-9_])")
VIETNAM = ZoneInfo("Asia/Ho_Chi_Minh")
logger = logging.getLogger(__name__)


def uses_shared_public_broker():
    return settings.MQTT_PUBLIC_TEST_MODE and not settings.STATION_PAYMENT_MQTT_BROKER


def routes():
    if uses_shared_public_broker():
        try:
            return {route: logical for route, logical in public_device_routes().items()
                    if STATION_ID.fullmatch(logical)}
        except ValidationError:
            return {}
    try:
        mapping = json.loads(settings.STATION_PAYMENT_ROUTES)
    except ValueError:
        return {}
    if not isinstance(mapping, dict) or any(
        not STATION_ID.fullmatch(logical)
        or not isinstance(route, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]{1,31}", route)
        for logical, route in mapping.items()
    ):
        return {}
    if len(set(mapping.values())) != len(mapping):
        return {}
    return {route: logical for logical, route in mapping.items()}


def _broker_settings():
    if settings.STATION_PAYMENT_MQTT_BROKER:
        return (
            settings.STATION_PAYMENT_MQTT_BROKER, settings.STATION_PAYMENT_MQTT_PORT,
            settings.STATION_PAYMENT_MQTT_USERNAME, settings.STATION_PAYMENT_MQTT_PASSWORD,
            settings.STATION_PAYMENT_MQTT_CA_FILE,
        )
    if uses_shared_public_broker():
        return settings.MQTT_BROKER, settings.MQTT_PORT, "", "", settings.MQTT_CA_FILE
    return (settings.MQTT_BROKER, settings.MQTT_PORT, settings.MQTT_USERNAME,
            settings.MQTT_PASSWORD, settings.MQTT_CA_FILE)


def station_mqtt_enabled():
    host, port, username, password, _ = _broker_settings()
    host = host.strip().lower().rstrip(".")
    if uses_shared_public_broker():
        transport_ok = host in PUBLIC_BROKER_HOSTS and port == PUBLIC_TEST_PORT
    else:
        transport_ok = (bool(re.fullmatch(r"[a-z0-9.-]+", host)) and 1 <= port <= 65535
                        and bool(username.strip() and password)
                        and not any(host == public or host.endswith("." + public) for public in PUBLIC_BROKER_HOSTS))
    return (settings.STATION_PAYMENT_MODE in {"demo", "live"} and transport_ok and bool(routes()))


def live():
    return (
        settings.STATION_PAYMENT_MODE == "live"
        and station_mqtt_enabled()
        and bool(settings.SEPAY_WEBHOOK_API_KEY or settings.SEPAY_API_TOKEN)
        and bool(re.fullmatch(r"[0-9]{6}", settings.STATION_PAYMENT_BANK_BIN))
        and bool(re.fullmatch(r"[0-9]{1,19}", settings.SEPAY_ACCOUNT_NUMBER))
    )


def demo():
    return settings.STATION_PAYMENT_MODE == "demo" and station_mqtt_enabled()


def mqtt_connection():
    host, port, username, password, ca_file = _broker_settings()
    return {
        "hostname": host.strip(), "port": port, "username": username, "password": password,
        "tls": ssl.create_default_context(cafile=ca_file or certifi.where()),
    }


def device_key(logical):
    if logical is None:
        return None
    name = f"STATION_PAYMENT_KEY_{logical}"
    value = os.environ.get(name, "")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", value):
        return None
    if any(other != logical and os.environ.get(f"STATION_PAYMENT_KEY_{other}", "").lower() == value.lower()
           for other in routes().values()):
        return None
    return bytes.fromhex(value)


def subscriptions():
    if not station_mqtt_enabled():
        return []
    kinds = ("state", "sync", "ack") if live() or demo() else ("ack",)
    return [(f"{wire.PREFIX}/{route}/{kind}", 1)
            for route, logical in routes().items() if device_key(logical)
            for kind in kinds]


def ports():
    return ChargerPort.objects.filter(port_no=1, is_active=True, device__device_id__in=routes())


def _active(port):
    return PaymentOrder.objects.filter(port=port, station_active=True).select_related("session").first()


def _fresh(port, now):
    return port.payment_state.get("seen", 0) > int(now.timestamp()) - settings.DEVICE_STALE_SECONDS


def _command(station_port, logical, key, kind, order, **fields):
    return wire.signed(
        key, kind, station_port.device.device_id, logical,
        session_id=order.session_code, amount_vnd=AMOUNT,
        seq=station_port.payment_state["out_seq"], **fields,
    )


def _payment_memo(logical, session_code):
    prefix = logical if logical.startswith("ESP32_") else logical.replace("_", "")
    return f"{prefix}_{AMOUNT}_{session_code}"


def _reported_firmware(device):
    if device.last_heartbeat_at:
        if device.mqtt_health.get("mode") == "RECOVERY":
            return ""
        return device.mqtt_health.get("firmware_version") or device.running_version
    return device.telemetry.order_by("-received_at", "-pk").values_list(
        "firmware_version", flat=True,
    ).first() or device.running_version


def _supported_version(reported):
    if not isinstance(reported, str):
        return False
    version = re.fullmatch(r"([0-9]{1,9}(?:\.[0-9]{1,9}){1,3})(-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?",
                           reported)
    if not version:
        return False
    parts = tuple(map(int, version[1].split(".")))
    minimum = tuple(map(int, MINIMUM_FIRMWARE.split(".")))
    return parts[:2] >= minimum and (not version[2] or parts > minimum + (0,) * (len(parts) - 2))


def _available(device, now):
    return device_is_online(device, now) and (
        uses_shared_public_broker() or _supported_version(_reported_firmware(device))
    )


def _binding_confirmed(port, now):
    state = port.payment_state
    return (state.get("binding_confirmed_until", 0) > int(now.timestamp())
            and (not uses_shared_public_broker() or _supported_version(state.get("binding_firmware")))
            and ChargingStation.objects.filter(
                pk=state.get("binding_station_id"), device_id=port.device_id, charging_enabled=True,
            ).exists())


def _payable_qr(order):
    memo = order.qr_command.get("payment_content")
    return (not DEMO_CODE.fullmatch(order.code)
            and memo in (order.code, order.code.replace("_", "")) and wire.valid_memo(memo))


def _demo_payload(code):
    return f"SMARTCHARGE DEMO - KHONG THANH TOAN - {code}"


def _allowed_qr(order):
    if demo():
        return (bool(DEMO_CODE.fullmatch(order.code))
                and order.qr_command.get("qr_payload") == _demo_payload(order.code))
    return live() and _payable_qr(order)


def _busy(device):
    return ChargingSession.objects.filter(device=device, port_no=1,
                                           status__in=("paid", "waiting", "assigned", "charging")).exists()


def _ready(port, now):
    return (_binding_confirmed(port, now) and device_is_online(port.device, now) and _fresh(port, now)
            and port.payment_state.get("status") in {"READY", "QR_DISPLAYED"})


def _displayed(port, order):
    state = port.payment_state
    return state.get("status") == "QR_DISPLAYED" and state.get("session_id") == order.session_code


@transaction.atomic
def prepare_order(port_id, now):
    port = ports().select_for_update().select_related("device").get(pk=port_id)
    order = _active(port)
    if not _available(port.device, now) or not _ready(port, now) or _busy(port.device):
        return None
    if order and order.session_id:
        return None
    if order and order.expires_at > now and order.command_ack != "FAILED":
        return order if _allowed_qr(order) else None
    if order:
        order.station_active = False
        order.save(update_fields=["station_active"])
    if port.payment_state.get("status") != "READY":
        return None
    logical = routes()[port.device.device_id]
    key = device_key(logical)
    if not key:
        return None
    session_code = secrets.token_hex(4).upper()
    demo_mode = demo()
    if not demo_mode and not live():
        return None
    code = f"SCD{session_code}" if demo_mode else _payment_memo(logical, session_code)
    memo = code if demo_mode else code.replace("_", "")
    if not wire.valid_memo(memo):
        return None
    order = PaymentOrder(
        port=port, code=code,
        session_code=session_code, amount_vnd=AMOUNT,
        expires_at=now + (DEMO_LIFETIME if demo_mode else ORDER_LIFETIME), station_active=True,
    )
    port.payment_state["out_seq"] = port.payment_state.get("out_seq", 0) + 1
    order.qr_command = _command(
        port, logical, key, "qr", order, expires_at=int(order.expires_at.timestamp()),
        payment_content=memo,
        qr_payload=(_demo_payload(memo) if demo_mode else
                    wire.vietqr(settings.STATION_PAYMENT_BANK_BIN, settings.SEPAY_ACCOUNT_NUMBER, AMOUNT, memo)),
    )
    order.save()
    port.save(update_fields=["payment_state"])
    return order


@transaction.atomic
def request_session_cancel(session_id):
    port_id = PaymentOrder.objects.filter(session_id=session_id, station_active=True).values_list("port_id", flat=True).first()
    if port_id is None:
        return False
    port = ChargerPort.objects.select_for_update().get(pk=port_id)
    order = _active(port)
    if order is None or order.session_id != session_id:
        return False
    if not order.cancel_command:
        order.cancel_command = {"requested": True}
        order.save(update_fields=["cancel_command"])
    return True


def _publish_cancel(client, port, order, now):
    routing = port.device.device_id
    logical = routes().get(routing)
    key = device_key(logical)
    if not key:
        return
    data = order.cancel_command
    if data.get("expires_at", 0) <= int(now.timestamp()):
        state = port.payment_state
        state["out_seq"] = state.get("out_seq", 0) + 1
        data = wire.signed(key, "cancel", routing, logical, session_id=order.session_code,
                           expires_at=int(now.timestamp()) + 60, seq=state["out_seq"])
        order.cancel_command = data
        order.save(update_fields=["cancel_command"])
        port.save(update_fields=["payment_state"])
    client.publish(f"{wire.PREFIX}/{routing}/cancel", json.dumps(data), qos=1, retain=False)


@transaction.atomic
def _publish_pending(client, port_id, now):
    port = ports().select_for_update().select_related("device").get(pk=port_id)
    order = _active(port)
    if order is None or not device_is_online(port.device, now):
        return
    if order.cancel_command:
        _publish_cancel(client, port, order, now)
        return
    if order.command_ack:
        return
    kind = "start" if order.session_id else "qr"
    data = order.start_command if order.session_id else order.qr_command
    if not data or data["expires_at"] <= int(now.timestamp()):
        return
    if order.session_id:
        if (not live() or not _payable_qr(order) or order.session.status != "assigned"
                or not _ready(port, now) or not _displayed(port, order)):
            return
    elif (not _available(port.device, now) or not _allowed_qr(order)
          or not _ready(port, now) or _busy(port.device)):
        return
    routing = order.port.device.device_id
    logical = routes().get(routing)
    key = device_key(logical)
    if (key is None or data["device"] != routing or data["logical_device"] != logical
            or not hmac.compare_digest(data["signature"], wire.signature(key, kind, data))):
        return
    client.publish(f"{wire.PREFIX}/{routing}/{kind}", json.dumps(data), qos=1, retain=False)


@transaction.atomic
def _station_binding(routing, logical, key, now):
    station = ChargingStation.objects.filter(
        device__device_id=routing, charging_enabled=True,
    ).first()
    expires = int(now.timestamp()) + BINDING_SECONDS
    data = wire.signed(key, "station", routing, logical, assigned=int(station is not None), expires_at=expires)
    if station:
        port, _ = ChargerPort.objects.select_for_update().get_or_create(device_id=station.device_id, port_no=1)
    else:
        port = ports().select_for_update().filter(device__device_id=routing).first()
    if port:
        state = port.payment_state
        station_id = station.pk if station else None
        previous_station_id = state.get("binding_station_id")
        if previous_station_id != station_id:
            state.update(binding_confirmed_until=0, seen=0, status="")
            if previous_station_id is not None:
                PaymentOrder.objects.filter(
                    port=port, station_active=True, session__isnull=True,
                ).update(station_active=False)
        state.update(binding_station_id=station_id,
                     binding_message_id=data["message_id"], binding_expires_at=expires)
        port.save(update_fields=["payment_state"])
    return data


def publish_station_bindings(client, now):
    for routing, logical in routes().items():
        key = device_key(logical)
        if key:
            data = _station_binding(routing, logical, key, now)
            client.publish(f"{wire.PREFIX}/{routing}/station", json.dumps(data), qos=1, retain=False)


def pump(client, *, auto_issue=False, send_bindings=False):
    if not station_mqtt_enabled() or not client.is_connected():
        return
    try:
        if send_bindings:
            publish_station_bindings(client, timezone.now())
        if not (live() or demo()):
            return
        port_ids = list(ports().values_list("pk", flat=True))
    except DatabaseError:
        logger.warning("Could not list stations for payment dispatch")
        return
    for port_id in port_ids:
        try:
            now = timezone.now()
            if auto_issue:
                prepare_order(port_id, now)
            _publish_pending(client, port_id, now)
        except (DatabaseError, ChargerPort.DoesNotExist):
            logger.warning("Station payment dispatch deferred for port %s", port_id)


def _state(port, order, data, kind, now):
    state = port.payment_state
    status = data["status"]
    if data["seq"] <= state.get("in_seq", 0):
        return False
    if status == "READY":
        if order and order.session_id:
            return False
    else:
        if order is None or order.session_code != data["session_id"]:
            return False
        if status == "QR_DISPLAYED":
            if order.session_id or order.expires_at <= now:
                return False
        elif status == "CANCELLED":
            if not order.session_id or not order.cancel_command:
                return False
            order.session.status = "cancelled"
            order.station_active = False
            order.save(update_fields=["station_active"])
        elif status in {"ABORTED", "ERROR"}:
            order.command_ack = "FAILED"
            order.save(update_fields=["command_ack"])
            if order.session_id and data.get("reason"):
                order.session.status = "interrupted"
        elif not order.session_id:
            return False
        elif status in {"STARTED", "CHARGING"}:
            if order.session.status not in {"assigned", "charging"}:
                return False
            order.session.status = "charging"
        elif status == "DONE":
            if order.session.status not in {"assigned", "charging", "interrupted"}:
                return False
            order.session.status = "done"
            order.station_active = False
            order.save(update_fields=["station_active"])

        if order.session_id:
            session = order.session
            session.energy_wh = max(session.energy_wh, Decimal(data["energy_wh"]))
            if data.get("reason"):
                session.last_report_reason = data["reason"]
            session.save(update_fields=["status", "energy_wh", "last_report_reason", "updated_at"])

    state.update(status=status, session_id=data["session_id"],
                 seen=int(now.timestamp()), in_seq=data["seq"], energy_wh=data["energy_wh"])
    if kind == "sync" and order and status in {"READY", "QR_DISPLAYED"}:
        order.command_ack = ""
        order.save(update_fields=["command_ack"])
    port.save(update_fields=["payment_state"])
    return True


@transaction.atomic
def _apply(routing, kind, data, now):
    port = ports().select_for_update().filter(device__device_id=routing).first()
    if port is None:
        station = ChargingStation.objects.filter(device__device_id=routing, charging_enabled=True).first()
        if station is None or kind not in {"state", "sync"} or data["status"] != "READY":
            return
        port, _ = ChargerPort.objects.select_for_update().get_or_create(device_id=station.device_id, port_no=1)
        if not port.is_active:
            return
    order = _active(port)
    if demo() and order and not DEMO_CODE.fullmatch(order.code):
        if kind != "ack" or data["acked_type"] != "station":
            return
    if kind == "ack":
        if data["acked_type"] == "station":
            state = port.payment_state
            if (data["status"] == "SUCCESS" and data["acked_message_id"] == state.get("binding_message_id")
                    and state.get("binding_expires_at", 0) > int(now.timestamp())
                    and ChargingStation.objects.filter(
                        pk=state.get("binding_station_id"), device_id=port.device_id, charging_enabled=True,
                    ).exists()):
                state["binding_confirmed_until"] = state["binding_expires_at"]
                state["binding_firmware"] = data.get("firmware_version")
                port.save(update_fields=["payment_state"])
            return
        if not order:
            return
        expected = "start" if order.session_id else "qr"
        command = order.start_command if order.session_id else order.qr_command
        if (data["acked_type"] == expected and command
                and command["message_id"] == data["acked_message_id"] and not order.command_ack):
            order.command_ack = data["status"]
            order.save(update_fields=["command_ack"])
        return

    receipt = MqttReceipt.objects.filter(device_id=port.device_id, message_id=data["message_id"]).first()
    if receipt:
        if receipt.digest != data["signature"]:
            return
    else:
        if not _state(port, order, data, kind, now):
            # The device may reboot after DONE was committed and before receiving the ACK.
            historical = PaymentOrder.objects.filter(
                port=port, session_code=data["session_id"], station_active=False,
            )
            done = data["status"] == "DONE" and historical.filter(session__status="done").exists()
            abandoned = data["status"] == "ABORTED" and historical.filter(
                session__isnull=True, command_ack="FAILED",
            ).exists()
            cancelled = data["status"] == "CANCELLED" and historical.filter(session__status="cancelled").exists()
            if not (done or abandoned or cancelled):
                return
        MqttReceipt.objects.create(device_id=port.device_id, message_id=data["message_id"],
                                   digest=data["signature"], last_seen_at=now)
    ack_id = hashlib.sha256(f"payment-ack/{routing}/{kind}/{data['message_id']}".encode("ascii")).hexdigest()
    logical = routes()[routing]
    return wire.signed(
        device_key(logical), "ack", routing, logical, wire_id=f"{ack_id[:16]}-{ack_id[16:24]}",
        acked_message_id=data["message_id"], acked_type=kind, status="SUCCESS",
    )


def receive(client, topic, data):
    _, routing, kind = topic.rsplit("/", 2)
    logical = routes().get(routing)
    key = device_key(logical)
    now = timezone.now()
    if kind in {"state", "sync"} and data.get("status") == "READY" and "session_id" not in data:
        data = {**data, "session_id": ""}
    binding_ack = kind == "ack" and data.get("acked_type") == "station"
    demo_message = demo() and (
        (kind in {"state", "sync"} and data.get("status") in ("READY", "QR_DISPLAYED", "ERROR", "ABORTED"))
        or (kind == "ack" and data.get("acked_type") == "qr")
    )
    if (not station_mqtt_enabled() or not (binding_ack or demo_message or live()) or key is None
            or not wire.verified(key, kind, data, routing, logical, int(now.timestamp()))):
        return
    try:
        ack = _apply(routing, kind, data, now)
    except (DatabaseError, ChargerPort.DoesNotExist):
        return
    if ack:
        client.publish(f"{wire.PREFIX}/{routing}/ack", json.dumps(ack), qos=1, retain=False)


def _transfer_references(event):
    full_matches = set()
    shortened_matches = set()
    for field in ("content", "code"):
        value = event.get(field)
        if isinstance(value, str):
            value = value.upper()
            full_matches.update(MEMO.findall(value))
            full_matches.update(CURRENT_MEMO.findall(value))
            for device, session in COMPACT_MEMO.findall(value):
                prefix = f"{device[:5]}_{device[5:]}" if len(device) == 8 else device
                full_matches.add(f"{prefix}_{AMOUNT}_{session}")
            shortened_matches.update(f"{station}_{AMOUNT}_{date}_{code}"
                           for station, date, code in SHORT_MEMO.findall(value))
    return full_matches, shortened_matches


def polling_enabled():
    return live() and bool(settings.SEPAY_API_TOKEN) and not settings.SEPAY_WEBHOOK_API_KEY


def _poll_event(row):
    if not isinstance(row, dict) or not isinstance(row.get("account_number"), str):
        return None
    tx_id, amount, debit = (str(row.get(name, "")) for name in ("id", "amount_in", "amount_out"))
    if (not re.fullmatch(r"[0-9]{1,19}", tx_id)
            or not re.fullmatch(r"[0-9]{1,19}(?:\.0{1,2})?", amount)
            or not re.fullmatch(r"0+(?:\.0{1,2})?", debit)):
        return None
    return {
        "id": int(tx_id), "transferAmount": int(amount.split(".", 1)[0]),
        "accountNumber": row["account_number"], "transferType": "in",
        "transactionDate": row.get("transaction_date"),
        "content": row.get("transaction_content"), "code": row.get("code"),
    }


def poll_transfers(now):
    if not polling_enabled():
        return
    recent_orders = PaymentOrder.objects.filter(
        expires_at__gte=now - ORDER_LIFETIME, session_code__isnull=False,
    ).exclude(code__startswith="SCD")
    earliest = recent_orders.order_by("expires_at").values_list("expires_at", flat=True).first()
    if earliest is None:
        return
    lookback = (earliest - ORDER_LIFETIME).astimezone(VIETNAM).replace(second=0, microsecond=0)
    try:
        response = requests.get(
            SEPAY_LIST_URL,
            headers={"Authorization": f"Bearer {settings.SEPAY_API_TOKEN}"},
            params={"account_number": settings.SEPAY_ACCOUNT_NUMBER,
                    "transaction_date_min": lookback.strftime("%Y-%m-%d %H:%M:%S"), "limit": 5000},
            timeout=(3, 5),
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        logger.warning("SePay transaction polling unavailable; retrying")
        return
    if (not isinstance(payload, dict) or payload.get("status") != 200
            or not isinstance(payload.get("transactions"), list)):
        logger.warning("Unexpected SePay transaction list response")
        return

    # Reconciliation already deduplicates API/webhook events by the SePay ID.
    for row in payload["transactions"]:
        event = _poll_event(row)
        if event is None or event["accountNumber"] != settings.SEPAY_ACCOUNT_NUMBER:
            continue
        full, shortened = _transfer_references(event)
        references = full | shortened
        if references and recent_orders.filter(code__in=references).exists():
            reconcile(event, timezone.now(), minute_precision=True)


@transaction.atomic
def reconcile(event, now, *, minute_precision=False):
    tx_id, amount = event.get("id"), event.get("transferAmount")
    if (type(tx_id) is not int or not 0 < tx_id < 2**63
            or type(amount) is not int or not 0 < amount < 2**63
            or event.get("transferType") != "in"
            or event.get("accountNumber") != settings.SEPAY_ACCOUNT_NUMBER):
        return JsonResponse({"success": False}, status=400)
    full_matches, shortened_matches = _transfer_references(event)
    matches = full_matches | shortened_matches
    code = next(iter(matches)) if len(matches) == 1 else ""
    order = PaymentOrder.objects.filter(code=code, session_code__isnull=False).first() if code else None
    if order:
        port = ChargerPort.objects.select_for_update().select_related("device").get(pk=order.port_id)
        order.refresh_from_db()
    receipt, created = StationTransfer.objects.get_or_create(
        transaction_id=tx_id, defaults={"order": order, "amount_vnd": amount, "result": "UNMATCHED"},
    )
    if not created:
        retry_bank_time = (
            minute_precision and order is not None and receipt.order_id == order.pk
            and receipt.amount_vnd == amount and receipt.result == "INVALID_BANK_TIME"
        )
        if not retry_bank_time:
            return JsonResponse({"success": True})
    if order:
        date = event.get("transactionDate")
        try:
            paid_at = datetime.strptime(date, "%Y-%m-%d %H:%M:%S").replace(tzinfo=VIETNAM)
        except (TypeError, ValueError):
            paid_at = None
        issued_at = (order.expires_at - ORDER_LIFETIME).replace(microsecond=0)
        if minute_precision and paid_at is not None and paid_at.second == 0:
            issued_at = issued_at.replace(second=0)
        logical = routes().get(port.device.device_id)
        key = device_key(logical)
        if amount != AMOUNT:
            receipt.result = "UNDERPAID" if amount < AMOUNT else "OVERPAID"
        elif order.session_id:
            receipt.result = "EXTRA_TRANSFER"
        elif not order.station_active or order.expires_at <= now or (
            paid_at and paid_at >= order.expires_at
        ):
            receipt.result = "LATE"
        elif code not in full_matches or not _payable_qr(order):
            receipt.result = "MEMO_REVIEW"
        elif not paid_at or not issued_at <= paid_at <= now:
            receipt.result = "INVALID_BANK_TIME"
        else:
            can_start = (
                port.is_active and _available(port.device, now) and _ready(port, now) and key is not None
                and _displayed(port, order)
                and order.qr_command.get("device") == port.device.device_id
                and order.qr_command.get("logical_device") == logical
                and not _busy(port.device)
            )
            order.session = ChargingSession.objects.create(
                device=port.device, port_no=1, amount_vnd=AMOUNT, status="assigned" if can_start else "paid",
                sepay_transaction_id=str(tx_id),
            )
            if can_start:
                port.payment_state["out_seq"] += 1
                order.start_command = _command(
                    port, logical, key, "start", order, port=1,
                    expires_at=int((now + timedelta(seconds=90)).timestamp()),
                )
                port.save(update_fields=["payment_state"])
                order.command_ack = ""
                receipt.result = "ACCEPTED"
            else:
                order.command_ack = "FAILED"
                receipt.result = "PAID_NEEDS_REVIEW"
            order.save(update_fields=["session", "start_command", "command_ack"])
        receipt.save(update_fields=["result"])
    return JsonResponse({"success": True})


def _order_qr(order):
    image = io.BytesIO()
    qrcode.make(order.qr_command["qr_payload"]).save(image, format="PNG")
    return base64.b64encode(image.getvalue()).decode("ascii")


def _selected_station(station, configured, now, requested_session=None):
    result = {"logical": str(station.pk), "status": "Trụ chưa sẵn sàng",
              "qr": None, "memo": None, "can_pay": False}
    device = station.device
    if not device_is_online(device, now):
        result["status"] = "Thiết bị đang offline"
        return result
    if not uses_shared_public_broker() and not _supported_version(_reported_firmware(device)):
        result["status"] = f"Thiết bị cần firmware {MINIMUM_FIRMWARE} trở lên"
        return result
    demo_mode = demo()
    if not (live() or demo_mode):
        result["status"] = "Web chưa cấu hình xong thanh toán VietQR."
        return result
    logical = configured.get(device.device_id)
    if not device_key(logical):
        result["status"] = "Trụ chưa cấu hình kết nối thanh toán."
        return result
    port = ports().filter(device=device).first()
    if port is None:
        result["status"] = "Đang chờ thiết bị xác nhận gán trụ"
        return result
    order = _active(port)
    if (uses_shared_public_broker() and port.payment_state.get("binding_firmware")
            and not _supported_version(port.payment_state["binding_firmware"])):
        result["status"] = f"Thiết bị cần firmware {MINIMUM_FIRMWARE} trở lên"
        return result
    if not _binding_confirmed(port, now) and not (order and order.session_id):
        result["status"] = "Đang chờ thiết bị xác nhận gán trụ"
        return result
    if demo_mode:
        result["status"] = "Đang chờ trụ hiển thị QR demo"
        if (order and not order.session_id and order.expires_at > now and _allowed_qr(order)
                and _ready(port, now) and _displayed(port, order)):
            result.update(status="QR demo. Chỉ dùng để thử quét.", qr=_order_qr(order),
                          memo=order.code, demo=True)
        return result
    if order and order.session_id:
        result.update(energy_wh=str(order.session.energy_wh), last_report_reason=order.session.last_report_reason)
        if order.cancel_command:
            result["status"] = "Đang chờ ESP xác nhận hủy phiên"
        elif order.session.status == "interrupted":
            reason = {"POWER_LOSS": "ESP bị mất nguồn", "RESET": "ESP đã khởi động lại"}.get(
                order.session.last_report_reason, "ESP đã dừng sạc",
            )
            result["status"] = f"{reason}. Đã lưu {order.session.energy_wh} Wh."
        elif order.session.status == "charging":
            result["status"] = "Đang sạc"
        elif (order.command_ack == "FAILED" or port.payment_state.get("status") in {"ABORTED", "ERROR"}
              or order.start_command.get("expires_at", 0) <= int(now.timestamp())):
            result["status"] = "Vui lòng liên hệ hỗ trợ để kiểm tra thanh toán"
        else:
            result["status"] = "Đang chờ thiết bị"
    elif _ready(port, now) and not _busy(device):
        payable = order and order.expires_at > now and _payable_qr(order)
        result["can_pay"] = bool(payable or port.payment_state.get("status") == "READY")
        show_qr = payable and requested_session == order.session_code
        if show_qr and _displayed(port, order):
            result.update(status="Chờ thanh toán", qr=_order_qr(order), memo=order.qr_command["payment_content"], can_pay=False)
        elif show_qr:
            result.update(status="Đang chờ trụ hiển thị mã VietQR", can_pay=False)
        elif result["can_pay"]:
            result["status"] = "Sẵn sàng thanh toán"
    return result


@never_cache
def checkout(request):
    if request.method not in {"GET", "HEAD", "POST"}:
        return HttpResponse(status=405, headers={"Allow": "GET, HEAD, POST"})
    now = timezone.now()
    configured = routes()
    stations = list(ChargingStation.objects.filter(
        charging_enabled=True, device__isnull=False,
    ).select_related("device").order_by("name", "pk"))
    station_id = request.POST.get("station") if request.method == "POST" else request.GET.get("station")
    station = next((item for item in stations if str(item.pk) == station_id), None)
    if request.method == "POST":
        if station and _selected_station(station, configured, now)["can_pay"]:
            port = ports().filter(device=station.device).first()
            if port:
                try:
                    order = prepare_order(port.pk, now)
                except (DatabaseError, ChargerPort.DoesNotExist):
                    return HttpResponse("Chưa tạo được mã thanh toán.", status=503)
                if order:
                    return redirect(f"{reverse('myapp:payment_order')}?station={station.pk}&pay={order.session_code}")
        return redirect(f"{reverse('myapp:payment_order')}?station={station.pk}" if station
                        else reverse("myapp:payment_order"))
    data = {
        "demo_mode": demo(),
        "stations": [{"logical": str(item.pk), "label": item.name} for item in stations],
        "selected": _selected_station(station, configured, now, request.GET.get("pay"))
        if station else None,
    }
    if request.GET.get("format") == "json":
        return JsonResponse(data)
    return render(request, "myapp/station_payment.html", data)
