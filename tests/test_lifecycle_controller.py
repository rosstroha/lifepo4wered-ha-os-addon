import pathlib
import subprocess
import sys
import threading
import types
import unittest
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "app"
sys.path.insert(0, str(APP_PATH))

try:
    import lifepo4wered_lifecycle
except ModuleNotFoundError:
    lifepo4wered_lifecycle = None


class HostActionClassificationTests(unittest.TestCase):
    def test_classifies_native_host_shutdown_call_service_event(self) -> None:
        event = {
            "type": "event",
            "event": {
                "event_type": "call_service",
                "data": {
                    "domain": "hassio",
                    "service": "host_shutdown",
                },
            },
        }

        self.assertIsNotNone(lifepo4wered_lifecycle, "lifecycle controller module is required")
        self.assertEqual(lifepo4wered_lifecycle.classify_host_action(event), "shutdown")

    def test_ignores_core_only_restart_event(self) -> None:
        event = {
            "type": "event",
            "event": {
                "event_type": "call_service",
                "data": {
                    "domain": "homeassistant",
                    "service": "restart",
                },
            },
        }

        self.assertIsNone(lifepo4wered_lifecycle.classify_host_action(event))


class FakeWebSocket:
    def __init__(self, messages: list[dict[str, object]]) -> None:
        self.messages = [json.dumps(message) for message in messages]
        self.sent: list[dict[str, object]] = []

    async def recv(self) -> str:
        return self.messages.pop(0)

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))


class WebSocketSubscriptionTests(unittest.TestCase):
    def test_authenticates_then_subscribes_to_call_service_events(self) -> None:
        websocket = FakeWebSocket(
            [
                {"type": "auth_required"},
                {"type": "auth_ok"},
                {"id": 1, "type": "result", "success": True},
            ]
        )

        self.assertTrue(
            hasattr(lifepo4wered_lifecycle, "authenticate_and_subscribe"),
            "lifecycle controller must authenticate and subscribe to Core events",
        )
        asyncio.run(lifepo4wered_lifecycle.authenticate_and_subscribe(websocket, "supervisor-token"))

        self.assertEqual(
            websocket.sent,
            [
                {"type": "auth", "access_token": "supervisor-token"},
                {"id": 1, "type": "subscribe_events", "event_type": "call_service"},
            ],
        )


class SafeActionTests(unittest.TestCase):
    def test_safe_action_stops_and_verifies_daemon_before_requesting_host_shutdown(self) -> None:
        daemon_running = True
        terminations: list[int] = []
        host_actions: list[str] = []

        def terminate_daemon() -> None:
            nonlocal daemon_running
            terminations.append(1)
            daemon_running = False

        self.assertTrue(
            hasattr(lifepo4wered_lifecycle, "LifecycleController"),
            "lifecycle controller must own graceful daemon termination",
        )
        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=terminate_daemon,
            daemon_is_running=lambda: daemon_running,
            read_pi_running=lambda: 0,
            request_host_action=host_actions.append,
            transition_timeout_seconds=0,
        )

        self.assertTrue(controller.handle_safe_action("shutdown"))
        self.assertTrue(controller.handle_safe_action("shutdown"))

        self.assertEqual(terminations, [1])
        self.assertEqual(host_actions, ["shutdown"])

    def test_native_host_action_stops_daemon_without_repeating_host_request(self) -> None:
        daemon_running = True
        terminations: list[int] = []
        host_actions: list[str] = []

        def terminate_daemon() -> None:
            nonlocal daemon_running
            terminations.append(1)
            daemon_running = False

        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=terminate_daemon,
            daemon_is_running=lambda: daemon_running,
            read_pi_running=lambda: 0,
            request_host_action=host_actions.append,
            transition_timeout_seconds=0,
        )

        self.assertTrue(
            hasattr(controller, "handle_native_action"),
            "native host actions must have a no-repeat path",
        )
        self.assertTrue(controller.handle_native_action("reboot"))

        self.assertEqual(terminations, [1])
        self.assertEqual(host_actions, [])

    def test_failed_pi_running_readback_does_not_request_host_action(self) -> None:
        daemon_running = True
        host_actions: list[str] = []

        def terminate_daemon() -> None:
            nonlocal daemon_running
            daemon_running = False

        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=terminate_daemon,
            daemon_is_running=lambda: daemon_running,
            read_pi_running=lambda: None,
            request_host_action=host_actions.append,
            transition_timeout_seconds=0,
        )

        with self.assertLogs(level="ERROR"):
            self.assertFalse(controller.handle_safe_action("shutdown"))
        self.assertEqual(host_actions, [])

    def test_supervisor_failure_requests_addon_restart_and_allows_retry(self) -> None:
        host_actions: list[str] = []
        restart_requests: list[bool] = []

        def host_request(action: str) -> None:
            host_actions.append(action)
            if len(host_actions) == 1:
                raise RuntimeError("Supervisor unavailable")

        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=lambda: None,
            daemon_is_running=lambda: False,
            read_pi_running=lambda: 0,
            request_host_action=host_request,
            request_addon_restart=lambda: restart_requests.append(True),
        )

        with self.assertLogs(level="ERROR"):
            self.assertFalse(controller.handle_safe_action("reboot"))
        self.assertTrue(controller.handle_safe_action("reboot"))
        self.assertEqual(host_actions, ["reboot", "reboot"])
        self.assertEqual(restart_requests, [True])

    def test_serializes_competing_safe_actions(self) -> None:
        first_read_started = threading.Event()
        second_read_started = threading.Event()
        allow_first_read = threading.Event()
        host_actions: list[str] = []
        read_count = 0

        def read_pi_running() -> int:
            nonlocal read_count
            read_count += 1
            if read_count == 1:
                first_read_started.set()
            else:
                second_read_started.set()
            allow_first_read.wait(timeout=1)
            return 0

        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=lambda: None,
            daemon_is_running=lambda: False,
            read_pi_running=read_pi_running,
            request_host_action=host_actions.append,
        )
        first = threading.Thread(target=controller.handle_safe_action, args=("shutdown",))
        second = threading.Thread(target=controller.handle_safe_action, args=("reboot",))

        first.start()
        self.assertTrue(first_read_started.wait(timeout=1))
        second.start()
        try:
            self.assertFalse(second_read_started.wait(timeout=0.1))
        finally:
            allow_first_read.set()
            first.join(timeout=1)
            second.join(timeout=1)

        self.assertEqual(host_actions, ["shutdown"])


class FakeSupervisorResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> "FakeSupervisorResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def getcode(self) -> int:
        return self.status


class SupervisorApiTests(unittest.TestCase):
    def test_posts_authenticated_host_action(self) -> None:
        requests: list[object] = []

        def opener(request: object, timeout: int) -> FakeSupervisorResponse:
            requests.append((request, timeout))
            return FakeSupervisorResponse(200)

        self.assertTrue(
            hasattr(lifepo4wered_lifecycle, "request_supervisor_host_action"),
            "safe actions must use the authenticated Supervisor host endpoint",
        )
        lifepo4wered_lifecycle.request_supervisor_host_action("shutdown", "supervisor-token", opener=opener)

        request, timeout = requests[0]
        self.assertEqual(request.full_url, "http://supervisor/host/shutdown")
        self.assertEqual(request.get_header("Authorization"), "Bearer supervisor-token")
        self.assertEqual(timeout, 10)

    def test_passes_supervisor_timeout_by_keyword(self) -> None:
        def opener(_request: object, *, timeout: int) -> FakeSupervisorResponse:
            self.assertEqual(timeout, 10)
            return FakeSupervisorResponse(200)

        lifepo4wered_lifecycle.request_supervisor_host_action("shutdown", "supervisor-token", opener=opener)

    def test_rejects_supervisor_api_failure(self) -> None:
        def opener(_request: object, *, timeout: int) -> FakeSupervisorResponse:
            self.assertEqual(timeout, 10)
            return FakeSupervisorResponse(500)

        self.assertTrue(hasattr(lifepo4wered_lifecycle, "request_supervisor_host_action"))
        with self.assertRaises(RuntimeError):
            lifepo4wered_lifecycle.request_supervisor_host_action("reboot", "supervisor-token", opener=opener)


class MqttButtonTests(unittest.TestCase):
    def test_builds_mqtt_discovery_payload_for_safe_shutdown_button(self) -> None:
        self.assertTrue(
            hasattr(lifepo4wered_lifecycle, "build_button_discovery_payload"),
            "lifecycle controller must publish MQTT button discovery",
        )
        payload = lifepo4wered_lifecycle.build_button_discovery_payload(
            action="shutdown",
            command_topic="lifepo4wered/lifepo4wered_pi/safe_host_shutdown/command",
            device_name="LiFePO4wered Pi",
            device_identifier="lifepo4wered_pi",
        )

        self.assertEqual(payload["name"], "Safe Host Shutdown")
        self.assertEqual(payload["unique_id"], "lifepo4wered_pi_safe_host_shutdown")
        self.assertEqual(payload["command_topic"], "lifepo4wered/lifepo4wered_pi/safe_host_shutdown/command")
        self.assertEqual(payload["payload_press"], "PRESS")

    def test_publishes_non_retained_commands_for_both_buttons(self) -> None:
        published: list[tuple[str, str, bool]] = []

        class MqttClient:
            def publish(self, topic: str, payload: str, retain: bool) -> None:
                published.append((topic, payload, retain))

        command_topics = lifepo4wered_lifecycle.build_button_command_topics("lifepo4wered", "lifepo4wered_pi")
        lifepo4wered_lifecycle.publish_button_discovery(
            MqttClient(),
            "homeassistant",
            command_topics,
            "LiFePO4wered Pi",
            "lifepo4wered_pi",
        )

        self.assertEqual({topic for topic, _payload, _retain in published}, {
            "homeassistant/button/lifepo4wered_pi_safe_host_shutdown/config",
            "homeassistant/button/lifepo4wered_pi_safe_host_reboot/config",
        })
        for _topic, raw_payload, retained in published:
            self.assertTrue(retained)
            self.assertFalse(json.loads(raw_payload)["retain"])

    def test_rejects_retained_and_invalid_mqtt_button_commands(self) -> None:
        daemon_running = False
        host_actions: list[str] = []
        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=lambda: None,
            daemon_is_running=lambda: daemon_running,
            read_pi_running=lambda: 0,
            request_host_action=host_actions.append,
            command_topics={"shutdown": "lifepo4wered/lifepo4wered_pi/safe_host_shutdown/command"},
        )

        self.assertTrue(
            hasattr(controller, "handle_mqtt_command"),
            "lifecycle controller must validate MQTT button commands",
        )
        topic = "lifepo4wered/lifepo4wered_pi/safe_host_shutdown/command"
        with self.assertLogs(level="WARNING"):
            self.assertFalse(controller.handle_mqtt_command(topic, b"PRESS", retained=True))
            self.assertFalse(controller.handle_mqtt_command(topic, b"unexpected", retained=False))
            self.assertFalse(controller.handle_mqtt_command("lifepo4wered/other/command", b"PRESS", retained=False))

        self.assertEqual(host_actions, [])

    def test_resubscribes_to_button_commands_after_mqtt_reconnect(self) -> None:
        command_topics = lifepo4wered_lifecycle.build_button_command_topics("lifepo4wered", "lifepo4wered_pi")

        class MqttClient:
            def __init__(self, **_kwargs: object) -> None:
                self.on_connect = None
                self.subscriptions: list[str] = []

            def connect(self, *_args: object, **_kwargs: object) -> None:
                return None

            def loop_start(self) -> None:
                return None

            def publish(self, *_args: object, **_kwargs: object) -> None:
                return None

            def subscribe(self, topic: str) -> None:
                self.subscriptions.append(topic)

        mqtt_module = types.ModuleType("paho.mqtt.client")
        mqtt_module.Client = MqttClient
        mqtt_module.MQTTv311 = object()
        mqtt_package = types.ModuleType("paho.mqtt")
        mqtt_package.client = mqtt_module
        paho_package = types.ModuleType("paho")
        paho_package.mqtt = mqtt_package
        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=lambda: None,
            daemon_is_running=lambda: False,
            read_pi_running=lambda: 0,
            request_host_action=lambda _action: None,
            command_topics=command_topics,
        )
        args = SimpleNamespace(
            device_identifier="lifepo4wered_pi",
            mqtt_username="",
            mqtt_password="",
            mqtt_tls=False,
            mqtt_host="broker",
            mqtt_port=1883,
            discovery_prefix="homeassistant",
            device_name="LiFePO4wered Pi",
        )

        with patch.dict(
            sys.modules,
            {"paho": paho_package, "paho.mqtt": mqtt_package, "paho.mqtt.client": mqtt_module},
        ):
            client = lifepo4wered_lifecycle.configure_mqtt_client(args, controller, command_topics)

        self.assertIsNotNone(client.on_connect)
        client.on_connect(client, None, {}, 0)
        client.on_connect(client, None, {}, 0)

        self.assertEqual(client.subscriptions, list(command_topics.values()) * 2)


class DaemonExitTests(unittest.TestCase):
    def test_records_unrequested_daemon_exit_as_ups_requested_when_pi_running_is_zero(self) -> None:
        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=lambda: None,
            daemon_is_running=lambda: False,
            read_pi_running=lambda: 0,
            request_host_action=lambda _action: None,
        )

        self.assertTrue(
            hasattr(controller, "check_for_unrequested_daemon_exit"),
            "controller must classify unrequested daemon exits",
        )
        with self.assertLogs(level="WARNING"):
            self.assertEqual(controller.check_for_unrequested_daemon_exit(), "ups_requested_shutdown")


class PiRunningReadbackTests(unittest.TestCase):
    def test_reads_pi_running_from_cli_output(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["lifepo4wered-cli", "get", "PI_RUNNING"],
            returncode=0,
            stdout="PI_RUNNING = 0\n",
            stderr="",
        )

        self.assertTrue(
            hasattr(lifepo4wered_lifecycle, "read_pi_running"),
            "controller must verify PI_RUNNING through the vendor CLI",
        )
        self.assertEqual(
            lifepo4wered_lifecycle.read_pi_running("lifepo4wered-cli", runner=lambda *_args, **_kwargs: completed),
            0,
        )

    def test_reads_hexadecimal_pi_running_readback(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["lifepo4wered-cli", "get", "PI_RUNNING"],
            returncode=0,
            stdout="PI_RUNNING = 0x00\n",
            stderr="",
        )

        self.assertEqual(
            lifepo4wered_lifecycle.read_pi_running("lifepo4wered-cli", runner=lambda *_args, **_kwargs: completed),
            0,
        )

    def test_rejects_failed_pi_running_cli_readback(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["lifepo4wered-cli", "get", "PI_RUNNING"],
            returncode=1,
            stdout="",
            stderr="I2C unavailable",
        )

        self.assertTrue(hasattr(lifepo4wered_lifecycle, "read_pi_running"))
        with self.assertRaises(RuntimeError):
            lifepo4wered_lifecycle.read_pi_running("lifepo4wered-cli", runner=lambda *_args, **_kwargs: completed)


if __name__ == "__main__":
    unittest.main()
