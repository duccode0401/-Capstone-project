"""SmartCharge station payment wire protocol, revision 1."""
import binascii
import hashlib
import hmac
import re
import secrets

from .device_identity import version_parts
from .mqtt_ingestion import MESSAGE_ID

PREFIX = "iot/charge_station/v1/payment"
STATUSES = {"READY", "QR_DISPLAYED", "STARTED", "CHARGING", "DONE", "ABORTED", "ERROR", "CANCELLED"}
REPORT_REASONS = {
    "CHARGING": ("MQTT_RECONNECTED",),
    "DONE": ("MQTT_RECONNECTED",),
    "ABORTED": ("POWER_LOSS", "RESET", "LOCAL_FAULT"),
}
COMMON = ("protocol_version", "message_id", "device", "logical_device")
FIELDS = {
    "station": ("assigned", "expires_at"),
    "qr": ("session_id", "amount_vnd", "payment_content", "qr_payload", "expires_at", "seq"),
    "cancel": ("session_id", "expires_at", "seq"),
    "start": ("session_id", "amount_vnd", "port", "expires_at", "seq"),
    "state": ("session_id", "status", "energy_wh", "expires_at", "seq"),
    "sync": ("session_id", "status", "energy_wh", "expires_at", "seq"),
    "ack": ("acked_message_id", "acked_type", "status"),
}
SESSION = re.compile(r"[A-F0-9]{8}")
VIETQR_MEMO_LIMIT = 25
ENERGY = re.compile(r"(?:0|[1-9][0-9]{0,8})\.[0-9]{3}")


def _fields(kind, payload):
    fields = (*COMMON, *FIELDS[kind])
    if kind == "ack" and payload.get("acked_type") == "station" and "firmware_version" in payload:
        fields += ("firmware_version",)
    if kind in {"state", "sync"} and "reason" in payload:
        fields += ("reason",)
    return fields


def canonical(kind, payload):
    values = (str(payload[field]) for field in _fields(kind, payload))
    return "\n".join(("SC-PAYMENT-1", kind, *values)).encode("ascii")


def signature(key, kind, payload):
    return hmac.new(key, canonical(kind, payload), hashlib.sha256).hexdigest()


def message_id():
    return f"{secrets.token_hex(8)}-{secrets.token_hex(4)}"


def signed(key, kind, routing, logical, *, wire_id=None, **fields):
    data = dict(protocol_version=2, message_id=wire_id or message_id(), device=routing,
                logical_device=logical, **fields)
    return {**data, "signature": signature(key, kind, data)}


def verified(key, kind, data, routing, logical, now):
    if set(data) != {*_fields(kind, data), "signature"}:
        return False
    if (type(data["protocol_version"]) is not int or data["protocol_version"] != 2
            or data["device"] != routing or data["logical_device"] != logical
            or not isinstance(data["message_id"], str) or not MESSAGE_ID.fullmatch(data["message_id"])
            or not isinstance(data["signature"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", data["signature"])):
        return False
    if kind == "ack":
        if (not isinstance(data["acked_message_id"], str)
                or not MESSAGE_ID.fullmatch(data["acked_message_id"])
                or data["acked_type"] not in ("station", "qr", "start")
                or data["status"] not in ("SUCCESS", "FAILED")
                or ("firmware_version" in data and not version_parts(data["firmware_version"]))):
            return False
    else:
        status = data["status"]
        session = data["session_id"]
        if (not isinstance(status, str) or status not in STATUSES
                or ("reason" in data and data["reason"] not in REPORT_REASONS.get(status, ()))
                or not isinstance(session, str)
                or (session != "" if status == "READY" else not SESSION.fullmatch(session))
                or not isinstance(data["energy_wh"], str) or not ENERGY.fullmatch(data["energy_wh"])
                or type(data["seq"]) is not int or not 0 < data["seq"] < 2**63
                or type(data["expires_at"]) is not int or not now < data["expires_at"] <= now + 120):
            return False
    return hmac.compare_digest(data["signature"], signature(key, kind, data))


def valid_memo(memo):
    return (isinstance(memo, str) and 0 < len(memo) <= VIETQR_MEMO_LIMIT
            and bool(re.fullmatch(r"[A-Z0-9_]+", memo)))


def vietqr(bin_code, account, amount, memo):
    if not valid_memo(memo):
        raise ValueError("Invalid VietQR transfer memo")
    def tlv(tag, value):
        return f"{tag}{len(value.encode('ascii')):02d}{value}"

    beneficiary = tlv("00", bin_code) + tlv("01", account)
    institution = tlv("00", "A000000727") + tlv("01", beneficiary) + tlv("02", "QRIBFTTA")
    payload = (tlv("00", "01") + tlv("01", "12") + tlv("38", institution)
               + tlv("53", "704") + tlv("54", str(amount)) + tlv("58", "VN")
               + tlv("62", tlv("08", memo)) + "6304")
    return payload + f"{binascii.crc_hqx(payload.encode('ascii'), 0xffff):04X}"
