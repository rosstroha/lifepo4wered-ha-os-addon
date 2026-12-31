import pathlib
import sys
import tempfile
import unittest

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "app"
sys.path.insert(0, str(APP_PATH))

import lifepo4wered_lifecycle
import lifepo4wered_transition


class TransitionMarkerContractTests(unittest.TestCase):
    def test_round_trips_only_a_marker_for_the_current_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "transition.json"
            store = lifepo4wered_transition.TransitionMarkerStore(
                path=path,
                runtime_nonce="nonce-a",
                daemon_pid=321,
                controller_generation=7,
            )
            store.write("daemon_stop_requested", phase_started=12.5)

            marker = store.read_validated()
            self.assertEqual(
                marker,
                {
                    "schema_version": 1,
                    "runtime_nonce": "nonce-a",
                    "daemon_pid": 321,
                    "controller_generation": 7,
                    "phase": "daemon_stop_requested",
                    "phase_started": 12.5,
                },
            )

            store.consume()
            self.assertFalse(path.exists())

    def test_rejects_stale_nonce_pid_generation_and_unknown_phase(self) -> None:
        cases = (
            ("schema_version", True),
            ("runtime_nonce", "stale"),
            ("daemon_pid", 999),
            ("daemon_pid", True),
            ("controller_generation", 8),
            ("controller_generation", True),
            ("phase", "made_up"),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "transition.json"
            store = lifepo4wered_transition.TransitionMarkerStore(
                path=path,
                runtime_nonce="nonce-a",
                daemon_pid=321,
                controller_generation=7,
            )
            for field, value in cases:
                with self.subTest(field=field):
                    marker = {
                        "schema_version": 1,
                        "runtime_nonce": "nonce-a",
                        "daemon_pid": 321,
                        "controller_generation": 7,
                        "phase": "daemon_stopped",
                        "phase_started": 2.0,
                    }
                    marker[field] = value
                    path.write_text(__import__("json").dumps(marker), encoding="utf-8")
                    self.assertIsNone(store.read_validated())


class UpsShutdownHandoffContractTests(unittest.TestCase):
    def test_validates_only_the_launcher_authenticated_daemon_handoff(self) -> None:
        """A vendor helper handoff is separate from safe-command transition phases."""
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "ups-handoff.json"
            store = lifepo4wered_transition.UpsShutdownHandoffStore(
                path=path,
                runtime_nonce="runtime-nonce",
                daemon_pid=321,
            )
            path.write_text(
                __import__("json").dumps(
                    {
                        "schema_version": 1,
                        "runtime_nonce": "runtime-nonce",
                        "daemon_pid": 321,
                        "handoff_started": 12.5,
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                store.read_validated(),
                {
                    "schema_version": 1,
                    "runtime_nonce": "runtime-nonce",
                    "daemon_pid": 321,
                    "handoff_started": 12.5,
                },
            )

            for field, value in (
                ("runtime_nonce", "stale"),
                ("daemon_pid", 999),
                ("daemon_pid", True),
                ("handoff_started", float("inf")),
                ("phase", "pi_zero_verified"),
            ):
                with self.subTest(field=field):
                    marker = {
                        "schema_version": 1,
                        "runtime_nonce": "runtime-nonce",
                        "daemon_pid": 321,
                        "handoff_started": 12.5,
                    }
                    marker[field] = value
                    path.write_text(__import__("json").dumps(marker), encoding="utf-8")
                    self.assertIsNone(store.read_validated())


class ControllerTransitionTests(unittest.TestCase):
    def make_controller(
        self,
        *,
        host_outcome: str = "accepted_unconfirmed",
        write_transition=None,
        terminate=None,
        daemon_is_running=None,
        read_pi_running=None,
    ):
        phases: list[str] = []
        recoveries: list[str] = []
        terminations: list[bool] = []
        host_actions: list[str] = []

        def default_write(phase: str) -> None:
            phases.append(phase)

        def default_terminate() -> None:
            terminations.append(True)

        def default_read(_deadline: float) -> int:
            return 0 if terminations else 1

        def request():
            host_actions.append("shutdown")
            return host_outcome

        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=terminate or default_terminate,
            daemon_is_running=daemon_is_running or (lambda: False),
            read_pi_running=read_pi_running or default_read,
            request_host_action=request,
            request_recovery=recoveries.append,
            write_transition=write_transition or default_write,
            transition_timeout_seconds=0,
        )
        return controller, phases, recoveries, terminations, host_actions

    def test_accepted_request_records_all_phases_then_requests_watchdog(self) -> None:
        controller, phases, recoveries, terminations, host_actions = self.make_controller()

        self.assertFalse(controller.handle_safe_shutdown())
        self.assertEqual(
            phases,
            [
                "daemon_stop_requested",
                "daemon_stopped",
                "pi_zero_verified",
                "host_request_inflight",
                "host_accepted_unconfirmed",
            ],
        )
        self.assertEqual(terminations, [True])
        self.assertEqual(host_actions, ["shutdown"])
        self.assertEqual(recoveries, ["watchdog"])

    def test_exact_shutdown_response_records_confirmation_without_recovery(self) -> None:
        controller, phases, recoveries, _terminations, _host_actions = self.make_controller(
            host_outcome="teardown_confirmed"
        )

        self.assertTrue(controller.handle_safe_shutdown())
        self.assertEqual(phases[-1], "teardown_confirmed")
        self.assertEqual(recoveries, [])

    def test_confirmed_teardown_requests_clean_controller_exit(self) -> None:
        stop_requests: list[bool] = []
        controller = lifepo4wered_lifecycle.LifecycleController(
            daemon_pid=123,
            terminate_daemon=lambda: None,
            daemon_is_running=lambda: False,
            read_pi_running=lambda _deadline: 0,
            request_host_action=lambda: "teardown_confirmed",
            request_stop=lambda: stop_requests.append(True),
            write_transition=lambda _phase: None,
            transition_timeout_seconds=0,
        )

        self.assertTrue(controller.handle_safe_shutdown())
        self.assertEqual(stop_requests, [True])

    def test_definitive_rejection_requests_immediate_recovery(self) -> None:
        controller, phases, recoveries, _terminations, _host_actions = self.make_controller(
            host_outcome="rejected"
        )

        self.assertFalse(controller.handle_safe_shutdown())
        self.assertEqual(phases[-1], "recovery_required")
        self.assertEqual(recoveries, ["definitive"])

    def test_ambiguous_request_requests_watchdog_recovery(self) -> None:
        controller, phases, recoveries, _terminations, _host_actions = self.make_controller(
            host_outcome="ambiguous"
        )

        self.assertFalse(controller.handle_safe_shutdown())
        self.assertEqual(phases[-1], "host_outcome_ambiguous")
        self.assertEqual(recoveries, ["watchdog"])

    def test_required_marker_failure_vetoes_sigterm_and_latches_recovery(self) -> None:
        def fail_write(_phase: str) -> None:
            raise OSError("read-only filesystem")

        controller, _phases, recoveries, terminations, host_actions = self.make_controller(
            write_transition=fail_write
        )

        with self.assertLogs(level="ERROR"):
            self.assertFalse(controller.handle_safe_shutdown())
            self.assertFalse(controller.handle_safe_shutdown())
        self.assertEqual(terminations, [])
        self.assertEqual(host_actions, [])
        self.assertEqual(recoveries, ["definitive"])
        self.assertEqual(controller.last_transition_outcome, "marker_write_failed")

    def test_each_failed_transition_latches_one_recovery_and_no_host_request(self) -> None:
        def raises(message: str):
            def operation(_deadline=None):
                raise RuntimeError(message)

            return operation

        cases = (
            ({"terminate": raises("term")}, "sigterm_dispatch_failed"),
            ({"daemon_is_running": raises("process check")}, "process_check_failed"),
            ({"daemon_is_running": lambda: True}, "termination_timeout"),
            ({"read_pi_running": raises("readback")}, "readback_failed"),
            ({"read_pi_running": lambda _deadline: 1}, "pi_running_nonzero"),
        )
        for overrides, expected_outcome in cases:
            with self.subTest(overrides=tuple(overrides)):
                controller, _phases, recoveries, _terminations, host_actions = self.make_controller(**overrides)
                with self.assertLogs(level="ERROR"):
                    self.assertFalse(controller.handle_safe_shutdown())
                    self.assertFalse(controller.handle_safe_shutdown())
                self.assertEqual(host_actions, [])
                self.assertEqual(recoveries, ["definitive"])
                self.assertEqual(controller.last_transition_outcome, expected_outcome)

    def test_marker_failure_after_daemon_exit_vetoes_readback_and_host_request(self) -> None:
        phases: list[str] = []
        reads: list[bool] = []

        def write(phase: str) -> None:
            phases.append(phase)
            if phase == "daemon_stopped":
                raise OSError("disk full")

        controller, _captured, recoveries, _terminations, host_actions = self.make_controller(
            write_transition=write,
            read_pi_running=lambda _deadline: reads.append(True) or 0,
        )

        with self.assertLogs(level="ERROR"):
            self.assertFalse(controller.handle_safe_shutdown())
        self.assertEqual(phases, ["daemon_stop_requested", "daemon_stopped"])
        self.assertEqual(reads, [])
        self.assertEqual(host_actions, [])
        self.assertEqual(recoveries, ["definitive"])
        self.assertEqual(controller.last_transition_outcome, "marker_write_failed")


if __name__ == "__main__":
    unittest.main()
