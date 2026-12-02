import base64
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch

import zxingcpp
from PIL import Image
from django.contrib.auth import get_user_model
from django.db import OperationalError, close_old_connections
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from mqtt_subscriber import _connection_subscriptions, mark_session_done, on_message, on_payment_message

from . import payment_wire as wire
from .models import ChargerDevice, ChargerPort, ChargingStation, PaymentOrder, StationTransfer
from .station_payment import VIETNAM, poll_transfers, prepare_order, publish_station_bindings, pump, request_session_cancel, uses_shared_public_broker

KEY = "01" * 32
KEYS = {"ESP_0001": KEY, "ESP32_002": "02" * 32}
ROUTES = {"ESP_0001": "alias-1", "ESP32_002": "alias-2"}


@override_settings(
    STATION_PAYMENT_MODE="live", STATION_PAYMENT_ROUTES=json.dumps(ROUTES),
    STATION_PAYMENT_BANK_BIN="970436", MQTT_PUBLIC_TEST_MODE=False,
    MQTT_BROKER="private.example", MQTT_USERNAME="backend", MQTT_PASSWORD="mock-password",
    SEPAY_WEBHOOK_API_KEY="mock-webhook", SEPAY_ACCOUNT_NUMBER="999999999999",
)
class StationPaymentTests(TransactionTestCase):
    def setUp(self):
        keys = {f"STATION_PAYMENT_KEY_{logical}": key for logical, key in KEYS.items()}
        patcher = patch.dict("os.environ", keys)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mqtt = Mock()
        self.port_ids = {}
        self.stations = {}
        for index, (logical, alias) in enumerate(ROUTES.items(), 1):
            device = ChargerDevice.objects.create(
                device_id=alias, last_heartbeat_at=timezone.now(),
                mqtt_health={"firmware_version": "2.10"},
            )
            self.stations[logical] = ChargingStation.objects.create(
                name=f"Trụ {index:02d}", device=device, charging_enabled=True,
            )

    def receive(self, alias, kind, payload):
        receive = on_message if uses_shared_public_broker() else on_payment_message
        receive(self.mqtt, None, SimpleNamespace(
            topic=f"{wire.PREFIX}/{alias}/{kind}", retain=False, payload=json.dumps(payload).encode(),
        ))

    def confirm_binding(self, binding):
        alias = binding["device"]
        logical = binding["logical_device"]
        self.receive(alias, "ack", wire.signed(
            bytes.fromhex(KEYS[logical]), "ack", alias, logical,
            acked_message_id=binding["message_id"], acked_type="station", status="SUCCESS",
        ))

    def state(self, alias, seq, status="READY", session="", kind="state", confirm=True, **fields):
        if confirm and alias not in self.port_ids:
            broker = Mock()
            publish_station_bindings(broker, timezone.now())
            binding = next(json.loads(call.args[1]) for call in broker.publish.call_args_list
                           if call.args[0] == f"{wire.PREFIX}/{alias}/station")
            self.confirm_binding(binding)
        logical = next(logical for logical, route in ROUTES.items() if route == alias)
        payload = wire.signed(
            bytes.fromhex(KEYS[logical]), kind, alias, logical,
            **{"session_id": session, "seq": seq, "status": status, "energy_wh": "0.000",
               "expires_at": int(timezone.now().timestamp()) + 60, **fields},
        )
        self.receive(alias, kind, payload)
        port = ChargerPort.objects.filter(device__device_id=alias, port_no=1).first()
        if port:
            self.port_ids[alias] = port.pk
        return payload

    def checkout(self, logical):
        station = self.stations[logical]
        order = PaymentOrder.objects.filter(port__device_id=station.device_id, station_active=True).first()
        params = {"station": station.pk}
        if order:
            params["pay"] = order.session_code
        return self.client.get(reverse("myapp:payment_order"), params)

    def click_pay(self, logical="ESP_0001"):
        return self.client.post(reverse("myapp:payment_order"), {"station": self.stations[logical].pk})

    def order(self, alias="alias-1"):
        return PaymentOrder.objects.get(port_id=self.port_ids[alias], station_active=True)

    def transfer(self, order, tx_id, **overrides):
        event = {
            "id": tx_id,
            "accountNumber": "999999999999",
            "transferType": "in",
            "transferAmount": 10000,
            "transactionDate": timezone.now().astimezone(VIETNAM).strftime("%Y-%m-%d %H:%M:%S"),
            "content": f"ABC {order.qr_command['payment_content']} IB",
            "code": None,
            **overrides,
        }
        return self.client.post(
            reverse("myapp:sepay_webhook"), event, content_type="application/json",
            HTTP_AUTHORIZATION="Apikey mock-webhook",
        )

    def test_admin_creates_station_only_for_exact_reported_device_code(self):
        self.client.force_login(get_user_model().objects.create_superuser("admin"))
        self.assertEqual(self.client.get(reverse("admin:myapp_chargerdevice_add")).status_code, 403)
        offline = ChargerDevice.objects.create(
            device_id="SC_TEST_89dce56373bed1af", last_seen_at=timezone.now() - timedelta(days=1),
        )
        ChargerDevice.objects.create(device_id="ESP_0003")
        station_add = reverse("admin:myapp_chargingstation_add")
        for code in ("ESP_0003", "sc_test_89dce56373bed1af", "alias-1"):
            response = self.client.post(station_add, {"name": "Trụ mới", "device": code})
            self.assertIn("device", response.context["adminform"].form.errors)
        self.assertFalse(ChargingStation.objects.filter(name="Trụ mới").exists())

        response = self.client.post(station_add, {"name": "Trụ mới", "device": offline.device_id})
        self.assertEqual(response.status_code, 302)
        station = ChargingStation.objects.get(name="Trụ mới")
        self.assertEqual(station.device, offline)
        station_change = reverse("admin:myapp_chargingstation_change", args=[station.pk])
        self.assertContains(self.client.get(station_change), f'value="{offline.device_id}" selected')
        self.assertTrue(station.charging_enabled)
        self.assertFalse(ChargerPort.objects.filter(device=offline).exists())
        response = self.client.get(reverse("myapp:payment_order"), {"station": station.pk})
        self.assertContains(response, station.name)
        self.assertContains(response, "Thiết bị đang offline")
        self.assertIsNone(response.context["selected"]["qr"])

    def test_worker_signs_binding_and_issues_lcd_order_without_web_click(self):
        self.state("alias-1", 1, confirm=False)
        self.mqtt.reset_mock()
        pump(self.mqtt, auto_issue=True, send_bindings=True)
        published = {call.args[0]: json.loads(call.args[1]) for call in self.mqtt.publish.call_args_list}
        binding = published[f"{wire.PREFIX}/alias-1/station"]
        self.assertEqual(binding["logical_device"], "ESP_0001")
        self.assertEqual(binding["assigned"], 1)
        self.assertEqual(binding["signature"], wire.signature(bytes.fromhex(KEY), "station", binding))
        self.assertNotIn(f"{wire.PREFIX}/alias-1/qr", published)
        self.assertNotIn("pay=", self.click_pay().url)
        self.assertFalse(PaymentOrder.objects.exists())
        self.assertContains(self.checkout("ESP_0001"), "Đang chờ thiết bị xác nhận gán trụ")
        self.confirm_binding(binding)
        self.state("alias-1", 2, confirm=False)
        self.mqtt.reset_mock()
        pump(self.mqtt, auto_issue=True)
        published = {call.args[0]: json.loads(call.args[1]) for call in self.mqtt.publish.call_args_list}
        self.assertEqual(published[f"{wire.PREFIX}/alias-1/qr"], self.order().qr_command)
        response = self.client.get(reverse("myapp:payment_order"),
                                   {"station": self.stations["ESP_0001"].pk})
        self.assertIsNone(response.context["selected"]["qr"])
        self.assertIn(f"pay={self.order().session_code}", self.click_pay().url)
        self.assertEqual(PaymentOrder.objects.count(), 1)
        ChargingStation.objects.filter(pk=self.stations["ESP_0001"].pk).update(charging_enabled=False)
        self.mqtt.reset_mock()
        pump(self.mqtt, auto_issue=True, send_bindings=True)
        published = {call.args[0]: json.loads(call.args[1]) for call in self.mqtt.publish.call_args_list}
        self.assertEqual(published[f"{wire.PREFIX}/alias-1/station"]["assigned"], 0)
        self.assertNotIn(f"{wire.PREFIX}/alias-1/qr", published)
        self.confirm_binding(published[f"{wire.PREFIX}/alias-1/station"])
        self.assertFalse(PaymentOrder.objects.filter(station_active=True).exists())
        self.assertIsNone(self.checkout("ESP_0001").context["selected"])

    def test_separate_stations_and_identical_mqtt_and_web_qr(self):
        self.state("alias-1", 1)
        self.state("alias-2", 1)
        self.mqtt.reset_mock()
        pump(self.mqtt)
        self.assertEqual(PaymentOrder.objects.count(), 0)
        for logical in self.stations:
            self.click_pay(logical)
        pump(self.mqtt)
        self.assertEqual(PaymentOrder.objects.count(), 2)
        self.assertEqual(self.mqtt.publish.call_count, 2)
        for call in list(self.mqtt.publish.call_args_list):
            topic, payload = call.args
            routing = topic.split("/")[-2]
            order = self.order(routing)
            self.assertEqual(json.loads(payload), order.qr_command)
            self.assertEqual(call.kwargs, {"qos": 1, "retain": False})
            self.state(routing, 2, "QR_DISPLAYED", order.session_code)
            response = self.checkout(order.qr_command["logical_device"])
            png = base64.b64decode(response.context["selected"]["qr"])
            decoded = zxingcpp.read_barcode(Image.open(io.BytesIO(png)))
            self.assertEqual(decoded.text, order.qr_command["qr_payload"])
            self.assertNotContains(response, self.order(
                "alias-2" if routing == "alias-1" else "alias-1"
            ).qr_command["payment_content"])
        self.assertEqual(self.transfer(self.order(), 110).status_code, 200)
        self.assertIsNotNone(self.order().session_id)
        self.assertIsNone(self.order("alias-2").session_id)

    def test_webhook_reconciliation_and_transaction_idempotency(self):
        self.state("alias-1", 1)
        self.click_pay()
        pump(self.mqtt)
        order = self.order()
        self.state("alias-1", 2, "QR_DISPLAYED", order.session_code)
        cases = {
            1: ("UNMATCHED", {"content": "unrelated"}),
            2: ("UNDERPAID", {"transferAmount": 9999}),
            3: ("OVERPAID", {"transferAmount": 10001}),
            4: ("ACCEPTED", {}),
            5: ("EXTRA_TRANSFER", {}),
        }
        for tx_id, (result, fields) in cases.items():
            with self.subTest(result=result):
                self.assertEqual(self.transfer(order, tx_id, **fields).status_code, 200)
                self.assertEqual(StationTransfer.objects.get(transaction_id=tx_id).result, result)
        self.assertEqual(self.transfer(order, 4).status_code, 200)
        self.assertEqual(self.transfer(order, 6, accountNumber="wrong").status_code, 400)
        self.assertEqual(StationTransfer.objects.count(), 5)
        self.assertEqual(self.order().session.sepay_transaction_id, "4")

    def test_admin_cancel_waits_for_matching_device_confirmation(self):
        self.state("alias-1", 1)
        self.click_pay()
        order = self.order()
        self.state("alias-1", 2, "QR_DISPLAYED", order.session_code)
        self.assertEqual(self.transfer(order, 995).status_code, 200)
        self.state("alias-1", 3, "CHARGING", order.session_code, energy_wh="0.214")
        session = self.order().session
        ChargerDevice.objects.filter(device_id="alias-1").update(
            last_heartbeat_at=timezone.now() - timedelta(days=1),
        )
        self.assertTrue(request_session_cancel(session.pk))
        self.mqtt.reset_mock()
        pump(self.mqtt)
        self.mqtt.publish.assert_not_called()
        self.assertTrue(self.order().station_active)

        ChargerDevice.objects.filter(device_id="alias-1").update(last_heartbeat_at=timezone.now())
        pump(self.mqtt)
        topic, payload = self.mqtt.publish.call_args.args
        self.assertEqual(topic, f"{wire.PREFIX}/alias-1/cancel")
        cancel = json.loads(payload)
        self.assertEqual(cancel["session_id"], order.session_code)
        self.assertEqual(cancel["signature"], wire.signature(bytes.fromhex(KEY), "cancel", cancel))

        self.state("alias-1", 4, "CANCELLED", "00000000")
        self.assertTrue(self.order().station_active)
        self.state("alias-1", 5, "CANCELLED", order.session_code, energy_wh="0.250")
        session.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(session.status, "cancelled")
        self.assertEqual(str(session.energy_wh), "0.250")
        self.assertFalse(order.station_active)
        self.assertTrue(StationTransfer.objects.filter(order=order, result="ACCEPTED").exists())

    def test_signed_reconnect_and_power_loss_preserve_session_energy(self):
        self.state("alias-1", 1)
        self.click_pay()
        order = self.order()
        self.state("alias-1", 2, "QR_DISPLAYED", order.session_code)
        self.assertEqual(self.transfer(order, 994).status_code, 200)

        self.state("alias-1", 3, "CHARGING", order.session_code, kind="sync",
                   energy_wh="0.321", reason="MQTT_RECONNECTED")
        session = self.order().session
        self.assertEqual(session.status, "charging")
        self.assertEqual(str(session.energy_wh), "0.321")
        self.assertEqual(session.last_report_reason, "MQTT_RECONNECTED")

        self.state("alias-1", 4, "ABORTED", order.session_code, kind="sync",
                   energy_wh="0.320", reason="POWER_LOSS")
        session.refresh_from_db()
        self.assertEqual(session.status, "interrupted")
        self.assertEqual(str(session.energy_wh), "0.321")
        self.assertEqual(session.last_report_reason, "POWER_LOSS")
        self.assertContains(self.checkout("ESP_0001"), "ESP bị mất nguồn")

    def test_valid_transfer_while_offline_locks_order_for_reconciliation(self):
        self.state("alias-1", 1)
        self.click_pay()
        pump(self.mqtt)
        order = self.order()
        port = order.port
        port.payment_state["seen"] = 0
        port.save(update_fields=["payment_state"])

        self.assertEqual(self.transfer(order, 98).status_code, 200)
        self.assertEqual(StationTransfer.objects.get(transaction_id=98).result, "PAID_NEEDS_REVIEW")
        order.refresh_from_db()
        self.assertEqual(order.session.status, "paid")
        self.assertEqual(order.start_command, {})
        self.mqtt.reset_mock()
        pump(self.mqtt)
        self.assertFalse(self.mqtt.publish.called)
        self.assertEqual(self.order().pk, order.pk)
        self.assertIsNone(self.checkout("ESP_0001").context["selected"]["qr"])

    def test_expired_order_never_pays_a_replacement(self):
        self.state("alias-1", 1)
        self.click_pay()
        pump(self.mqtt)
        expired = self.order()
        PaymentOrder.objects.filter(pk=expired.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.click_pay()
        pump(self.mqtt)
        self.assertNotEqual(expired.pk, self.order().pk)
        self.assertEqual(self.transfer(expired, 99).status_code, 200)
        self.assertEqual(StationTransfer.objects.get(transaction_id=99).result, "LATE")
        self.assertIsNone(self.order().session_id)

    def test_durable_retry_ack_is_not_state_sync_and_duplicate_done(self):
        self.state("alias-1", 1)
        self.click_pay()
        pump(self.mqtt)
        order = self.order()
        self.state("alias-1", 2, "QR_DISPLAYED", order.session_code, kind="sync")
        pump(self.mqtt)
        self.assertEqual(self.order().qr_command, order.qr_command)
        self.transfer(order, 100)
        order = self.order()
        self.assertEqual(order.session.status, "assigned")
        self.assertIsNone(mark_session_done("alias-1", 1))
        fresh_mqtt_client = Mock()
        pump(fresh_mqtt_client)
        pump(fresh_mqtt_client)
        self.assertEqual(fresh_mqtt_client.publish.call_count, 2)
        for call in fresh_mqtt_client.publish.call_args_list:
            self.assertEqual(json.loads(call.args[1]), order.start_command)
        ack = wire.signed(
            bytes.fromhex(KEY), "ack", "alias-1", "ESP_0001", acked_type="start",
            acked_message_id=order.start_command["message_id"], status="SUCCESS",
        )
        self.receive("alias-1", "ack", ack)
        self.assertEqual(self.order().session.status, "assigned")
        self.state("alias-1", 3, "STARTED", order.session_code, kind="sync")
        self.assertEqual(self.order().session.status, "charging")
        done = self.state("alias-1", 4, "DONE", order.session_code)
        initial_ack = self.mqtt.publish.call_args
        self.receive("alias-1", "state", done)
        self.assertEqual(self.mqtt.publish.call_args, initial_ack)
        pump(self.mqtt)
        order.refresh_from_db()
        self.assertEqual(order.session.status, "done")
        self.assertFalse(PaymentOrder.objects.filter(station_active=True).exists())
        self.state("alias-1", 5, "READY")
        pump(self.mqtt, auto_issue=True)
        replacement = self.order()
        self.assertNotEqual(order.pk, replacement.pk)
        self.state("alias-1", 6, "QR_DISPLAYED", replacement.session_code)
        replay = self.state("alias-1", 7, "DONE", order.session_code, kind="sync")
        ack = json.loads(self.mqtt.publish.call_args.args[1])
        self.assertEqual(ack["acked_message_id"], replay["message_id"])
        self.assertEqual(self.order().pk, replacement.pk)
        response = self.client.get(reverse("myapp:payment_order"),
                                   {"station": self.stations["ESP_0001"].pk, "pay": order.session_code})
        self.assertIsNone(response.context["selected"]["qr"])

    def test_two_workers_and_customers_reuse_single_order(self):
        self.state("alias-1", 1)
        barrier = Barrier(2)

        def run():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return prepare_order(self.port_ids["alias-1"], timezone.now()).pk
            except OperationalError:
                return None  # SQLite retries on the next dispatch tick.
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: run(), range(2)))
        pump(self.mqtt)
        self.assertEqual(PaymentOrder.objects.count(), 1)
        for result in results:
            self.assertIn(result, (None, self.order().pk))
        self.assertEqual(self.checkout("ESP_0001").context["selected"]["memo"],
                         self.checkout("ESP_0001").context["selected"]["memo"])

    def test_rejects_bad_signature_wrong_session_and_stale_sequence(self):
        ready = self.state("alias-1", 2)
        self.click_pay()
        pump(self.mqtt)
        order = self.order()
        self.state("alias-1", 3, "QR_DISPLAYED", order.session_code)
        self.transfer(order, 77)
        self.mqtt.reset_mock()

        self.receive("alias-2", "state", ready)
        self.receive("alias-1", "state", {**ready, "seq": 9})
        self.state("alias-1", 1, "STARTED", order.session_code)
        self.state("alias-1", 4, "DONE", "00000000")
        self.state("alias-1", 4, "DONE", order.session_code,
                   expires_at=int(timezone.now().timestamp()) - 1)
        self.assertEqual(self.order().session.status, "assigned")
        self.assertFalse(self.mqtt.publish.called)

    @override_settings(
        MQTT_PUBLIC_TEST_MODE=True, MQTT_PUBLIC_TEST_DEVICE="SC_TEST_0123456789abcdef",
        MQTT_PUBLIC_TEST_LOGICAL_DEVICE="ESP_0001", MQTT_BROKER="broker.hivemq.com",
        STATION_PAYMENT_MQTT_BROKER="private-payment.example",
        STATION_PAYMENT_MQTT_USERNAME="payment-backend",
        STATION_PAYMENT_MQTT_PASSWORD="mock-password",
    )
    def test_private_payment_can_run_with_public_monitoring(self):
        from mqtt_subscriber import _subscriptions
        from .station_payment import mqtt_connection

        self.assertTrue(all("/test/" in topic for topic, _ in _subscriptions()))
        self.assertEqual(mqtt_connection()["hostname"], "private-payment.example")
        self.state("alias-1", 1)
        self.click_pay()
        pump(self.mqtt)
        self.assertTrue(self.order().qr_command)

    @override_settings(
        MQTT_PUBLIC_TEST_MODE=True, MQTT_BROKER="broker.hivemq.com", MQTT_PORT=8883,
        MQTT_PUBLIC_TEST_DEVICE="SC_TEST_0123456789abcdef", MQTT_PUBLIC_TEST_LOGICAL_DEVICE="ESP_0001",
        MQTT_PUBLIC_TEST_EXTRA_DEVICES="{}", STATION_PAYMENT_MQTT_BROKER="",
    )
    def test_public_broker_issues_qr_and_start_for_signed_provisioned_device(self):
        from .station_payment import mqtt_connection, subscriptions

        routing, logical = "SC_TEST_0123456789abcdef", "ESP_0001"
        device = ChargerDevice.objects.create(device_id=routing, last_heartbeat_at=timezone.now())
        station = self.stations[logical]
        station.device = device
        station.save()
        config = mqtt_connection()
        self.assertEqual((config["hostname"], config["port"], config["username"]), ("broker.hivemq.com", 8883, ""))
        self.assertIn((f"{wire.PREFIX}/{routing}/state", 1), subscriptions())
        connected_topics = dict(_connection_subscriptions())
        self.assertIn(f"iot/charge_station/test/{routing}/heartbeat", connected_topics)
        self.assertIn(f"{wire.PREFIX}/{routing}/ack", connected_topics)

        pump(self.mqtt, auto_issue=True, send_bindings=True)
        binding = json.loads(self.mqtt.publish.call_args.args[1])
        key = bytes.fromhex(KEY)
        now = int(timezone.now().timestamp())
        def state(seq, status, session=""):
            self.receive(routing, "state", wire.signed(
                key, "state", routing, logical, session_id=session, seq=seq, status=status,
                energy_wh="0.000", expires_at=now + 60,
            ))
        state(1, "READY")
        self.confirm_binding(binding)
        pump(self.mqtt, auto_issue=True)
        self.assertFalse(PaymentOrder.objects.exists())

        self.receive(routing, "ack", wire.signed(
            key, "ack", routing, logical, acked_message_id=binding["message_id"],
            acked_type="station", status="SUCCESS", firmware_version="2.10",
        ))
        pump(self.mqtt, auto_issue=True)
        order = PaymentOrder.objects.get(station_active=True)
        self.assertEqual(order.qr_command["device"], routing)
        state(2, "QR_DISPLAYED", order.session_code)
        self.assertIsNotNone(self.checkout(logical).context["selected"]["qr"])
        self.assertEqual(self.transfer(order, 987).status_code, 200)
        pump(self.mqtt)
        topic, payload = self.mqtt.publish.call_args.args
        self.assertEqual(topic, f"{wire.PREFIX}/{routing}/start")
        self.assertEqual(json.loads(payload)["session_id"], order.session_code)

    def test_qr_requires_payment_click_and_minimum_firmware(self):
        self.state("alias-1", 1)
        station = self.stations["ESP_0001"]
        response = self.client.get(reverse("myapp:payment_order"), {"station": station.pk})
        self.assertTrue(response.context["selected"]["can_pay"])
        self.assertIsNone(response.context["selected"]["qr"])

        for version in ("1.99", "2.0.9", "2.1-rc.1"):
            with self.subTest(version=version):
                ChargerDevice.objects.filter(pk=station.device_id).update(mqtt_health={"firmware_version": version})
                self.click_pay()
                self.assertEqual(PaymentOrder.objects.count(), 0)
                self.assertContains(self.checkout("ESP_0001"), "Thiết bị cần firmware 2.1 trở lên")

        for version in ("2.1", "2.1.0", "2.10", "3.0"):
            with self.subTest(version=version):
                ChargerDevice.objects.filter(pk=station.device_id).update(mqtt_health={"firmware_version": version})
                self.assertTrue(self.checkout("ESP_0001").context["selected"]["can_pay"])
        response = self.click_pay()
        self.assertIn(f"pay={self.order().session_code}", response.url)
        self.assertLessEqual(len(self.order().code), wire.VIETQR_MEMO_LIMIT)
        self.assertIsNone(self.checkout("ESP_0001").context["selected"]["qr"])
        self.state("alias-1", 2, "QR_DISPLAYED", self.order().session_code)
        self.assertIsNotNone(self.checkout("ESP_0001").context["selected"]["qr"])
        station.charging_enabled = False
        station.save()
        self.assertIsNone(self.checkout("ESP_0001").context["selected"])

    def test_timeout_hides_qr_and_stops_republish(self):
        self.state("alias-1", 1)
        self.click_pay()
        pump(self.mqtt)
        self.state("alias-1", 2, "QR_DISPLAYED", self.order().session_code)
        self.assertIsNotNone(self.checkout("ESP_0001").context["selected"]["qr"])
        old_time = timezone.now() - timedelta(days=1)
        ChargerDevice.objects.filter(device_id="alias-1").update(last_heartbeat_at=old_time)
        self.mqtt.reset_mock()
        pump(self.mqtt)
        self.assertFalse(self.mqtt.publish.called)
        self.assertEqual(self.order().port.device.last_heartbeat_at, old_time)
        response = self.client.get(reverse("myapp:payment_order"),
                                   {"format": "json", "station": self.stations["ESP_0001"].pk, "pay": self.order().session_code})
        self.assertEqual(response.json()["selected"]["status"], "Thiết bị đang offline")
        self.assertIsNone(response.json()["selected"]["qr"])
        self.assertEqual([item["label"] for item in response.json()["stations"]], ["Trụ 01", "Trụ 02"])

    @override_settings(SEPAY_WEBHOOK_API_KEY="", SEPAY_API_TOKEN="fixture-api-token")
    def test_legacy_sepay_polling_requires_exact_account_and_order(self):
        self.state("alias-1", 1)
        self.click_pay()
        order = self.order()
        self.state("alias-1", 2, "QR_DISPLAYED", order.session_code)
        row = {
            "id": "445",
            "account_number": "999999999999",
            "transaction_date": timezone.now().astimezone(VIETNAM).strftime("%Y-%m-%d %H:%M:%S"),
            "amount_in": "10000.00",
            "amount_out": "0.00",
            "transaction_content": order.qr_command["payment_content"],
        }
        self.assertEqual(row["transaction_content"], order.code.replace("_", ""))
        response = Mock()
        response.json.return_value = {"status": 200, "transactions": [
            dict(row, id="442", transaction_content="unrelated"),
            dict(row, id="443", account_number="wrong"),
            dict(row, id="444", amount_out="10000.00"),
        ]}
        with patch("myapp.station_payment.requests.get", return_value=response) as request:
            poll_transfers(timezone.now())
            self.assertEqual(StationTransfer.objects.count(), 0)
            response.json.return_value["transactions"].append(row)
            poll_transfers(timezone.now())
            poll_transfers(timezone.now())
            self.assertEqual(request.call_args.kwargs["params"]["account_number"], row["account_number"])
        transfer = StationTransfer.objects.get()
        self.assertEqual((transfer.transaction_id, transfer.result), (445, "ACCEPTED"))
        self.assertEqual(self.order().session.status, "assigned")
        self.assertEqual(self.client.post(reverse("myapp:sepay_webhook"), {},
                                         HTTP_AUTHORIZATION="Apikey ").status_code, 404)

    @override_settings(SEPAY_WEBHOOK_API_KEY="", SEPAY_API_TOKEN="fixture-api-token")
    def test_polling_retries_rounded_bank_time_for_same_order(self):
        self.state("alias-1", 1)
        self.click_pay()
        order = self.order()
        issued = (timezone.now() - timedelta(minutes=1)).replace(second=17, microsecond=0)
        order.expires_at = issued + timedelta(minutes=10)
        order.save(update_fields=["expires_at"])
        self.state("alias-1", 2, "QR_DISPLAYED", order.session_code)
        receipt = StationTransfer.objects.create(
            transaction_id=992, order=order, amount_vnd=10000, result="INVALID_BANK_TIME",
        )
        response = Mock()
        response.json.return_value = {"status": 200, "transactions": [{
            "id": "992", "account_number": "999999999999", "amount_in": "10000.00", "amount_out": "0.00",
            "transaction_date": issued.astimezone(VIETNAM).strftime("%Y-%m-%d %H:%M:00"),
            "transaction_content": order.qr_command["payment_content"],
        }]}
        with patch("myapp.station_payment.requests.get", return_value=response) as request:
            poll_transfers(timezone.now())
        self.assertEqual(request.call_args.kwargs["params"]["transaction_date_min"],
                         issued.astimezone(VIETNAM).strftime("%Y-%m-%d %H:%M:00"))
        receipt.refresh_from_db()
        self.assertEqual(receipt.result, "ACCEPTED")
        self.assertEqual(self.order().session.status, "assigned")

    def test_compact_bank_memo_matches_an_existing_underscored_order(self):
        self.state("alias-1", 1)
        self.click_pay()
        order = self.order()
        order.qr_command["payment_content"] = order.code
        order.save(update_fields=["qr_command"])
        self.state("alias-1", 2, "QR_DISPLAYED", order.session_code)
        compact = order.code.replace("_", "")
        self.transfer(order, 654, content=f"IB X{compact}")
        self.assertEqual(StationTransfer.objects.get(transaction_id=654).result, "UNMATCHED")
        self.transfer(order, 655, content=f"IB {compact}")
        self.assertEqual(StationTransfer.objects.get(transaction_id=655).result, "ACCEPTED")
        self.assertIsNotNone(self.order().session_id)

    @override_settings(STATION_PAYMENT_MODE="demo", SEPAY_WEBHOOK_API_KEY="")
    def test_demo_sends_a_scannable_non_payable_qr(self):
        pump(self.mqtt, auto_issue=True, send_bindings=True)
        published = dict((call.args[0], json.loads(call.args[1])) for call in self.mqtt.publish.call_args_list)
        self.assertEqual(set(published), {f"{wire.PREFIX}/{alias}/station" for alias in ROUTES.values()})
        binding = published[f"{wire.PREFIX}/alias-1/station"]
        self.assertEqual(binding["assigned"], 1)
        self.confirm_binding(binding)
        port = ChargerPort.objects.get(device__device_id="alias-1")
        self.assertEqual(port.payment_state["binding_confirmed_until"], binding["expires_at"])
        self.assertEqual(PaymentOrder.objects.count(), 0)
        self.state("alias-1", 1, confirm=False)
        self.mqtt.reset_mock()
        pump(self.mqtt, auto_issue=True)
        order = self.order()
        topic, payload = self.mqtt.publish.call_args.args
        self.assertTrue(topic.endswith("/qr"))
        self.assertEqual(json.loads(payload), order.qr_command)
        self.assertIsNone(self.checkout("ESP_0001").context["selected"]["qr"])

        self.state("alias-1", 2, "QR_DISPLAYED", order.session_code)
        selected = self.checkout("ESP_0001").context["selected"]
        self.assertTrue(selected["demo"])
        self.assertFalse(selected["can_pay"])
        self.assertEqual(zxingcpp.read_barcode(
            Image.open(io.BytesIO(base64.b64decode(selected["qr"]))),
        ).text, f"SMARTCHARGE DEMO - KHONG THANH TOAN - {order.code}")
        self.assertIsNone(order.session_id)
        self.assertEqual(self.client.post(reverse("myapp:sepay_webhook")).status_code, 404)
        with self.settings(STATION_PAYMENT_MODE="live", SEPAY_WEBHOOK_API_KEY="mock-webhook"):
            self.assertEqual(self.transfer(order, 991).status_code, 200)
            order.refresh_from_db()
            self.assertIsNone(order.session_id)
            self.assertEqual(StationTransfer.objects.get(transaction_id=991).result, "UNMATCHED")



class PaymentWireTests(SimpleTestCase):
    def test_documented_hmac_vectors(self):
        protocol = Path(__file__).resolve().parents[2] / "MQTT_PAYMENT_PROTOCOL.md"
        vectors = json.loads(protocol.read_text(encoding="utf-8").split("```json\n", 1)[1].split("```", 1)[0])
        for vector in vectors:
            with self.subTest(kind=vector["kind"]):
                kind, data = vector["kind"], vector["payload"]
                self.assertEqual(wire.canonical(kind, data).decode("ascii"), vector["canonical"])
                self.assertEqual(wire.signature(bytes.fromhex(KEY), kind, data), data["signature"])
