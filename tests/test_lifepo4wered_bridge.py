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
    def test_all_and_unset_publish_every_available_variable(self) -> None:
        values = {"vbat": 3312, "vout": 5000, "pi_running": 1}

        for option in ("all", ""):
            with self.subTest(option=option):
                included = lifepo4wered_bridge.parse_include_variables(option)
                self.assertEqual(lifepo4wered_bridge.select_values(values, included), values)

    def test_select_values_filters_when_include_variables_set(self) -> None:
        values = {"vbat": 3312, "vout": 5000, "pi_running": 1}

        included = lifepo4wered_bridge.parse_include_variables("vbat, pi_running")
        selected = lifepo4wered_bridge.select_values(values, included)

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


class DerivedStateTests(unittest.TestCase):
    def test_compute_derived_values_for_running_on_battery(self) -> None:
        derived = lifepo4wered_bridge.compute_derived_values({"pi_running": 1, "vin": 0, "vbat": 3250, "vbat_shdn": 3000})

        self.assertEqual(derived["ups_pi_running"], 1)
        self.assertEqual(derived["ups_external_power_present"], 0)
        self.assertEqual(derived["ups_battery_low"], 0)
        self.assertEqual(derived["ups_status"], "running_on_battery")

    def test_compute_derived_values_for_battery_low_condition(self) -> None:
        derived = lifepo4wered_bridge.compute_derived_values({"pi_running": 1, "vin": 0, "vbat": 2950, "vbat_shdn": 3000})

        self.assertEqual(derived["ups_battery_low"], 1)
        self.assertEqual(derived["ups_status"], "battery_low")

    def test_compute_derived_values_ignores_low_vin_noise(self) -> None:
        derived = lifepo4wered_bridge.compute_derived_values({"pi_running": 1, "vin": 300})

        self.assertEqual(derived["ups_external_power_present"], 0)
        self.assertEqual(derived["ups_status"], "running_on_battery")

    def test_compute_derived_values_uses_vin_threshold_for_external_power(self) -> None:
        derived = lifepo4wered_bridge.compute_derived_values({"pi_running": 1, "vin": 3000, "vin_threshold": 5000})

        self.assertEqual(derived["ups_external_power_present"], 0)
        self.assertEqual(derived["ups_status"], "running_on_battery")


class DerivedDiscoveryTests(unittest.TestCase):
    def test_build_derived_discovery_payload_binary_sensor(self) -> None:
        payload = lifepo4wered_bridge.build_derived_discovery_payload(
            key="ups_external_power_present",
            state_topic="lifepo4wered/lifepo4wered_pi/state",
            availability_topic="lifepo4wered/lifepo4wered_pi/availability",
            unique_prefix="lifepo4wered_pi",
            device_name="LiFePO4wered Pi",
            device_identifier="lifepo4wered_pi",
        )

        self.assertEqual(payload["name"], "External Power Present")
        self.assertEqual(payload["payload_on"], "1")
        self.assertEqual(payload["payload_off"], "0")
        self.assertEqual(payload["device_class"], "power")

    def test_iter_discovery_entities_includes_status_entities(self) -> None:
        entities = lifepo4wered_bridge.iter_discovery_entities(("vbat", "pi_running"))
        entity_keys = {(item["component"], item["key"]) for item in entities}

        self.assertIn(("sensor", "vbat"), entity_keys)
        self.assertIn(("binary_sensor", "ups_external_power_present"), entity_keys)
        self.assertIn(("binary_sensor", "ups_pi_running"), entity_keys)
        self.assertIn(("sensor", "ups_status"), entity_keys)


if __name__ == "__main__":
    unittest.main()
