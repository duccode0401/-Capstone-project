import json
import re
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError

DEVICE_ID_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,31}")
ESP_DEVICE_ID = re.compile(r"ESP_[0-9]{4}")
VERSION_PATTERN = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9.-]+)?")


def version_parts(value):
    return bool(isinstance(value, str) and VERSION_PATTERN.fullmatch(value))


def public_device_routes():
    try:
        extra = json.loads(settings.MQTT_PUBLIC_TEST_EXTRA_DEVICES)
    except ValueError as exc:
        raise ValidationError("MQTT_PUBLIC_TEST_EXTRA_DEVICES must be a JSON alias map.") from exc
    if not isinstance(extra, dict):
        raise ValidationError("MQTT_PUBLIC_TEST_EXTRA_DEVICES must be a JSON alias map.")
    default = settings.MQTT_PUBLIC_TEST_DEVICE
    if default in extra:
        raise ValidationError("The default public MQTT alias cannot also be in the extra alias map.")
    routes = dict(extra)
    if default or not extra:
        routes[default] = settings.MQTT_PUBLIC_TEST_LOGICAL_DEVICE
    if any(not re.fullmatch(r"SC_TEST_[a-f0-9]{16}", alias)
           or not isinstance(logical, str) or not DEVICE_ID_PATTERN.fullmatch(logical)
           for alias, logical in routes.items()) or len(set(routes.values())) != len(routes):
        raise ValidationError("Public MQTT devices require unique provisioning aliases and logical IDs.")
    return routes


def logical_device_id(routing_id):
    if settings.MQTT_PUBLIC_TEST_MODE and routing_id:
        try:
            return public_device_routes().get(routing_id, routing_id)
        except ValidationError:
            pass
    return routing_id


def device_online_cutoff(now):
    return now - timedelta(seconds=settings.DEVICE_STALE_SECONDS)


def device_is_online(device, now):
    activity = device.last_heartbeat_at or device.last_seen_at
    return activity is not None and activity >= device_online_cutoff(now)
