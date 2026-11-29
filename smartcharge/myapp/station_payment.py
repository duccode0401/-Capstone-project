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
import ssl
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import certifi
import qrcode
from django.conf import settings
from django.db import DatabaseError, transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache

from . import payment_wire as wire
from .models import ChargerPort, ChargingSession, MqttReceipt, PaymentOrder, StationTransfer
from .mqtt_config import PUBLIC_BROKER_HOSTS

AMOUNT = 10000
ORDER_LIFETIME = timedelta(minutes=10)
MEMO = re.compile(r"(?<![A-Z0-9_])ESP[0-9]{3}_10000_[0-9]{8}_[A-F0-9]{8}(?![A-Z0-9_])")
SHORT_MEMO = re.compile(r"(?<![A-Z0-9_])(ESP[0-9]{3})([0-9]{8})([A-F0-9]{8})(?![A-Z0-9_])")
VIETNAM = ZoneInfo("Asia/Ho_Chi_Minh")
logger = logging.getLogger(__name__)


def routes():
    try:
        mapping = json.loads(settings.STATION_PAYMENT_ROUTES)
    except ValueError:
        return {}
    if not isinstance(mapping, dict) or any(
        not re.fullmatch(r"ESP32_[0-9]{3}", logical)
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
    if settings.MQTT_PUBLIC_TEST_MODE:
        return "", 0, "", "", ""
    return (settings.MQTT_BROKER, settings.MQTT_PORT, settings.MQTT_USERNAME,
            settings.MQTT_PASSWORD, settings.MQTT_CA_FILE)


def live():
    host, port, username, password, _ = _broker_settings()
    host = host.strip().lower().rstrip(".")
    return (
        settings.STATION_PAYMENT_MODE == "live"
        and bool(re.fullmatch(r"[a-z0-9.-]+", host)) and 1 <= port <= 65535
        and bool(username.strip() and password and settings.SEPAY_WEBHOOK_API_KEY)
        and not any(host == public or host.endswith("." + public) for public in PUBLIC_BROKER_HOSTS)
        and bool(re.fullmatch(r"[0-9]{6}", settings.STATION_PAYMENT_BANK_BIN))
        and bool(re.fullmatch(r"[0-9]{1,19}", settings.SEPAY_ACCOUNT_NUMBER))
    )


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
    if not live():
        return []
    return [(f"{wire.PREFIX}/{route}/{kind}", 1)
            for route, logical in routes().items() if device_key(logical)
            for kind in ("state", "sync", "ack")]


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


@transaction.atomic
def prepare_order(port_id, now):
    port = ports().select_for_update().select_related("device").get(pk=port_id)
    order = _active(port)
    if order and (order.session_id or order.expires_at > now):
        return order
    if order:
        order.station_active = False
        order.save(update_fields=["station_active"])
    if not _fresh(port, now) or port.payment_state.get("status") != "READY":
        return None
    if ChargingSession.objects.filter(device=port.device, port_no=1,
                                      status__in=("assigned", "charging")).exists():
        return None
    logical = routes()[port.device.device_id]
    key = device_key(logical)
    if not key:
        return None
    session_code = secrets.token_hex(4).upper()
    station = f"ESP{logical[-3:]}"
    date = now.astimezone(VIETNAM).strftime("%d%m%Y")
    memo = f"{station}{date}{session_code}"
    order = PaymentOrder(
        port=port, code=f"{station}_{AMOUNT}_{date}_{session_code}",
        session_code=session_code, amount_vnd=AMOUNT,
        expires_at=now + ORDER_LIFETIME, station_active=True,
    )
    port.payment_state["out_seq"] = port.payment_state.get("out_seq", 0) + 1
    order.qr_command = _command(
        port, logical, key, "qr", order, expires_at=int(order.expires_at.timestamp()),
        payment_content=memo,
        qr_payload=wire.vietqr(settings.STATION_PAYMENT_BANK_BIN, settings.SEPAY_ACCOUNT_NUMBER, AMOUNT, memo),
    )
    order.save()
    port.save(update_fields=["payment_state"])
    return order


@transaction.atomic
def _publish_pending(client, port_id, now):
    port = ports().select_for_update().get(pk=port_id)
    order = _active(port)
    if order is None or order.command_ack:
        return
    kind = "start" if order.session_id else "qr"
    data = order.start_command if order.session_id else order.qr_command
    if not data or data["expires_at"] <= int(now.timestamp()):
        return
    if order.session_id and order.session.status != "assigned":
        return
    routing = order.port.device.device_id
    logical = routes().get(routing)
    key = device_key(logical)
    if (key is None or data["device"] != routing or data["logical_device"] != logical
            or not hmac.compare_digest(data["signature"], wire.signature(key, kind, data))):
        return
    client.publish(f"{wire.PREFIX}/{routing}/{kind}", json.dumps(data), qos=1, retain=False)


def pump(client):
    if not live() or not client.is_connected():
        return
    try:
        port_ids = list(ports().values_list("pk", flat=True))
    except DatabaseError:
        logger.warning("Could not list stations for payment dispatch")
        return
    for port_id in port_ids:
        try:
            now = timezone.now()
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
        elif status in {"ABORTED", "ERROR"}:
            order.command_ack = "FAILED"
            order.save(update_fields=["command_ack"])
        elif not order.session_id:
            return False
        elif status in {"STARTED", "CHARGING"}:
            if order.session.status not in {"assigned", "charging"}:
                return False
            order.session.status = "charging"
            order.session.save(update_fields=["status", "updated_at"])
        elif status == "DONE":
            if order.session.status not in {"assigned", "charging"}:
                return False
            order.session.status = "done"
            order.session.save(update_fields=["status", "updated_at"])
            order.station_active = False
            order.save(update_fields=["station_active"])

    state.update(status="READY" if status == "DONE" else status,
                 seen=int(now.timestamp()), in_seq=data["seq"], energy_wh=data["energy_wh"])
    if kind == "sync" and order and status in {"READY", "QR_DISPLAYED"}:
        order.command_ack = ""
        order.save(update_fields=["command_ack"])
    port.save(update_fields=["payment_state"])
    return True


@transaction.atomic
def _apply(routing, kind, data, now):
    port = ports().select_for_update().get(device__device_id=routing)
    order = _active(port)
    if kind == "ack":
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
    if not live() or key is None or not wire.verified(key, kind, data, routing, logical, int(now.timestamp())):
        return
    try:
        ack = _apply(routing, kind, data, now)
    except (DatabaseError, ChargerPort.DoesNotExist):
        return
    if ack:
        client.publish(f"{wire.PREFIX}/{routing}/ack", json.dumps(ack), qos=1, retain=False)


@transaction.atomic
def reconcile(event, now):
    tx_id, amount = event.get("id"), event.get("transferAmount")
    if (type(tx_id) is not int or not 0 < tx_id < 2**63
            or type(amount) is not int or not 0 < amount < 2**63
            or event.get("transferType") != "in"
            or event.get("accountNumber") != settings.SEPAY_ACCOUNT_NUMBER):
        return JsonResponse({"success": False}, status=400)
    matches = set()
    for field in ("content", "code"):
        value = event.get(field)
        if isinstance(value, str):
            value = value.upper()
            matches.update(MEMO.findall(value))
            matches.update(f"{station}_{AMOUNT}_{date}_{code}"
                           for station, date, code in SHORT_MEMO.findall(value))
    code = next(iter(matches)) if len(matches) == 1 else ""
    order = PaymentOrder.objects.filter(code=code, session_code__isnull=False).first() if code else None
    if order:
        port = ChargerPort.objects.select_for_update().select_related("device").get(pk=order.port_id)
        order.refresh_from_db()
    receipt, created = StationTransfer.objects.get_or_create(
        transaction_id=tx_id, defaults={"order": order, "amount_vnd": amount, "result": "UNMATCHED"},
    )
    if not created:
        return JsonResponse({"success": True})
    if order:
        date = event.get("transactionDate")
        try:
            paid_at = datetime.strptime(date, "%Y-%m-%d %H:%M:%S").replace(tzinfo=VIETNAM)
        except (TypeError, ValueError):
            paid_at = None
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
        elif not paid_at or not (order.expires_at - ORDER_LIFETIME).replace(microsecond=0) <= paid_at <= now:
            receipt.result = "INVALID_BANK_TIME"
        else:
            can_start = (
                port.is_active and _fresh(port, now) and key is not None
                and port.payment_state.get("status") in {"READY", "QR_DISPLAYED"}
                and order.qr_command.get("device") == port.device.device_id
                and order.qr_command.get("logical_device") == logical
                and not ChargingSession.objects.filter(device=port.device, port_no=1,
                                                       status__in=("assigned", "charging")).exists()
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


@never_cache
def checkout(request):
    if request.method not in {"GET", "HEAD"}:
        return HttpResponse(status=405, headers={"Allow": "GET, HEAD"})
    stations = []
    now = timezone.now()
    enabled = live()
    configured_routes = routes()
    for port in ports().select_related("device"):
        order = _active(port) if enabled else None
        status = "Offline" if enabled else "Thử nghiệm"
        qr = memo = None
        if enabled and _fresh(port, now) and device_key(configured_routes[port.device.device_id]):
            if order and order.session_id:
                status = "Đang chờ trụ xác nhận"
                if order.session.status == "charging":
                    status = "Đang sạc"
                if port.payment_state.get("status") in {"ABORTED", "ERROR"} or order.command_ack == "FAILED" or (
                    order.session.status == "assigned" and order.start_command["expires_at"] <= int(now.timestamp())
                ):
                    status = "Cần đối soát"
            elif (order and order.expires_at > now
                  and port.payment_state.get("status") in {"READY", "QR_DISPLAYED"}):
                status = "Chờ thanh toán"
                if configured_routes[port.device.device_id] == request.GET.get("station"):
                    image = io.BytesIO()
                    qrcode.make(order.qr_command["qr_payload"]).save(image, format="PNG")
                    qr = base64.b64encode(image.getvalue()).decode("ascii")
                    memo = order.qr_command["payment_content"]
            elif port.payment_state.get("status") in {"READY", "QR_DISPLAYED"}:
                status = "Sẵn sàng"
        stations.append(dict(logical=configured_routes[port.device.device_id], status=status, qr=qr, memo=memo))
    if not enabled:
        known = {item["logical"] for item in stations}
        stations.extend(dict(logical=logical, status="Thử nghiệm")
                        for logical in configured_routes.values() if logical not in known)
    stations.sort(key=lambda item: item["logical"])
    selected = next((item for item in stations if item["logical"] == request.GET.get("station")), None)
    return render(request, "myapp/station_payment.html", {
        "stations": stations, "selected": selected, "demo": not enabled,
    })
