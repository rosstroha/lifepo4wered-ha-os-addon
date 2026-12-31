from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "app"
sys.path.insert(0, str(APP_PATH))

import lifepo4wered_lifecycle


class SafeActionTests(unittest.TestCase):
    def test_safe_shutdown_stops_and_verifies_daemon_before_requesting_host_shutdown(self) -> None:
        daemon_running = True
        terminations: list[int] = []
        host_actions: list[str] = []

        def terminate_daemon() -> None:
            nonlocal daemon_running
            terminations.append(1)
            daemon_running = False

        def request_host_action() -> str:
            host_actions.append("shutdown")
            return "teardown_confirmed"

        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=terminate_daemon,
            daemon_is_running=lambda: daemon_running,
            read_pi_running=lambda _deadline: 0,
            request_host_action=request_host_action,
            transition_timeout_seconds=0,
        )

        self.assertTrue(controller.handle_safe_shutdown())
        self.assertTrue(controller.handle_safe_shutdown())

        self.assertEqual(terminations, [1])
        self.assertEqual(host_actions, ["shutdown"])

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
            read_pi_running=lambda _deadline: None,
            request_host_action=lambda: host_actions.append("shutdown"),
            transition_timeout_seconds=0,
        )

        with self.assertLogs(level="ERROR"):
            self.assertFalse(controller.handle_safe_shutdown())
        self.assertEqual(host_actions, [])

    def test_serializes_competing_safe_shutdowns(self) -> None:
        first_read_started = threading.Event()
        second_read_started = threading.Event()
        allow_first_read = threading.Event()
        host_actions: list[str] = []
        read_count = 0

        def read_pi_running(_deadline: float) -> int:
            nonlocal read_count
            read_count += 1
            if read_count == 1:
                first_read_started.set()
            else:
                second_read_started.set()
            allow_first_read.wait(timeout=1)
            return 0

        def request_host_action() -> str:
            host_actions.append("shutdown")
            return "teardown_confirmed"

        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=lambda: None,
            daemon_is_running=lambda: False,
            read_pi_running=read_pi_running,
            request_host_action=request_host_action,
        )
        first = threading.Thread(target=controller.handle_safe_shutdown)
        second = threading.Thread(target=controller.handle_safe_shutdown)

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
    def __init__(self, status: int, body: bytes = b"{}") -> None:
        self.status = status
        self.body = body

    def __enter__(self) -> "FakeSupervisorResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def getcode(self) -> int:
        return self.status

    def read(self) -> bytes:
        return self.body


class SupervisorApiTests(unittest.TestCase):
    def test_posts_authenticated_host_shutdown(self) -> None:
        requests: list[object] = []

        def opener(request: object, timeout: int) -> FakeSupervisorResponse:
            requests.append((request, timeout))
            return FakeSupervisorResponse(200)

        outcome = lifepo4wered_lifecycle.request_supervisor_shutdown("supervisor-token", opener=opener)

        request, timeout = requests[0]
        self.assertEqual(request.full_url, "http://supervisor/host/shutdown")
        self.assertEqual(request.get_header("Authorization"), "Bearer supervisor-token")
        self.assertEqual(timeout, 2)
        self.assertEqual(outcome, "accepted_unconfirmed")

    def test_passes_supervisor_timeout_by_keyword(self) -> None:
        def opener(_request: object, *, timeout: int) -> FakeSupervisorResponse:
            self.assertEqual(timeout, 2)
            return FakeSupervisorResponse(200)

        lifepo4wered_lifecycle.request_supervisor_shutdown("supervisor-token", opener=opener)

    def test_classifies_every_supervisor_http_outcome(self) -> None:
        exact_shutdown = b'{"result":"error","message":"System is not ready with state: shutdown"}'
        cases = (
            (200, b"{}", "accepted_unconfirmed"),
            (204, b"", "accepted_unconfirmed"),
            (400, exact_shutdown, "teardown_confirmed"),
            (400, b'{"result":"error","message":"bad request"}', "rejected"),
            (401, b"{}", "rejected"),
            (404, b"{}", "rejected"),
            (408, b"{}", "ambiguous"),
            (302, b"{}", "ambiguous"),
            (500, b"{}", "ambiguous"),
            (700, b"{}", "ambiguous"),
            (None, b"{}", "ambiguous"),
        )
        for status, body, expected in cases:
            with self.subTest(status=status):
                def opener(_request: object, *, timeout: int) -> FakeSupervisorResponse:
                    self.assertEqual(timeout, 2)
                    return FakeSupervisorResponse(status, body)

                self.assertEqual(
                    lifepo4wered_lifecycle.request_supervisor_shutdown("supervisor-token", opener=opener),
                    expected,
                )

    def test_classifies_transport_failure_as_ambiguous(self) -> None:
        def opener(_request: object, *, timeout: int) -> FakeSupervisorResponse:
            raise TimeoutError("timed out")

        self.assertEqual(
            lifepo4wered_lifecycle.request_supervisor_shutdown("supervisor-token", opener=opener),
            "ambiguous",
        )


class MqttButtonTests(unittest.TestCase):
    def test_builds_mqtt_discovery_payload_for_safe_shutdown_button(self) -> None:
        payload = lifepo4wered_lifecycle.build_button_discovery_payload(
            command_topic="lifepo4wered/lifepo4wered_pi/safe_host_shutdown/command",
            device_name="LiFePO4wered Pi",
            device_identifier="lifepo4wered_pi",
            availability_topic="lifepo4wered/lifepo4wered_pi/lifecycle/availability",
        )

        self.assertEqual(payload["name"], "Safe Host Shutdown")
        self.assertEqual(payload["unique_id"], "lifepo4wered_pi_safe_host_shutdown")
        self.assertEqual(payload["command_topic"], "lifepo4wered/lifepo4wered_pi/safe_host_shutdown/command")
        self.assertEqual(payload["payload_press"], "PRESS")
        self.assertEqual(payload["availability_topic"], "lifepo4wered/lifepo4wered_pi/lifecycle/availability")
        self.assertEqual(payload["payload_available"], "online")
        self.assertEqual(payload["payload_not_available"], "offline")

    def test_publishes_shutdown_button_and_tombstones_legacy_reboot_discovery(self) -> None:
        published: list[tuple[str, str, int, bool]] = []

        class MqttClient:
            def publish(self, topic: str, payload: str, qos: int, retain: bool) -> None:
                published.append((topic, payload, qos, retain))

        shutdown_command_topic = lifepo4wered_lifecycle.build_shutdown_command_topic(
            "lifepo4wered", "lifepo4wered_pi"
        )
        lifepo4wered_lifecycle.publish_button_discovery(
            MqttClient(),
            "homeassistant",
            shutdown_command_topic,
            "LiFePO4wered Pi",
            "lifepo4wered_pi",
            "lifepo4wered/lifepo4wered_pi/lifecycle/availability",
        )

        self.assertEqual(
            {topic for topic, _payload, _qos, _retain in published},
            {
                "homeassistant/button/lifepo4wered_pi_safe_host_shutdown/config",
                "homeassistant/button/lifepo4wered_pi_safe_host_reboot/config",
            },
        )
        shutdown = next(
            publication
            for publication in published
            if publication[0] == "homeassistant/button/lifepo4wered_pi_safe_host_shutdown/config"
        )
        _topic, raw_payload, qos, retained = shutdown
        self.assertEqual(qos, 1)
        self.assertTrue(retained)
        self.assertFalse(json.loads(raw_payload)["retain"])
        self.assertIn(
            (
                "homeassistant/button/lifepo4wered_pi_safe_host_reboot/config",
                "",
                1,
                True,
            ),
            published,
        )
        for topic, raw_payload, qos, retained in published:
            if topic.endswith("safe_host_reboot/config"):
                continue
            self.assertEqual(qos, 1)
            self.assertTrue(retained)
            self.assertFalse(json.loads(raw_payload)["retain"])

    def test_rejects_retained_and_invalid_mqtt_button_commands(self) -> None:
        daemon_running = False
        host_actions: list[str] = []
        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=lambda: None,
            daemon_is_running=lambda: daemon_running,
            read_pi_running=lambda _deadline: 0,
            request_host_action=lambda: host_actions.append("shutdown"),
            shutdown_command_topic="lifepo4wered/lifepo4wered_pi/safe_host_shutdown/command",
        )

        topic = "lifepo4wered/lifepo4wered_pi/safe_host_shutdown/command"
        with self.assertLogs(level="WARNING"):
            self.assertFalse(controller.handle_mqtt_command(topic, b"PRESS", retained=True))
            self.assertFalse(controller.handle_mqtt_command(topic, b"unexpected", retained=False))
            self.assertFalse(controller.handle_mqtt_command("lifepo4wered/other/command", b"PRESS", retained=False))

        self.assertEqual(host_actions, [])

    def test_availability_topic_is_normalized(self) -> None:
        self.assertEqual(
            lifepo4wered_lifecycle.build_lifecycle_availability_topic("/ups/", "My Pi"),
            "ups/my_pi/lifecycle/availability",
        )


class FakePublishInfo:
    def __init__(self, mid: int, *, published: bool = True, wait_error: Exception | None = None) -> None:
        self.mid = mid
        self.published = published
        self.wait_error = wait_error
        self.waits: list[float] = []

    def wait_for_publish(self, timeout: float) -> None:
        self.waits.append(timeout)
        if self.wait_error:
            raise self.wait_error

    def is_published(self) -> bool:
        return self.published


class FakeMqttClient:
    def __init__(self) -> None:
        self.on_connect = None
        self.on_disconnect = None
        self.on_publish = None
        self.on_subscribe = None
        self.on_message = None
        self.events: list[tuple] = []
        self.next_mid = 1
        self.next_publish_info: FakePublishInfo | None = None

    def will_set(self, *args, **kwargs) -> None:
        self.events.append(("will", args, kwargs))

    def connect(self, *args, **kwargs) -> None:
        self.events.append(("connect", args, kwargs))

    def loop_start(self) -> None:
        self.events.append(("loop_start",))

    def loop_stop(self) -> None:
        self.events.append(("loop_stop",))

    def publish(self, topic, payload, qos=0, retain=False):
        info = self.next_publish_info or FakePublishInfo(self.next_mid)
        self.next_publish_info = None
        self.next_mid = max(self.next_mid + 1, info.mid + 1)
        self.events.append(("publish", topic, payload, qos, retain, info.mid))
        return info

    def subscribe(self, topics):
        mid = self.next_mid
        self.next_mid += 1
        self.events.append(("subscribe", topics, mid))
        return 0, mid

    def disconnect(self) -> None:
        self.events.append(("disconnect",))

    def _sock_close(self) -> None:
        self.events.append(("socket_close",))


class MqttAvailabilityFlowTests(unittest.TestCase):
    def make_session(self):
        shutdown_command_topic = lifepo4wered_lifecycle.build_shutdown_command_topic(
            "lifepo4wered", "lifepo4wered_pi"
        )
        client = FakeMqttClient()
        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=lambda: None,
            daemon_is_running=lambda: False,
            read_pi_running=lambda _deadline: 0,
            request_host_action=lambda: None,
            shutdown_command_topic=shutdown_command_topic,
        )
        session = lifepo4wered_lifecycle.LifecycleMqttSession(
            client=client,
            controller=controller,
            shutdown_command_topic=shutdown_command_topic,
            discovery_prefix="homeassistant",
            topic_prefix="lifepo4wered",
            device_name="LiFePO4wered Pi",
            device_identifier="lifepo4wered_pi",
        )
        return session, client, controller, shutdown_command_topic

    def complete_connection(self, client: FakeMqttClient) -> list[int]:
        client.on_connect(client, None, {}, 0)
        offline_mid = client.events[-1][-1]
        client.on_publish(client, None, offline_mid)
        discovery_mids = [event[-1] for event in client.events if event[0] == "publish"][1:]
        for mid in discovery_mids:
            client.on_publish(client, None, mid)
        subscribe_mid = client.events[-1][-1]
        client.on_subscribe(client, None, subscribe_mid, [1])
        return discovery_mids

    def test_connect_puback_discovery_pubacks_suback_then_online(self) -> None:
        session, client, _controller, shutdown_command_topic = self.make_session()
        session.start("broker", 1883)
        self.complete_connection(client)

        event_names = [event[0] for event in client.events]
        self.assertEqual(event_names[:3], ["will", "connect", "loop_start"])
        self.assertEqual(
            client.events[0],
            (
                "will",
                ("lifepo4wered/lifepo4wered_pi/lifecycle/availability", "offline"),
                {"qos": 1, "retain": True},
            ),
        )
        publishes = [event for event in client.events if event[0] == "publish"]
        self.assertEqual((publishes[0][2], publishes[0][3], publishes[0][4]), ("offline", 1, True))
        self.assertEqual([event[3] for event in publishes[1:]], [1, 1, 0])
        subscriptions = [event for event in client.events if event[0] == "subscribe"]
        self.assertEqual(subscriptions[0][1], [(shutdown_command_topic, 1)])
        self.assertEqual((publishes[-1][2], publishes[-1][3], publishes[-1][4]), ("online", 0, True))

    def test_reconnect_repeats_flow_and_ignores_late_puback(self) -> None:
        session, client, _controller, _shutdown_command_topic = self.make_session()
        session.start("broker", 1883)
        old_mids = self.complete_connection(client)
        before = len(client.events)

        client.on_disconnect(client, None, 1)
        client.on_connect(client, None, {}, 0)
        client.on_publish(client, None, old_mids[0])

        reconnect_events = client.events[before:]
        self.assertEqual([event[0] for event in reconnect_events], ["publish"])
        self.assertEqual(reconnect_events[0][2], "offline")

    def test_rejected_subscription_never_publishes_online(self) -> None:
        session, client, _controller, _shutdown_command_topic = self.make_session()
        session.start("broker", 1883)
        client.on_connect(client, None, {}, 0)
        offline_mid = client.events[-1][-1]
        client.on_publish(client, None, offline_mid)
        discovery_mids = [event[-1] for event in client.events if event[0] == "publish"][1:]
        for mid in discovery_mids:
            client.on_publish(client, None, mid)
        subscribe_mid = client.events[-1][-1]

        with self.assertLogs(level="ERROR"):
            client.on_subscribe(client, None, subscribe_mid, [128])

        self.assertNotIn(
            "online",
            [event[2] for event in client.events if event[0] == "publish"],
        )

    def test_close_prevents_suback_callback_from_overwriting_retained_offline(self) -> None:
        """The close latch and online publish must share the state-lock boundary."""
        class PausingClosingLatch:
            def __init__(self) -> None:
                self.event = threading.Event()
                self.checked = threading.Event()
                self.release = threading.Event()
                self.pause_first_check = True

            def is_set(self) -> bool:
                observed = self.event.is_set()
                if self.pause_first_check:
                    self.pause_first_check = False
                    self.checked.set()
                    self.release.wait(timeout=1)
                return observed

            def set(self) -> None:
                self.event.set()

        session, client, _controller, _shutdown_command_topic = self.make_session()
        session.start("broker", 1883)
        client.on_connect(client, None, {}, 0)
        offline_mid = client.events[-1][-1]
        client.on_publish(client, None, offline_mid)
        discovery_mids = [event[-1] for event in client.events if event[0] == "publish"][-1:]
        for mid in discovery_mids:
            client.on_publish(client, None, mid)
        subscribe_mid = client.events[-1][-1]

        closing = PausingClosingLatch()
        session._closing = closing
        callback = threading.Thread(
            target=client.on_subscribe,
            args=(client, None, subscribe_mid, [1]),
        )
        callback.start()
        self.assertTrue(closing.checked.wait(timeout=1))
        self.assertTrue(session.close())
        closing.release.set()
        callback.join(timeout=1)
        self.assertFalse(callback.is_alive())

        availability_payloads = [
            event[2]
            for event in client.events
            if event[0] == "publish" and event[1] == session.availability_topic
        ]
        self.assertEqual(availability_payloads, ["offline", "offline"])

    def test_closing_latch_rejects_late_commands(self) -> None:
        session, client, controller, _shutdown_command_topic = self.make_session()
        session.start("broker", 1883)
        session.begin_closing()
        message = SimpleNamespace(
            topic="lifepo4wered/lifepo4wered_pi/safe_host_shutdown/command",
            payload=b"PRESS",
            retain=False,
        )
        with patch.object(controller, "handle_mqtt_command") as handler:
            client.on_message(client, None, message)
        handler.assert_not_called()

    def test_message_callback_queues_command_without_waiting_for_controller(self) -> None:
        session, client, controller, _shutdown_command_topic = self.make_session()
        session.start("broker", 1883)
        client.on_connect(client, None, {}, 0)
        started = threading.Event()
        release = threading.Event()

        def blocking_command(*_args):
            started.set()
            release.wait(timeout=1)
            return True

        message = SimpleNamespace(
            topic="lifepo4wered/lifepo4wered_pi/safe_host_shutdown/command",
            payload=b"PRESS",
            retain=False,
        )
        try:
            with patch.object(controller, "handle_mqtt_command", side_effect=blocking_command):
                callback_started = time.monotonic()
                client.on_message(client, None, message)
                callback_elapsed = time.monotonic() - callback_started
                self.assertTrue(started.wait(timeout=0.5))
                self.assertLess(callback_elapsed, 0.1)
        finally:
            release.set()

    def test_confirmed_offline_publish_disconnects_before_loop_stop(self) -> None:
        session, client, _controller, _shutdown_command_topic = self.make_session()
        session.start("broker", 1883)
        info = FakePublishInfo(50, published=True)
        client.next_publish_info = info

        self.assertTrue(session.close())
        self.assertEqual(info.waits, [5])
        self.assertLess(client.events.index(("disconnect",)), client.events.index(("loop_stop",)))

    def test_unconfirmed_offline_publish_hard_closes_without_disconnect(self) -> None:
        for info in (
            FakePublishInfo(50, published=False),
            FakePublishInfo(51, published=True, wait_error=TimeoutError("timeout")),
        ):
            with self.subTest(mid=info.mid):
                session, client, _controller, _shutdown_command_topic = self.make_session()
                session.start("broker", 1883)
                client.next_publish_info = info

                if info.wait_error:
                    with self.assertLogs(level="ERROR"):
                        self.assertFalse(session.close())
                else:
                    self.assertFalse(session.close())
                names = [event[0] for event in client.events]
                self.assertNotIn("disconnect", names)
                self.assertLess(names.index("socket_close"), names.index("loop_stop"))


class LifecycleMainCleanupTests(unittest.TestCase):
    def test_recovery_exit_status_survives_mqtt_cleanup_failure(self) -> None:
        captured = {}

        class Controller:
            def __init__(self, **kwargs):
                captured["request_recovery"] = kwargs["request_recovery"]
                captured["request_recovery"]("watchdog")

        class Session:
            def close(self):
                raise RuntimeError("socket cleanup failed")

        argv = [
            "--daemon-pid", "123",
            "--runtime-nonce", "nonce",
            "--controller-generation", "1",
            "--transition-marker", "/tmp/test-transition-marker",
            "--mqtt-host", "broker",
            "--mqtt-port", "1883",
        ]
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "token"}),
            patch.object(lifepo4wered_lifecycle, "LifecycleController", Controller),
            patch.object(lifepo4wered_lifecycle, "configure_mqtt_client", return_value=Session()),
            self.assertLogs(level="ERROR"),
        ):
            status = lifepo4wered_lifecycle.main(argv)

        self.assertEqual(status, 76)


class PiRunningReadbackTests(unittest.TestCase):
    def test_cli_readback_uses_a_finite_subprocess_timeout(self) -> None:
        timeouts: list[float | None] = []
        completed = subprocess.CompletedProcess(
            args=["lifepo4wered-cli", "get", "PI_RUNNING"],
            returncode=0,
            stdout="1\n",
            stderr="",
        )

        def runner(*_args, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            return completed

        self.assertEqual(lifepo4wered_lifecycle.read_pi_running("lifepo4wered-cli", runner=runner), 1)
        self.assertEqual(timeouts, [2.0])

    def read(self, stdout: str) -> int:
        completed = subprocess.CompletedProcess(
            args=["lifepo4wered-cli", "get", "PI_RUNNING"],
            returncode=0,
            stdout=stdout,
            stderr="",
        )
        return lifepo4wered_lifecycle.read_pi_running(
            "lifepo4wered-cli", runner=lambda *_args, **_kwargs: completed
        )

    def test_reads_scalar_signed_decimal_and_hex_with_ascii_whitespace(self) -> None:
        cases = (
            ("0\n", 0),
            ("  +1\r\n\t", 1),
            ("-1", -1),
            ("\n\t0x00\n\n", 0),
            ("-0xA\r\n", -10),
        )
        for output, expected in cases:
            with self.subTest(output=output):
                self.assertEqual(self.read(output), expected)

    def test_accepts_optional_exact_label_and_blank_lines(self) -> None:
        self.assertEqual(self.read("\r\nPI_RUNNING = +0x01\r\n\t\r\n"), 1)

    def test_rejects_unicode_digits_extra_values_lines_and_garbage(self) -> None:
        cases = (
            "",
            "١",
            "PI_RUNNING = 0 1",
            "0\n1\n",
            "0 trailing",
            "prefix PI_RUNNING = 0",
            "PI_RUNNING = 0\nother",
        )
        for output in cases:
            with self.subTest(output=output):
                with self.assertRaises(RuntimeError):
                    self.read(output)

    def test_reads_pi_running_from_cli_output(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["lifepo4wered-cli", "get", "PI_RUNNING"],
            returncode=0,
            stdout="PI_RUNNING = 0\n",
            stderr="",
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

        with self.assertRaises(RuntimeError):
            lifepo4wered_lifecycle.read_pi_running("lifepo4wered-cli", runner=lambda *_args, **_kwargs: completed)


if __name__ == "__main__":
    unittest.main()
