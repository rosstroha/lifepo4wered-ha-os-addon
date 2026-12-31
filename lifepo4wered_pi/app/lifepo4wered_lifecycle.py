#!/usr/bin/env python3
"""Coordinate safe LiFePO4wered daemon shutdowns with HA OS host actions."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from lifepo4wered_host_state import SHUTDOWN_NOT_READY_MESSAGE
from lifepo4wered_transition import TransitionMarkerStore

SAFE_SHUTDOWN_KEY = "safe_host_shutdown"
SAFE_SHUTDOWN_NAME = "Safe Host Shutdown"
SAFE_SHUTDOWN_ICON = "mdi:power"
INVALID_SEGMENT_CHARS = re.compile(r"[^a-z0-9_]+")
PI_RUNNING_PATTERN = re.compile(
    r"\A[ \t\r\n\v\f]*(?:PI_RUNNING[ \t]*=[ \t]*)?"
    r"([+-]?(?:0[xX][0-9A-Fa-f]+|[0-9]+))[ \t\r\n\v\f]*\Z"
)
PI_RUNNING_READ_TIMEOUT_SECONDS = 2.0


def sanitize_segment(value: str) -> str:
    """Return a valid stable MQTT discovery segment."""
    value = INVALID_SEGMENT_CHARS.sub("_", value.strip().lower().replace("-", "_"))
    return value.strip("_") or "lifepo4wered_pi"


def build_button_discovery_payload(
    *,
    command_topic: str,
    device_name: str,
    device_identifier: str,
    availability_topic: str,
) -> dict[str, Any]:
    """Build MQTT discovery for the safe host shutdown button."""

    safe_identifier = sanitize_segment(device_identifier)
    return {
        "name": SAFE_SHUTDOWN_NAME,
        "unique_id": f"{safe_identifier}_{SAFE_SHUTDOWN_KEY}",
        "command_topic": command_topic,
        "payload_press": "PRESS",
        "availability_topic": availability_topic,
        "payload_available": "online",
        "payload_not_available": "offline",
        "icon": SAFE_SHUTDOWN_ICON,
        "device": {
            "name": device_name,
            "identifiers": [safe_identifier],
            "manufacturer": "xorbit",
            "model": "LiFePO4wered/Pi",
        },
    }


def read_pi_running(
    cli_path: str,
    runner: Any = subprocess.run,
    *,
    deadline: float | None = None,
    monotonic: Any = time.monotonic,
) -> int:
    """Read the daemon-cleanup marker from the LiFePO4wered board."""
    timeout = PI_RUNNING_READ_TIMEOUT_SECONDS if deadline is None else deadline - monotonic()
    if timeout <= 0:
        raise RuntimeError("PI_RUNNING readback deadline expired")
    try:
        completed = runner(
            [cli_path, "get", "PI_RUNNING"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("PI_RUNNING readback timed out") from error
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit code {completed.returncode}"
        raise RuntimeError(f"Unable to read PI_RUNNING: {detail}")

    match = PI_RUNNING_PATTERN.fullmatch(completed.stdout)
    if match is None:
        raise RuntimeError(f"Unexpected PI_RUNNING readback: {completed.stdout.strip()}")
    value = match.group(1)
    return int(value, 16 if "0x" in value.lower() else 10)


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


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def request_supervisor_shutdown(supervisor_token: str, opener: Any = urlopen) -> str:
    """Request host shutdown and classify what its HTTP outcome proves."""
    request = Request(
        "http://supervisor/host/shutdown",
        data=b"{}",
        headers={
            "Authorization": f"Bearer {supervisor_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        open_request = build_opener(_NoRedirectHandler()).open if opener is urlopen else opener
        with open_request(request, timeout=2) as response:
            status = response.getcode()
            body = response.read()
    except HTTPError as error:
        status = error.code
        try:
            body = error.read()
        except Exception:
            body = b""
    except Exception:
        return "ambiguous"

    if not isinstance(status, int):
        return "ambiguous"
    if 200 <= status < 300:
        return "accepted_unconfirmed"
    if status == 400:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        if (
            isinstance(payload, dict)
            and payload.get("result") == "error"
            and payload.get("message") == SHUTDOWN_NOT_READY_MESSAGE
        ):
            return "teardown_confirmed"
    if 400 <= status < 500 and status != 408:
        return "rejected"
    return "ambiguous"


def build_shutdown_command_topic(topic_prefix: str, device_identifier: str) -> str:
    """Return the live MQTT command topic for safe host shutdown."""
    topic_root = topic_prefix.strip("/") or "lifepo4wered"
    safe_identifier = sanitize_segment(device_identifier)
    return f"{topic_root}/{safe_identifier}/{SAFE_SHUTDOWN_KEY}/command"


def build_lifecycle_availability_topic(topic_prefix: str, device_identifier: str) -> str:
    """Return the controller-owned availability topic for safe buttons."""
    topic_root = topic_prefix.strip("/") or "lifepo4wered"
    return f"{topic_root}/{sanitize_segment(device_identifier)}/lifecycle/availability"


def publish_button_discovery(
    mqtt_client: Any,
    discovery_prefix: str,
    shutdown_command_topic: str,
    device_name: str,
    device_identifier: str,
    availability_topic: str,
) -> list[Any]:
    """Publish retained MQTT discovery for shutdown and tombstone legacy reboot."""
    discovery_root = discovery_prefix.strip("/") or "homeassistant"
    safe_identifier = sanitize_segment(device_identifier)
    payload = build_button_discovery_payload(
        command_topic=shutdown_command_topic,
        device_name=device_name,
        device_identifier=safe_identifier,
        availability_topic=availability_topic,
    )
    payload["retain"] = False
    publications = [
        mqtt_client.publish(
            f"{discovery_root}/button/{safe_identifier}_{SAFE_SHUTDOWN_KEY}/config",
            json.dumps(payload, separators=(",", ":")),
            qos=1,
            retain=True,
        )
    ]
    # Safe Host Reboot is no longer advertised, but retain an empty config so
    # Home Assistant removes the discovery entity left by earlier add-on versions.
    publications.append(
        mqtt_client.publish(
            f"{discovery_root}/button/{safe_identifier}_safe_host_reboot/config",
            "",
            qos=1,
            retain=True,
        )
    )
    return publications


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
        request_recovery: Any = lambda _mode: None,
        request_stop: Any = lambda: None,
        write_transition: Any = lambda _phase: None,
        shutdown_command_topic: str = "",
        transition_timeout_seconds: float = 20,
    ) -> None:
        self.daemon_pid = daemon_pid
        self._terminate_daemon = terminate_daemon
        self._daemon_is_running = daemon_is_running
        self._read_pi_running = read_pi_running
        self._request_host_action = request_host_action
        self._request_recovery = request_recovery
        self._request_stop = request_stop
        self._write_transition = write_transition
        self._shutdown_command_topic = shutdown_command_topic
        self._transition_timeout_seconds = transition_timeout_seconds
        self._daemon_stop_requested = False
        self._daemon_transition_verified = False
        self._shutdown_completed = False
        self._host_request_attempted = False
        self._recovery_pending = False
        self.last_transition_outcome = "not_started"
        self._transition_lock = threading.Lock()

    def _record_phase(self, phase: str, *, recovery_mode: str = "definitive") -> bool:
        try:
            self._write_transition(phase)
            return True
        except Exception as error:
            logging.error("Unable to persist lifecycle phase %s: %s", phase, error)
            self.last_transition_outcome = "marker_write_failed"
            self._latch_recovery(recovery_mode, record_marker=False)
            return False

    def _latch_recovery(self, mode: str, *, record_marker: bool = True) -> None:
        if self._recovery_pending:
            return
        self._recovery_pending = True
        if record_marker:
            try:
                self._write_transition("recovery_required")
            except Exception as error:
                logging.error("Unable to persist recovery-required phase: %s", error)
        self._request_recovery(mode)

    def _gracefully_stop_daemon(self) -> bool:
        deadline = time.monotonic() + self._transition_timeout_seconds
        if self._daemon_transition_verified:
            return True

        if not self._daemon_stop_requested:
            if not self._record_phase("daemon_stop_requested"):
                return False
            self._daemon_stop_requested = True
            try:
                self._terminate_daemon()
            except Exception as error:
                logging.error("Unable to send SIGTERM to LiFePO4wered daemon: %s", error)
                self.last_transition_outcome = "sigterm_dispatch_failed"
                self._latch_recovery("definitive")
                return False

        while True:
            try:
                running = self._daemon_is_running()
            except Exception as error:
                logging.error("Unable to check LiFePO4wered daemon state: %s", error)
                self.last_transition_outcome = "process_check_failed"
                self._latch_recovery("definitive")
                return False
            if not running:
                break
            if time.monotonic() >= deadline:
                logging.error("LiFePO4wered daemon did not exit after SIGTERM")
                self.last_transition_outcome = "termination_timeout"
                self._latch_recovery("definitive")
                return False
            time.sleep(0.1)

        if not self._record_phase("daemon_stopped"):
            return False

        try:
            pi_running = self._read_pi_running(deadline)
        except Exception as error:
            logging.error("Unable to verify PI_RUNNING after daemon exit: %s", error)
            self.last_transition_outcome = "readback_failed"
            self._latch_recovery("definitive")
            return False

        if pi_running != 0:
            logging.error("Refusing host action because PI_RUNNING readback is %r, expected 0", pi_running)
            self.last_transition_outcome = "pi_running_nonzero"
            self._latch_recovery("definitive")
            return False

        if not self._record_phase("pi_zero_verified"):
            return False
        self._daemon_transition_verified = True
        self.last_transition_outcome = "verified"
        return True

    def handle_safe_shutdown(self) -> bool:
        """Process an MQTT safe-shutdown request exactly once per controller run."""
        with self._transition_lock:
            return self._handle_safe_shutdown()

    def _handle_safe_shutdown(self) -> bool:
        if self._recovery_pending:
            return False

        if self._shutdown_completed:
            return True

        if not self._gracefully_stop_daemon():
            return False

        if self._host_request_attempted:
            return False
        if not self._record_phase("host_request_inflight", recovery_mode="watchdog"):
            return False
        self._host_request_attempted = True
        try:
            outcome = self._request_host_action()
        except Exception as error:
            logging.error("Supervisor host shutdown request failed: %s", error)
            outcome = "ambiguous"

        if outcome is None:
            outcome = "accepted_unconfirmed"
        if outcome == "teardown_confirmed":
            if not self._record_phase("teardown_confirmed", recovery_mode="watchdog"):
                return False
            self._shutdown_completed = True
            self._request_stop()
            return True
        if outcome == "rejected":
            self._latch_recovery("definitive")
            return False
        phase = "host_accepted_unconfirmed" if outcome == "accepted_unconfirmed" else "host_outcome_ambiguous"
        if not self._record_phase(phase, recovery_mode="watchdog"):
            return False
        self._latch_recovery("watchdog", record_marker=False)
        return False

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

        if topic == self._shutdown_command_topic:
            return self.handle_safe_shutdown()

        logging.warning("Ignoring lifecycle command on unknown topic %s", topic)
        return False

def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse lifecycle-controller options supplied by the add-on launcher."""
    parser = argparse.ArgumentParser(description="Safely coordinate LiFePO4wered host lifecycle actions")
    parser.add_argument("--daemon-pid", required=True, type=int)
    parser.add_argument("--cli-path", default="/usr/local/bin/lifepo4wered-cli")
    parser.add_argument("--runtime-nonce", required=True)
    parser.add_argument("--controller-generation", required=True, type=int)
    parser.add_argument("--transition-marker", required=True)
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


class LifecycleMqttSession:
    """Drive button availability without blocking Paho's callback thread."""

    def __init__(
        self,
        *,
        client: Any,
        controller: LifecycleController,
        shutdown_command_topic: str,
        discovery_prefix: str,
        topic_prefix: str,
        device_name: str,
        device_identifier: str,
    ) -> None:
        self.client = client
        self.controller = controller
        self.shutdown_command_topic = shutdown_command_topic
        self.discovery_prefix = discovery_prefix
        self.device_name = device_name
        self.device_identifier = device_identifier
        self.availability_topic = build_lifecycle_availability_topic(topic_prefix, device_identifier)
        self._closing = threading.Event()
        self._state_lock = threading.Lock()
        self._command_gate = threading.Lock()
        self._command_queue: queue.Queue[tuple[int, str, bytes, bool] | None] = queue.Queue()
        self._command_worker = threading.Thread(target=self._run_commands, daemon=True)
        self._connection_id = 0
        self._mid_actions: dict[int, tuple[int, str]] = {}
        self._subscription_mid: tuple[int, int] | None = None
        self._closed = False

        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_publish = self._on_publish
        client.on_subscribe = self._on_subscribe
        client.on_message = self._on_message
        client.will_set(self.availability_topic, "offline", qos=1, retain=True)

    @staticmethod
    def _result_code_value(result_code: Any) -> int:
        try:
            return int(result_code)
        except (TypeError, ValueError):
            return int(getattr(result_code, "value", -1))

    def start(self, host: str, port: int) -> None:
        self._command_worker.start()
        self.client.connect(host, port, keepalive=60)
        self.client.loop_start()

    def _run_commands(self) -> None:
        while True:
            command = self._command_queue.get()
            if command is None:
                return
            connection_id, topic, payload, retained = command
            with self._command_gate:
                if self._closing.is_set():
                    continue
                with self._state_lock:
                    if connection_id != self._connection_id:
                        continue
                if self.controller.handle_mqtt_command(topic, payload, retained):
                    logging.info("Accepted safe lifecycle command on %s", topic)

    def _on_connect(
        self,
        client: Any,
        _userdata: Any,
        _flags: Any,
        result_code: Any,
        _properties: Any = None,
    ) -> None:
        if self._closing.is_set() or self._result_code_value(result_code) != 0:
            return
        with self._state_lock:
            self._connection_id += 1
            connection_id = self._connection_id
            self._subscription_mid = None
            info = client.publish(self.availability_topic, "offline", qos=1, retain=True)
            self._mid_actions[info.mid] = (connection_id, "offline")

    def _on_disconnect(
        self,
        _client: Any,
        _userdata: Any,
        _result_code: Any,
        _properties: Any = None,
    ) -> None:
        with self._state_lock:
            self._connection_id += 1
            self._subscription_mid = None

    def _on_publish(
        self,
        client: Any,
        _userdata: Any,
        mid: int,
        _reason_code: Any = None,
        _properties: Any = None,
    ) -> None:
        if self._closing.is_set():
            return
        with self._state_lock:
            action = self._mid_actions.pop(mid, None)
            if action is None or action[0] != self._connection_id:
                return
            connection_id, kind = action
            if kind == "offline":
                infos = publish_button_discovery(
                    client,
                    self.discovery_prefix,
                    self.shutdown_command_topic,
                    self.device_name,
                    self.device_identifier,
                    self.availability_topic,
                )
                for info in infos:
                    self._mid_actions[info.mid] = (connection_id, "discovery")
                return
            if kind != "discovery":
                return
            pending_discovery = any(
                item_connection == connection_id and item_kind == "discovery"
                for item_connection, item_kind in self._mid_actions.values()
            )
            if pending_discovery:
                return
            _result, subscription_mid = client.subscribe([(self.shutdown_command_topic, 1)])
            self._subscription_mid = (connection_id, subscription_mid)

    def _on_subscribe(
        self,
        client: Any,
        _userdata: Any,
        mid: int,
        _granted_qos: Any,
        _properties: Any = None,
    ) -> None:
        if self._closing.is_set():
            return
        with self._state_lock:
            if self._subscription_mid != (self._connection_id, mid):
                return
            self._subscription_mid = None
            granted = list(_granted_qos or [])
            if len(granted) != 1 or any(
                bool(getattr(value, "is_failure", False))
                or self._result_code_value(value) >= 128
                for value in granted
            ):
                logging.error("MQTT lifecycle command subscription was rejected")
                return
            if self._closing.is_set():
                return
            client.publish(self.availability_topic, "online", qos=0, retain=True)

    def _on_message(self, _client: Any, _userdata: Any, message: Any) -> None:
        if self._closing.is_set():
            return
        with self._state_lock:
            connection_id = self._connection_id
        self._command_queue.put(
            (connection_id, message.topic, message.payload, bool(message.retain))
        )

    def begin_closing(self) -> None:
        with self._command_gate:
            with self._state_lock:
                self._closing.set()
        self._command_queue.put(None)

    def _hard_close_socket(self) -> None:
        try:
            mqtt_socket = self.client.socket()
        except Exception:
            mqtt_socket = None
        if mqtt_socket is not None:
            with contextlib.suppress(OSError):
                mqtt_socket.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                mqtt_socket.close()
            return
        close_socket = getattr(self.client, "_sock_close", None)
        if callable(close_socket):
            with contextlib.suppress(Exception):
                close_socket()

    def close(self) -> bool:
        """Publish offline synchronously; hard-close if delivery is unconfirmed."""
        if self._closed:
            return True
        self._closed = True
        self.begin_closing()
        published = False
        try:
            info = self.client.publish(self.availability_topic, "offline", qos=1, retain=True)
            info.wait_for_publish(timeout=5)
            published = bool(info.is_published())
        except Exception as error:
            logging.error("Unable to confirm lifecycle offline publication: %s", error)
        try:
            if published:
                self.client.disconnect()
            else:
                self._hard_close_socket()
        finally:
            self.client.loop_stop()
        return published


def configure_mqtt_client(
    args: argparse.Namespace, controller: LifecycleController, shutdown_command_topic: str
) -> LifecycleMqttSession:
    """Connect the controller to MQTT and register the safe-shutdown flow."""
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

    session = LifecycleMqttSession(
        client=mqtt_client,
        controller=controller,
        shutdown_command_topic=shutdown_command_topic,
        discovery_prefix=args.discovery_prefix,
        topic_prefix=args.topic_prefix,
        device_name=args.device_name,
        device_identifier=args.device_identifier,
    )
    session.start(args.mqtt_host, args.mqtt_port)
    return session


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

    shutdown_command_topic = build_shutdown_command_topic(args.topic_prefix, args.device_identifier)
    stop_event = threading.Event()
    recovery_requested: list[str] = []
    mqtt_session: LifecycleMqttSession | None = None
    marker_store = TransitionMarkerStore(
        path=args.transition_marker,
        runtime_nonce=args.runtime_nonce,
        daemon_pid=args.daemon_pid,
        controller_generation=args.controller_generation,
    )

    def request_recovery(mode: str) -> None:
        if not recovery_requested:
            recovery_requested.append(mode)
        stop_event.set()

    controller = LifecycleController(
        daemon_pid=args.daemon_pid,
        terminate_daemon=lambda: terminate_daemon(args.daemon_pid),
        daemon_is_running=lambda: daemon_is_running(args.daemon_pid),
        read_pi_running=lambda deadline: read_pi_running(args.cli_path, deadline=deadline),
        request_host_action=lambda: request_supervisor_shutdown(supervisor_token),
        request_recovery=request_recovery,
        request_stop=stop_event.set,
        write_transition=marker_store.write,
        shutdown_command_topic=shutdown_command_topic,
    )

    def request_stop(_signum: int, _frame: Any) -> None:
        if mqtt_session is not None:
            mqtt_session.begin_closing()
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    exit_status = 0
    try:
        mqtt_session = configure_mqtt_client(args, controller, shutdown_command_topic)
        stop_event.wait()
    except Exception as error:  # pragma: no cover - integration path.
        logging.error("Lifecycle controller stopped: %s", error)
        exit_status = 1
    finally:
        if mqtt_session is not None:
            try:
                mqtt_session.close()
            except Exception as error:
                logging.error("Lifecycle MQTT cleanup failed: %s", error)

    if recovery_requested:
        return 75 if recovery_requested[0] == "definitive" else 76
    return exit_status


if __name__ == "__main__":
    raise SystemExit(main())
