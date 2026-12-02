"""Host tests for provisioning output and the single-application layout."""
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class ToolTests(unittest.TestCase):
    def test_partition_csv_preserves_nvs_and_phy(self):
        rows = [line.replace(" ", "").lower() for line in
                (ROOT / "partitions.csv").read_text().splitlines() if line and not line.startswith("#")]
        self.assertEqual(rows, ["nvs,data,nvs,0x9000,0x4000",
                                "phy_init,data,phy,0xf000,0x1000",
                                "factory,app,factory,0x10000,0x3f0000"])
        self.assertFalse(any("ota" in row for row in rows))

    @unittest.skipUnless(os.environ.get("IDF_PATH"), "Requires ESP-IDF NVS generator")
    def test_provisioning_generates_local_secrets_without_printing_them(self):
        with tempfile.TemporaryDirectory(prefix="sc-provision-") as directory:
            root = Path(directory)
            config = root / "config.json"
            config.write_text(json.dumps({"device": "ESP32_TEST", "ssid": "test-network",
                                          "password": "wifi-test-only", "setup_password": "legacy-only"}))
            output = root / "out"
            result = subprocess.run([sys.executable, str(ROOT / "tools/provision.py"),
                "--config", str(config), "--out", str(output)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((output / "nvs.bin").stat().st_size, 0x4000)
            secret = json.loads((output / "device-secret.json").read_text())
            self.assertEqual(secret["broker"], "mqtts://broker.hivemq.com:8883")
            self.assertRegex(secret["mqtt_alias"], r"^SC_TEST_[a-f0-9]{16}$")
            self.assertEqual(len(bytes.fromhex(secret["key_hex"])), 32)
            self.assertNotIn("setup_password", secret)
            self.assertNotIn("setup_pass", (output / "nvs.csv").read_text())
            terminal = result.stdout + result.stderr
            self.assertNotIn(secret["key_hex"], terminal)
            self.assertNotIn("legacy-only", terminal)
            self.assertNotIn(secret["password"], terminal)
            self.assertIn(f"MQTT_PUBLIC_TEST_DEVICE={secret['mqtt_alias']}", terminal)

    def test_flash_modes_preserve_or_replace_only_the_requested_region(self):
        with patch.object(sys, "path", [str(ROOT / "tools"), *sys.path]):
            flash = importlib.import_module("initial_flash")

        with tempfile.TemporaryDirectory(prefix="sc-flash-") as directory:
            root = Path(directory)
            build = root / "build-smartcharge"
            table = build / "partition_table/partition-table.bin"
            table.parent.mkdir(parents=True)
            table.write_bytes(b"table")
            nvs = root / "new-nvs.bin"
            nvs.write_bytes(bytes(flash.NVS_SIZE))
            layout_matches = True

            def run(command, **_):
                if "flash_id" in command:
                    return subprocess.CompletedProcess(command, 0, "Detected flash size: 4MB", "")
                if "read_flash" in command:
                    offset, size, path = command[-3:]
                    contents = (table.read_bytes() if layout_matches else b"other") if offset == "0x8000" else bytes(int(size, 0))
                    Path(path).write_bytes(contents)
                return subprocess.CompletedProcess(command, 0)

            cases = (
                ("quick", ["--quick"], ["0x10000"]),
                ("full", ["--backup", str(root / "full.bin")], ["0x1000", "0x8000", "0x10000"]),
                ("nvs", ["--nvs-only", "--nvs", str(nvs), "--backup", str(root / "old.bin")], ["0x9000"]),
                ("combined", ["--nvs", str(nvs), "--backup", str(root / "combined.bin")],
                 ["0x1000", "0x8000", "0x9000", "0x10000"]),
            )
            for name, flags, offsets in cases:
                with self.subTest(mode=name), patch.object(flash, "ROOT", root), patch.object(flash, "verify"), \
                        patch.object(flash.subprocess, "run", side_effect=run) as esptool, \
                        patch.object(sys, "argv", ["initial_flash.py", "--port", "COM3", *flags]):
                    flash.main()
                    command = esptool.call_args.args[0]
                    self.assertIn("write_flash", command)
                    self.assertEqual([arg for arg in command if arg.startswith("0x")], offsets)
            self.assertEqual((root / "old.bin").stat().st_size, flash.NVS_SIZE)
            self.assertEqual((root / "full.bin").stat().st_size, flash.FLASH_SIZE)

            layout_matches = False
            with patch.object(flash, "ROOT", root), patch.object(flash, "verify"), \
                    patch.object(flash.subprocess, "run", side_effect=run) as esptool, \
                    patch.object(sys, "argv", ["initial_flash.py", "--port", "COM3", "--quick"]):
                with self.assertRaisesRegex(SystemExit, "Partition layout differs"):
                    flash.main()
                self.assertFalse(any("write_flash" in call.args[0] for call in esptool.call_args_list))

    def test_public_topics_and_alias_are_persisted(self):
        network = (ROOT / "components/sc_core/sc_network.c").read_text()
        storage = (ROOT / "components/sc_core/sc_storage.c").read_text()
        self.assertIn('SC_PUBLIC_PREFIX "%s/"', network)
        self.assertIn('snprintf(ack_topic,sizeof(ack_topic),"%sack",mqtt_base)', network)
        self.assertIn('nvs_set_str(store,"mqtt_alias",sc_config.mqtt_alias)', storage)
        self.assertNotIn('SC_BASE "ack/', network)

    def test_ota_and_recovery_sources_removed(self):
        self.assertFalse((ROOT / "recovery/CMakeLists.txt").exists())
        sources = "\n".join(path.read_text(errors="ignore") for path in
                            (ROOT / "components/sc_core").glob("*.c"))
        self.assertNotIn("esp_ota_", sources)
        self.assertNotIn("START_OTA", sources)


if __name__ == "__main__":
    unittest.main()
