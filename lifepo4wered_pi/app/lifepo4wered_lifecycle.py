#!/usr/bin/env python3
"""Coordinate safe LiFePO4wered daemon shutdowns with HA OS host actions."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.request import Request, urlopen


HOST_ACTIONS = frozenset(("shutdown", "reboot"))
BUTTON_DEFINITIONS = {
    "shutdown": {"key": "safe_host_shutdown", "name": "Safe Host Shutdown", "icon": "mdi:power"},
    "reboot": {"key": "safe_host_reboot", "name": "Safe Host Reboot", "icon": "mdi:restart"},
}
INVALID_SEGMENT_CHARS = re.compile(r"[^a-z0-9_]+")
PI_RUNNING_PATTERN = re.compile(r"\bPI_RUNNING\s*=\s*(-?(?:0x[0-9A-Fa-f]+|\d+))\b")


def sanitize_segment(value: str) -> str:
    """Return a valid stable MQTT discovery segment."""
    value = INVALID_SEGMENT_CHARS.sub("_", value.strip().lower().replace("-", "_"))
    return value.strip("_") or "lifepo4wered_pi"


def build_button_discovery_payload(
    *, action: str, command_topic: str, device_name: str, device_identifier: str
) -> dict[str, Any]:
    """Build MQTT discovery for one explicit safe host action button."""
    if action not in BUTTON_DEFINITIONS:
        raise ValueError(f"Unsupported button action: {action}")

    definition = BUTTON_DEFINITIONS[action]
    safe_identifier = sanitize_segment(device_identifier)
    return {
        "name": definition["name"],
        "unique_id": f"{safe_identifier}_{definition['key']}",
        "command_topic": command_topic,
        "payload_press": "PRESS",
        "icon": definition["icon"],
        "device": {
            "name": device_name,
            "identifiers": [safe_identifier],
            "manufacturer": "xorbit",
            "model": "LiFePO4wered/Pi",
        },
    }


def read_pi_running(cli_path: str, runner: Any = subprocess.run) -> int:
    """Read the daemon-cleanup marker from the LiFePO4wered board."""
    completed = runner([cli_path, "get", "PI_RUNNING"], capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit code {completed.returncode}"
        raise RuntimeError(f"Unable to read PI_RUNNING: {detail}")

    match = PI_RUNNING_PATTERN.search(completed.stdout)
    if match is None:
        raise RuntimeError(f"Unexpected PI_RUNNING readback: {completed.stdout.strip()}")
    return int(match.group(1), 0)


def daemon_is_running(daemon_pid: int) -> bool:
    """Return whether the daemon process still exists."""
    try:
        os.kill(daemon_pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def terminate_daemon(daemon_pid: int) -> None:
    """Ask the vendor daemon to perform its normal PI_RUNNING cleanup."""
    try:
        os.kill(daemon_pid, signal.SIGTERM)
    except ProcessLookupError:
        return


def classify_host_action(message: dict[str, Any]) -> str | None:
    """Return the host action requested by a Home Assistant call_service event."""
    event = message.get("event", {})
    if event.get("event_type") != "call_service":
        return None

    data = event.get("data", {})
    if data.get("domain") != "hassio":
        return None

    return {
        "host_shutdown": "shutdown",
        "host_reboot": "reboot",
    }.get(data.get("service"))


async def authenticate_and_subscribe(websocket: Any, supervisor_token: str) -> None:
    """Authenticate to Core's WebSocket API and subscribe to service calls."""
    auth_required = json.loads(await websocket.recv())
    if auth_required.get("type") != "auth_required":
        raise RuntimeError(f"Expected auth_required from Home Assistant Core, got {auth_required.get('type')!r}")

    await websocket.send(json.dumps({"type": "auth", "access_token": supervisor_token}))
    auth_result = json.loads(await websocket.recv())
    if auth_result.get("type") != "auth_ok":
        raise RuntimeError(f"Home Assistant Core authentication failed: {auth_result.get('message', 'unknown error')}")

    await websocket.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "call_service"}))
    subscription_result = json.loads(await websocket.recv())
    if (
        subscription_result.get("type") != "result"
        or subscription_result.get("id") != 1
        or not subscription_result.get("success")
    ):
        raise RuntimeError(f"Unable to subscribe to Home Assistant Core events: {subscription_result}")


def request_supervisor_host_action(action: str, supervisor_token: str, opener: Any = urlopen) -> None:
    """Request a verified HA OS host action through Supervisor's add-on API."""
    if action not in HOST_ACTIONS:
        raise ValueError(f"Unsupported host action: {action}")

    request = Request(
        f"http://supervisor/host/{action}",
        data=b"{}",
        headers={
            "Authorization": f"Bearer {supervisor_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with opener(request, timeout=10) as response:
        status = response.getcode()
    if not 200 <= status < 300:
        raise RuntimeError(f"Supervisor host {action} request failed with HTTP {status}")


def build_button_command_topics(topic_prefix: str, device_identifier: str) -> dict[str, str]:
    """Return the live MQTT command topic for each safe host action."""
    topic_root = topic_prefix.strip("/") or "lifepo4wered"
    safe_identifier = sanitize_segment(device_identifier)
    return {
        action: f"{topic_root}/{safe_identifier}/{definition['key']}/command"
        for action, definition in BUTTON_DEFINITIONS.items()
    }


def publish_button_discovery(
    mqtt_client: Any,
    discovery_prefix: str,
    command_topics: dict[str, str],
    device_name: str,
    device_identifier: str,
) -> None:
    """Publish retained MQTT discovery config for both explicit safe actions."""
    discovery_root = discovery_prefix.strip("/") or "homeassistant"
    safe_identifier = sanitize_segment(device_identifier)
    for action, definition in BUTTON_DEFINITIONS.items():
        payload = build_button_discovery_payload(
            action=action,
            command_topic=command_topics[action],
            device_name=device_name,
            device_identifier=safe_identifier,
        )
        payload["retain"] = False
        discovery_topic = f"{discovery_root}/button/{safe_identifier}_{definition['key']}/config"
        mqtt_client.publish(discovery_topic, json.dumps(payload, separators=(",", ":")), retain=True)


class LifecycleController:
    """Serialize verified daemon shutdowns before a host power action."""

    def __init__(
        self,
        *,
        daemon_pid: int,
        terminate_daemon: Any,
        daemon_is_running: Any,
        read_pi_running: Any,
        request_host_action: Any,
        request_addon_restart: Any = lambda: None,
        command_topics: dict[str, str] | None = None,
        transition_timeout_seconds: float = 20,
    ) -> None:
        self.daemon_pid = daemon_pid
        self._terminate_daemon = terminate_daemon
        self._daemon_is_running = daemon_is_running
        self._read_pi_running = read_pi_running
        self._request_host_action = request_host_action
        self._request_addon_restart = request_addon_restart
        self._command_topics = command_topics or {}
        self._transition_timeout_seconds = transition_timeout_seconds
        self._daemon_stop_requested = False
        self._daemon_transition_verified = False
        self._completed_action: str | None = None
        self._host_request_attempted = False
        self._unrequested_exit_state: str | None = None
        self._transition_lock = threading.Lock()

    def _gracefully_stop_daemon(self) -> bool:
        if self._daemon_transition_verified:
            return True

        if not self._daemon_stop_requested:
            self._daemon_stop_requested = True
            self._terminate_daemon()

        deadline = time.monotonic() + self._transition_timeout_seconds
        while self._daemon_is_running():
            if time.monotonic() >= deadline:
                logging.error("LiFePO4wered daemon did not exit after SIGTERM")
                return False
            time.sleep(0.1)

        try:
            pi_running = self._read_pi_running()
        except Exception as error:
            logging.error("Unable to verify PI_RUNNING after daemon exit: %s", error)
            return False

        if pi_running != 0:
            logging.error("Refusing host action because PI_RUNNING readback is %r, expected 0", pi_running)
            return False

        self._daemon_transition_verified = True
        return True

    def handle_safe_action(self, action: str) -> bool:
        """Process an MQTT safe-action request exactly once per controller run."""
        with self._transition_lock:
            return self._handle_safe_action(action)

    def _handle_safe_action(self, action: str) -> bool:
        if action not in HOST_ACTIONS:
            logging.warning("Ignoring unknown safe host action: %s", action)
            return False

        if self._completed_action is not None:
            return action == self._completed_action

        if not self._gracefully_stop_daemon():
            return False

        if self._host_request_attempted:
            return False
        self._host_request_attempted = True
        try:
            self._request_host_action(action)
        except Exception as error:
            logging.error("Supervisor host %s request failed: %s", action, error)
            self._host_request_attempted = False
            self._request_addon_restart()
            return False

        self._completed_action = action
        return True

    def handle_native_action(self, action: str) -> bool:
        """Handle an already-requested HA OS host action without repeating it."""
        with self._transition_lock:
            return self._handle_native_action(action)

    def _handle_native_action(self, action: str) -> bool:
        if action not in HOST_ACTIONS:
            logging.warning("Ignoring unknown native host action: %s", action)
            return False

        if self._completed_action is not None:
            return action == self._completed_action

        if not self._gracefully_stop_daemon():
            return False

        self._completed_action = action
        return True

    def handle_mqtt_command(self, topic: str, payload: bytes, retained: bool) -> bool:
        """Accept only live MQTT button presses on known safe-action topics."""
        if retained:
            logging.warning("Ignoring retained lifecycle command on %s", topic)
            return False

        try:
            command = payload.decode("utf-8")
        except UnicodeDecodeError:
            logging.warning("Ignoring non-text lifecycle command on %s", topic)
            return False
        if command != "PRESS":
            logging.warning("Ignoring invalid lifecycle command on %s", topic)
            return False

        for action, command_topic in self._command_topics.items():
            if topic == command_topic:
                return self.handle_safe_action(action)

        logging.warning("Ignoring lifecycle command on unknown topic %s", topic)
        return False

    def check_for_unrequested_daemon_exit(self) -> str | None:
        """Classify a daemon exit that this controller did not initiate."""
        if self._daemon_stop_requested or self._daemon_is_running():
            return None
        if self._unrequested_exit_state is not None:
            return self._unrequested_exit_state

        try:
            pi_running = self._read_pi_running()
        except Exception as error:
            logging.error("LiFePO4wered daemon exited and PI_RUNNING could not be read: %s", error)
            self._unrequested_exit_state = "daemon_failure"
            return self._unrequested_exit_state

        if pi_running == 0:
            self._unrequested_exit_state = "ups_requested_shutdown"
            logging.warning("LiFePO4wered daemon exited with PI_RUNNING=0; UPS-requested shutdown recorded")
        else:
            self._unrequested_exit_state = "daemon_failure"
            logging.error("LiFePO4wered daemon exited unexpectedly with PI_RUNNING=%r", pi_running)
        return self._unrequested_exit_state


async def observe_core_events(controller: LifecycleController, supervisor_token: str, stop_event: threading.Event) -> None:
    """Watch Core service calls and classify only explicit HA OS host actions."""
    try:
        import websockets
    except ImportError as error:  # pragma: no cover - covered by image package contract.
        logging.error("Unable to import websocket client dependency: %s", error)
        return

    while not stop_event.is_set():
        try:
            async with websockets.connect("ws://supervisor/core/websocket", open_timeout=10) as websocket:
                await authenticate_and_subscribe(websocket, supervisor_token)
                logging.info("Subscribed to Home Assistant Core host-action events")
                while not stop_event.is_set():
                    try:
                        message = json.loads(await asyncio.wait_for(websocket.recv(), timeout=1))
                    except TimeoutError:
                        continue
                    except json.JSONDecodeError as error:
                        logging.warning("Ignoring invalid Home Assistant Core event payload: %s", error)
                        continue

                    action = classify_host_action(message)
                    if action is not None:
                        logging.info("Observed native HA OS host %s request", action)
                        await asyncio.to_thread(controller.handle_native_action, action)
        except Exception as error:  # pragma: no cover - depends on Supervisor/Core availability.
            if not stop_event.is_set():
                logging.warning("Home Assistant Core lifecycle observer disconnected: %s", error)

        for _ in range(5):
            if stop_event.is_set():
                return
            await asyncio.sleep(1)


async def monitor_daemon(controller: LifecycleController, stop_event: threading.Event) -> None:
    """Record daemon exits not requested by a recognized safe transition."""
    while not stop_event.is_set():
        await asyncio.to_thread(controller.check_for_unrequested_daemon_exit)
        await asyncio.sleep(1)


async def run_controller(controller: LifecycleController, supervisor_token: str, stop_event: threading.Event) -> None:
    """Run Core observation and daemon monitoring until the add-on stops us."""
    tasks = [
        asyncio.create_task(observe_core_events(controller, supervisor_token, stop_event)),
        asyncio.create_task(monitor_daemon(controller, stop_event)),
    ]
    try:
        while not stop_event.is_set():
            await asyncio.sleep(0.2)
    finally:
        for task in tasks:
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*tasks)


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse lifecycle-controller options supplied by the add-on launcher."""
    parser = argparse.ArgumentParser(description="Safely coordinate LiFePO4wered host lifecycle actions")
    parser.add_argument("--daemon-pid", required=True, type=int)
    parser.add_argument("--cli-path", default="/usr/local/bin/lifepo4wered-cli")
    parser.add_argument("--mqtt-host", required=True)
    parser.add_argument("--mqtt-port", required=True, type=int)
    parser.add_argument("--mqtt-username", default="")
    parser.add_argument("--mqtt-password", default="")
    parser.add_argument("--mqtt-tls", action="store_true")
    parser.add_argument("--discovery-prefix", default="homeassistant")
    parser.add_argument("--topic-prefix", default="lifepo4wered")
    parser.add_argument("--device-name", default="LiFePO4wered Pi")
    parser.add_argument("--device-identifier", default="lifepo4wered_pi")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args(argv)


def configure_mqtt_client(args: argparse.Namespace, controller: LifecycleController, command_topics: dict[str, str]) -> Any:
    """Connect the controller to MQTT and register the two safe-action buttons."""
    try:
        import paho.mqtt.client as mqtt
    except ImportError as error:  # pragma: no cover - covered by existing image dependency.
        raise RuntimeError(f"Unable to import paho-mqtt: {error}") from error

    safe_identifier = sanitize_segment(args.device_identifier)
    mqtt_client = mqtt.Client(client_id=f"{safe_identifier}_lifecycle", protocol=mqtt.MQTTv311)
    if args.mqtt_username:
        mqtt_client.username_pw_set(args.mqtt_username, args.mqtt_password or None)
    if args.mqtt_tls:
        mqtt_client.tls_set()

    def on_message(_client: Any, _userdata: Any, message: Any) -> None:
        if controller.handle_mqtt_command(message.topic, message.payload, bool(message.retain)):
            logging.info("Accepted safe lifecycle command on %s", message.topic)

    def on_connect(client: Any, _userdata: Any, _flags: Any, result_code: int) -> None:
        if result_code == 0:
            for command_topic in command_topics.values():
                client.subscribe(command_topic)

    mqtt_client.on_connect = on_connect
    mqtt_client.on_message = on_message
    mqtt_client.connect(args.mqtt_host, args.mqtt_port, keepalive=60)
    mqtt_client.loop_start()
    publish_button_discovery(
        mqtt_client,
        args.discovery_prefix,
        command_topics,
        args.device_name,
        args.device_identifier,
    )
    return mqtt_client


def main(argv: list[str] | None = None) -> int:
    """Start the add-on-owned lifecycle controller."""
    args = parse_args(argv if argv is not None else sys.argv[1:])
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    supervisor_token = os.getenv("SUPERVISOR_TOKEN", "")
    if not supervisor_token:
        logging.error("SUPERVISOR_TOKEN is required for safe HA OS lifecycle actions")
        return 2

    command_topics = build_button_command_topics(args.topic_prefix, args.device_identifier)
    stop_event = threading.Event()
    restart_requested = threading.Event()

    def request_addon_restart() -> None:
        restart_requested.set()
        stop_event.set()

    controller = LifecycleController(
        daemon_pid=args.daemon_pid,
        terminate_daemon=lambda: terminate_daemon(args.daemon_pid),
        daemon_is_running=lambda: daemon_is_running(args.daemon_pid),
        read_pi_running=lambda: read_pi_running(args.cli_path),
        request_host_action=lambda action: request_supervisor_host_action(action, supervisor_token),
        request_addon_restart=request_addon_restart,
        command_topics=command_topics,
    )

    def request_stop(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    mqtt_client = None
    try:
        mqtt_client = configure_mqtt_client(args, controller, command_topics)
        asyncio.run(run_controller(controller, supervisor_token, stop_event))
    except Exception as error:  # pragma: no cover - integration path.
        logging.error("Lifecycle controller stopped: %s", error)
        return 1
    finally:
        if mqtt_client is not None:
            mqtt_client.loop_stop()
            mqtt_client.disconnect()

    return 1 if restart_requested.is_set() else 0


if __name__ == "__main__":
    raise SystemExit(main())
