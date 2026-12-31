import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

APP_PATH = pathlib.Path(__file__).resolve().parents[1] / "lifepo4wered_pi" / "app"
sys.path.insert(0, str(APP_PATH))

import lifepo4wered_settings as settings  # noqa: E402


class SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.snapshot = pathlib.Path(directory.name) / "snapshot.json"
        self.baseline = pathlib.Path(directory.name) / "import.json"
        self.options = {
            "mqtt_password": "!secret broker_password",
            "pi_boot_timeout_seconds": -1,
            "pi_shutdown_timeout_seconds": -1,
            "auto_boot_mode": "unchanged",
            "persist_to_flash": True,
            "reload_ups_settings": False,
        }
        self.board = {"PI_BOOT_TO": 60, "PI_SHDN_TO": 90, "AUTO_BOOT": 4, "WAKE_TIME": 10}
        self.reads = 0
        self.writes = []
        self.reject_save = False
        self.enterContext(patch.object(settings, "cli", self.cli))
        self.enterContext(patch.object(settings, "urlopen", self.urlopen))
        self.enterContext(patch.dict(settings.os.environ, SUPERVISOR_TOKEN="test-token"))

    def cli(self, operation, register=None, value=None):
        if operation == "set":
            self.writes.append((register, value))
            self.board[register] = int(value, 0)
            return ""

        if register:
            return str(self.board[register])

        self.reads += 1
        return "\n".join(f"{key} = {number}" for key, number in self.board.items())

    def urlopen(self, request, timeout):
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        data = {}
        if request.get_method() == "GET":
            self.assertEqual(request.full_url, "http://supervisor/addons/self/info")
            data = {"options": self.options}
        else:
            self.assertEqual(request.full_url, "http://supervisor/addons/self/options")
            if self.reject_save:
                raise OSError("save failed")
            self.options = json.loads(request.data)["options"]

        return io.BytesIO(json.dumps({"result": "ok", "data": data}).encode())

    def start(self):
        settings.apply_settings(self.options.copy(), self.snapshot, self.baseline)

    def test_first_start_update_and_reinstall_preserve_readings_without_replaying_them(self):
        self.start()
        self.assertEqual(self.options["pi_boot_timeout_seconds"], 60)
        self.assertEqual(self.options["pi_shutdown_timeout_seconds"], 90)
        self.assertEqual(self.options["auto_boot_mode"], "vin_smart")
        self.assertEqual(self.options["wake_time_minutes"], 10)
        self.assertEqual(self.options["mqtt_password"], "!secret broker_password")
        self.assertNotIn("broker_password", self.snapshot.read_text())

        self.board["WAKE_TIME"] = 0
        self.start()
        self.baseline.unlink()
        self.options = {"persist_to_flash": True}
        self.start()

        self.assertEqual(self.options["wake_time_minutes"], 10)
        self.assertEqual(self.reads, 1)
        self.assertEqual(self.writes, [])

    def test_explicit_zero_off_and_timeouts_survive_initial_import(self):
        self.options.update(pi_shutdown_timeout_seconds=120, auto_boot_mode="off", wake_time_minutes=0)
        self.start()
        self.assertEqual(self.options["pi_shutdown_timeout_seconds"], 120)
        self.assertEqual(
            self.writes,
            [("PI_SHDN_TO", "120"), ("AUTO_BOOT", "0"), ("WAKE_TIME", "0"), ("CFG_WRITE", "0x46")],
        )

    def test_reload_overrides_manual_settings_without_flash_or_timer_writes(self):
        self.start()
        self.options.update(pi_boot_timeout_seconds=150, reload_ups_settings=True)
        self.board.update(PI_BOOT_TO=30, AUTO_BOOT=0, PI_SHDN_TO=2550, WAKE_TIME=65535)
        self.start()
        self.start()

        self.assertFalse(self.options["reload_ups_settings"])
        self.assertEqual(self.options["pi_boot_timeout_seconds"], 30)
        self.assertEqual(self.options["auto_boot_mode"], "off")
        self.assertEqual(self.options["pi_shutdown_timeout_seconds"], 2550)
        self.assertEqual(self.options["wake_time_minutes"], 65535)
        self.assertEqual(self.reads, 2)
        self.assertEqual(self.writes, [])

    def test_manual_edits_can_return_to_the_original_reading(self):
        self.start()
        for value in (180, 90, -1):
            self.options["pi_shutdown_timeout_seconds"] = value
            self.start()

        self.assertEqual(
            self.writes,
            [("PI_SHDN_TO", "180"), ("CFG_WRITE", "0x46"), ("PI_SHDN_TO", "90"), ("CFG_WRITE", "0x46")],
        )

    def test_failed_initial_save_reuses_complete_reading(self):
        self.reject_save = True
        with self.assertRaises(OSError):
            self.start()
        self.assertFalse(self.baseline.exists())

        self.reject_save = False
        self.start()
        self.assertEqual(self.reads, 1)
        self.assertEqual(self.options["auto_boot_mode"], "vin_smart")
        self.assertEqual(self.writes, [])

    def test_bad_read_never_replaces_settings_or_writes_old_values(self):
        self.start()
        original = self.snapshot.read_bytes()
        self.options.update(reload_ups_settings=True, wake_time_minutes=15)
        for value in (-2, 7):
            self.board["AUTO_BOOT"] = value
            with self.assertRaises(ValueError):
                self.start()

        self.assertTrue(self.options["reload_ups_settings"])
        self.assertEqual(self.options["wake_time_minutes"], 15)
        self.assertEqual(self.snapshot.read_bytes(), original)
        self.assertEqual(self.writes, [])
