import pathlib
import sys
import unittest

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "app"
sys.path.insert(0, str(APP_PATH))

import lifepo4wered_bridge  # noqa: E402


class ParseCliDumpTests(unittest.TestCase):
    def test_parse_cli_dump_supports_decimal_and_hex(self) -> None:
        dump = """
VBAT = 3312
VOUT = 0x0CE4
IOUT = -14
ignore this line
"""

        parsed = lifepo4wered_bridge.parse_cli_dump(dump)

        self.assertEqual(parsed["vbat"], 3312)
        self.assertEqual(parsed["vout"], 3300)
        self.assertEqual(parsed["iout"], -14)
        self.assertNotIn("ignore", parsed)


class SelectionTests(unittest.TestCase):
    def test_select_values_filters_when_include_variables_set(self) -> None:
        values = {"vbat": 3312, "vout": 5000, "pi_running": 1}

        selected = lifepo4wered_bridge.select_values(values, ["vbat", "pi_running"])

        self.assertEqual(selected, {"vbat": 3312, "pi_running": 1})


class DiscoveryPayloadTests(unittest.TestCase):
    def test_build_discovery_payload_sets_voltage_metadata(self) -> None:
        payload = lifepo4wered_bridge.build_discovery_payload(
            variable_name="vbat",
            state_topic="lifepo4wered/lifepo4wered_pi/state",
            availability_topic="lifepo4wered/lifepo4wered_pi/availability",
            unique_prefix="lifepo4wered_pi",
            device_name="LiFePO4wered Pi",
            device_identifier="lifepo4wered_pi",
        )

        self.assertEqual(payload["unit_of_measurement"], "mV")
        self.assertEqual(payload["device_class"], "voltage")
        self.assertEqual(payload["state_class"], "measurement")
        self.assertEqual(payload["value_template"], "{{ value_json.vbat }}")
        self.assertEqual(payload["availability_topic"], "lifepo4wered/lifepo4wered_pi/availability")

    def test_build_discovery_payload_marks_diagnostic_variables(self) -> None:
        payload = lifepo4wered_bridge.build_discovery_payload(
            variable_name="i2c_reg_ver",
            state_topic="lifepo4wered/lifepo4wered_pi/state",
            availability_topic="lifepo4wered/lifepo4wered_pi/availability",
            unique_prefix="lifepo4wered_pi",
            device_name="LiFePO4wered Pi",
            device_identifier="lifepo4wered_pi",
        )

        self.assertEqual(payload["entity_category"], "diagnostic")


if __name__ == "__main__":
    unittest.main()
