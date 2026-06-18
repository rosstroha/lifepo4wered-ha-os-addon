#!/usr/bin/env python3
"""Bridge LiFePO4wered-Pi CLI output to MQTT discovery/state topics."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from typing import Any

CLI_LINE_PATTERN = re.compile(r"^\s*([A-Z0-9_]+)\s*=\s*([-+]?0x[0-9A-Fa-f]+|[-+]?\d+)\s*$")
INVALID_SEGMENT_CHARS = re.compile(r"[^a-z0-9_]+")

KNOWN_VARIABLE_METADATA: dict[str, dict[str, Any]] = {
    "vbat": {"unit_of_measurement": "mV", "device_class": "voltage", "state_class": "measurement"},
    "vout": {"unit_of_measurement": "mV", "device_class": "voltage", "state_class": "measurement"},
    "vin": {"unit_of_measurement": "mV", "device_class": "voltage", "state_class": "measurement"},
    "iout": {"unit_of_measurement": "mA", "device_class": "current", "state_class": "measurement"},
    "vbat_min": {"unit_of_measurement": "mV", "device_class": "voltage", "state_class": "measurement"},
    "vbat_shdn": {"unit_of_measurement": "mV", "device_class": "voltage", "state_class": "measurement"},
    "vbat_boot": {"unit_of_measurement": "mV", "device_class": "voltage", "state_class": "measurement"},
    "vout_max": {"unit_of_measurement": "mV", "device_class": "voltage", "state_class": "measurement"},
    "vin_threshold": {"unit_of_measurement": "mV", "device_class": "voltage", "state_class": "measurement"},
    "iout_shdn_threshold": {
        "unit_of_measurement": "mA",
        "device_class": "current",
        "state_class": "measurement",
    },
}

DIAGNOSTIC_VARIABLES = {
    "i2c_reg_ver",
    "i2c_address",
    "pi_running",
    "touch_state",
    "led_state",
}

SHUTDOWN = False


def parse_cli_dump(output: str) -> dict[str, int]:
    """Parse `lifepo4wered-cli get` output into a lowercase-key dictionary."""
    parsed: dict[str, int] = {}
    for line in output.splitlines():
        match = CLI_LINE_PATTERN.match(line)
        if not match:
            continue
        key, value = match.groups()
        parsed[key.lower()] = int(value, 0)
    return parsed


def select_values(values: Mapping[str, int], include_variables: Sequence[str]) -> dict[str, int]:
    """Optionally filter values to only include configured variables."""
    if not include_variables:
        return dict(values)
    wanted = {name.strip().lower() for name in include_variables if name.strip()}
    if not wanted:
        return dict(values)
    return {key: values[key] for key in values if key in wanted}


def variable_label(variable_name: str) -> str:
    return variable_name.replace("_", " ").title()


def sanitize_segment(value: str) -> str:
    value = value.strip().lower().replace("-", "_")
    value = INVALID_SEGMENT_CHARS.sub("_", value)
    value = value.strip("_")
    return value or "lifepo4wered_pi"


def build_discovery_payload(
    variable_name: str,
    state_topic: str,
    availability_topic: str,
    unique_prefix: str,
    device_name: str,
    device_identifier: str,
) -> dict[str, Any]:
    """Create Home Assistant MQTT discovery payload for one sensor variable."""
    safe_unique_prefix = sanitize_segment(unique_prefix)
    payload: dict[str, Any] = {
        "name": variable_label(variable_name),
        "unique_id": f"{safe_unique_prefix}_{variable_name}",
        "state_topic": state_topic,
        "availability_topic": availability_topic,
        "payload_available": "online",
        "payload_not_available": "offline",
        "value_template": "{{ value_json." + variable_name + " }}",
        "device": {
            "name": device_name,
            "identifiers": [sanitize_segment(device_identifier)],
            "manufacturer": "xorbit",
            "model": "LiFePO4wered/Pi",
        },
    }

    payload.update(KNOWN_VARIABLE_METADATA.get(variable_name, {}))

    if variable_name in DIAGNOSTIC_VARIABLES:
        payload["entity_category"] = "diagnostic"

    return payload


def build_discovery_topic(discovery_prefix: str, unique_prefix: str, variable_name: str) -> str:
    safe_discovery_prefix = discovery_prefix.strip("/") or "homeassistant"
    object_id = f"{sanitize_segment(unique_prefix)}_{sanitize_segment(variable_name)}"
    return f"{safe_discovery_prefix}/sensor/{object_id}/config"


def run_cli_get(cli_path: str) -> dict[str, int]:
    completed = subprocess.run([cli_path, "get"], capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        stderr = completed.stderr.strip()
        stdout = completed.stdout.strip()
        detail = stderr or stdout or f"exit code {completed.returncode}"
        raise RuntimeError(f"lifepo4wered-cli get failed: {detail}")

    values = parse_cli_dump(completed.stdout)
    if not values:
        raise RuntimeError("lifepo4wered-cli get returned no parseable values")

    return values


def parse_include_variables(value: str) -> list[str]:
    return [item.strip().lower() for item in value.split(",") if item.strip()]


def publish_discovery(
    mqtt_client: Any,
    variables: Sequence[str],
    discovery_prefix: str,
    state_topic: str,
    availability_topic: str,
    unique_prefix: str,
    device_name: str,
    device_identifier: str,
) -> None:
    for variable_name in variables:
        topic = build_discovery_topic(discovery_prefix, unique_prefix, variable_name)
        payload = build_discovery_payload(
            variable_name=variable_name,
            state_topic=state_topic,
            availability_topic=availability_topic,
            unique_prefix=unique_prefix,
            device_name=device_name,
            device_identifier=device_identifier,
        )
        mqtt_client.publish(topic, json.dumps(payload, separators=(",", ":")), retain=True)


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Publish LiFePO4wered-Pi telemetry to MQTT")
    parser.add_argument("--cli-path", default=os.getenv("LIFEPO4WERED_CLI_PATH", "/usr/local/bin/lifepo4wered-cli"))
    parser.add_argument("--mqtt-host", default=os.getenv("MQTT_HOST", ""))
    parser.add_argument("--mqtt-port", type=int, default=int(os.getenv("MQTT_PORT", "1883")))
    parser.add_argument("--mqtt-username", default=os.getenv("MQTT_USERNAME", ""))
    parser.add_argument("--mqtt-password", default=os.getenv("MQTT_PASSWORD", ""))
    parser.add_argument("--mqtt-tls", action="store_true", default=os.getenv("MQTT_TLS", "false").lower() == "true")
    parser.add_argument("--poll-interval", type=int, default=int(os.getenv("POLL_INTERVAL_SECONDS", "30")))
    parser.add_argument("--discovery-prefix", default=os.getenv("MQTT_DISCOVERY_PREFIX", "homeassistant"))
    parser.add_argument("--topic-prefix", default=os.getenv("MQTT_TOPIC_PREFIX", "lifepo4wered"))
    parser.add_argument("--device-name", default=os.getenv("DEVICE_NAME", "LiFePO4wered Pi"))
    parser.add_argument("--device-identifier", default=os.getenv("DEVICE_IDENTIFIER", "lifepo4wered_pi"))
    parser.add_argument("--include-variables", default=os.getenv("INCLUDE_VARIABLES", ""))
    parser.add_argument("--log-level", default=os.getenv("LOG_LEVEL", "INFO"))
    return parser.parse_args(argv)


def register_signal_handlers() -> None:
    def _request_shutdown(_signum: int, _frame: Any) -> None:
        global SHUTDOWN
        SHUTDOWN = True

    signal.signal(signal.SIGTERM, _request_shutdown)
    signal.signal(signal.SIGINT, _request_shutdown)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    if not args.mqtt_host:
        logging.error("MQTT host is required")
        return 2

    if args.poll_interval < 5:
        logging.error("poll interval must be >= 5 seconds")
        return 2

    include_variables = parse_include_variables(args.include_variables)

    safe_device_id = sanitize_segment(args.device_identifier)
    state_topic = f"{args.topic_prefix.strip('/')}/{safe_device_id}/state"
    availability_topic = f"{args.topic_prefix.strip('/')}/{safe_device_id}/availability"

    try:
        import paho.mqtt.client as mqtt
    except Exception as error:  # pragma: no cover - only hit if runtime dependency is missing.
        logging.error("Unable to import paho-mqtt: %s", error)
        return 3

    mqtt_client = mqtt.Client(client_id=f"{safe_device_id}_bridge", protocol=mqtt.MQTTv311)
    if args.mqtt_username:
        mqtt_client.username_pw_set(args.mqtt_username, args.mqtt_password or None)
    if args.mqtt_tls:
        mqtt_client.tls_set()

    mqtt_client.will_set(availability_topic, payload="offline", qos=0, retain=True)
    mqtt_client.connect(args.mqtt_host, args.mqtt_port, keepalive=60)
    mqtt_client.loop_start()
    mqtt_client.publish(availability_topic, payload="online", retain=True)

    register_signal_handlers()

    discovered_variables: tuple[str, ...] = ()

    try:
        while not SHUTDOWN:
            try:
                values = run_cli_get(args.cli_path)
                selected = select_values(values, include_variables)
                if not selected:
                    logging.warning("No values selected for publishing")
                else:
                    variable_names = tuple(sorted(selected))
                    if variable_names != discovered_variables:
                        publish_discovery(
                            mqtt_client=mqtt_client,
                            variables=variable_names,
                            discovery_prefix=args.discovery_prefix,
                            state_topic=state_topic,
                            availability_topic=availability_topic,
                            unique_prefix=safe_device_id,
                            device_name=args.device_name,
                            device_identifier=safe_device_id,
                        )
                        discovered_variables = variable_names
                        logging.info("Published discovery for %d variables", len(variable_names))

                    payload = dict(sorted(selected.items()))
                    payload["timestamp"] = int(time.time())
                    mqtt_client.publish(state_topic, json.dumps(payload, separators=(",", ":")), retain=True)
                    logging.debug("Published state payload: %s", payload)
            except Exception as error:  # pragma: no cover - integration path
                logging.error("Polling/publish iteration failed: %s", error)

            for _ in range(args.poll_interval):
                if SHUTDOWN:
                    break
                time.sleep(1)
    finally:
        mqtt_client.publish(availability_topic, payload="offline", retain=True)
        mqtt_client.loop_stop()
        mqtt_client.disconnect()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
