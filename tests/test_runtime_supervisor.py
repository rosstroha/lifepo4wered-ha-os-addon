from __future__ import annotations

import io
import json
import pathlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "app"
sys.path.insert(0, str(APP_PATH))

import lifepo4wered_supervisor

class FakeClock:
    def __init__(self) -> None:
        self.value = 100.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.value += seconds


class FakeProcess:
    next_pid = 500

    def __init__(self, events: list[str], name: str, *, exits_on_term: bool = True, status: int | None = None) -> None:
        self.events = events
        self.name = name
        self.exits_on_term = exits_on_term
        self.status = status
        self.pid = FakeProcess.next_pid
        FakeProcess.next_pid += 1

    def poll(self):
        return self.status

    def terminate(self) -> None:
        self.events.append(f"term:{self.name}")
        if self.exits_on_term:
            self.status = 0

    def kill(self) -> None:
        self.events.append(f"kill:{self.name}")
        self.status = -9

    def wait(self, timeout=None) -> int:
        self.events.append(f"reap:{self.name}")
        if self.status is None:
            raise TimeoutError
        return self.status


class SupervisorTestCase(unittest.TestCase):
    def make_supervisor(
        self,
        *,
        marker_path=None,
        runtime_nonce="runtime",
        daemon_process=None,
        lifecycle_process=None,
        controller_generation=1,
        spawn_daemon=None,
        spawn_lifecycle=None,
        read_pi_running=None,
        confirm_teardown=None,
        monotonic=None,
        sleep=None,
        replacement_values=(1,),
        controller_statuses=(None,),
        lifecycle_exits_on_term=True,
    ):
        if marker_path is None:
            temporary = tempfile.TemporaryDirectory()
            self.addCleanup(temporary.cleanup)
            marker_path = pathlib.Path(temporary.name) / "marker.json"
        if daemon_process is None:
            events: list[str] = []
            daemon_process = FakeProcess(events, "old-daemon")
            clock = FakeClock()
        else:
            events = daemon_process.events if hasattr(daemon_process, "events") else []
            clock = None
        if lifecycle_process is None:
            lifecycle_process = FakeProcess(events, "old-lifecycle", exits_on_term=lifecycle_exits_on_term)
        if spawn_daemon is None:
            values = iter(replacement_values)
            replacements: list[FakeProcess] = []

            def spawn_daemon():
                value = next(values)
                if isinstance(value, Exception):
                    events.append("start:daemon-failed")
                    raise value
                process = FakeProcess(events, f"daemon-{len(replacements) + 1}")
                process.pi_value = value
                replacements.append(process)
                events.append(f"start:{process.name}")
                return process
        else:
            replacements = []
        if spawn_lifecycle is None:
            controller_status_iter = iter(controller_statuses)
            controllers: list[tuple[int, int]] = []

            def spawn_lifecycle(process, generation):
                events.append(f"start:controller-{generation}")
                controllers.append((process.pid, generation))
                return FakeProcess(events, f"controller-{generation}", status=next(controller_status_iter))
        else:
            controllers = []
        if read_pi_running is None:
            read_pi_running = lambda process, _deadline: process.pi_value
        if confirm_teardown is None:
            confirm_teardown = lambda _deadline: False
        if monotonic is None and clock is not None:
            monotonic = clock.monotonic
        if sleep is None and clock is not None:
            sleep = clock.sleep
        kwargs = {}
        if monotonic is not None:
            kwargs["monotonic"] = monotonic
        if sleep is not None:
            kwargs["sleep"] = sleep
        supervisor = lifepo4wered_supervisor.RuntimeSupervisor(
            marker_path=marker_path,
            runtime_nonce=runtime_nonce,
            daemon_process=daemon_process,
            lifecycle_process=lifecycle_process,
            controller_generation=controller_generation,
            spawn_daemon=spawn_daemon,
            spawn_lifecycle=spawn_lifecycle,
            read_pi_running=read_pi_running,
            confirm_teardown=confirm_teardown,
            **kwargs,
        )
        return supervisor, events, daemon_process, lifecycle_process, replacements, controllers, clock


class RecoveryDecisionTests(SupervisorTestCase):
    def test_recovery_backoff_is_capped_after_exponential_prefix(self) -> None:
        self.assertEqual(
            [lifepo4wered_supervisor.recovery_retry_delay(attempt) for attempt in range(8)],
            [0, 1, 2, 4, 8, 10, 10, 10],
        )

    def test_controller_crash_uses_every_marker_phase_policy(self) -> None:
        now = 50.0
        cases = {
            "daemon_stop_requested": ("definitive", None),
            "daemon_stopped": ("definitive", None),
            "pi_zero_verified": ("definitive", None),
            "recovery_required": ("definitive", None),
            "host_request_inflight": ("watchdog", now),
            "host_accepted_unconfirmed": ("watchdog", 12.5),
            "host_outcome_ambiguous": ("watchdog", 12.5),
            "teardown_confirmed": ("teardown", None),
        }
        for phase, expected in cases.items():
            with self.subTest(phase=phase):
                marker = {"phase": phase, "phase_started": 12.5}
                self.assertEqual(
                    lifepo4wered_supervisor.recovery_decision(
                        origin="lifecycle",
                        status=1,
                        marker=marker,
                        now=now,
                    ),
                    expected,
                )

    def test_only_lifecycle_exit_75_and_76_have_unmarked_recovery_meaning(self) -> None:
        cases = (
            ("lifecycle", 75, ("definitive", None)),
            ("lifecycle", 76, ("watchdog", 50.0)),
            ("daemon", 75, ("definitive", None)),
            ("bridge", 75, ("defer", None)),
            ("lifecycle", 1, ("defer", None)),
        )
        for origin, status, expected in cases:
            with self.subTest(origin=origin, status=status):
                self.assertEqual(
                    lifepo4wered_supervisor.recovery_decision(
                        origin=origin,
                        status=status,
                        marker=None,
                        now=50.0,
                    ),
                    expected,
                )

    def test_unmarked_daemon_loss_reasserts_after_its_bounded_pi_probe(self) -> None:
        """An unmarked zero is restored as soon as its bounded PI probe proves it unsafe."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "old-daemon", status=0)
            lifecycle = FakeProcess(events, "lifecycle")
            replacements: list[FakeProcess] = []
            recovery_times: list[float] = []
            teardown_checks: list[float] = []

            def read_pi(process, deadline):
                if process is daemon:
                    clock.value = min(deadline, clock.monotonic() + 2.0)
                    return 0
                return 1

            def confirm_teardown(_deadline):
                teardown_checks.append(clock.monotonic())
                return clock.monotonic() >= 105.2

            def spawn_daemon():
                recovery_times.append(clock.monotonic())
                replacement = FakeProcess(events, "replacement-daemon")
                replacement.pi_value = 1
                replacements.append(replacement)
                return replacement

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=lambda _daemon, _generation: FakeProcess(events, "replacement-lifecycle"),
                read_pi_running=read_pi,
                confirm_teardown=confirm_teardown,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._read_pi = read_pi
            launcher._confirm_teardown = confirm_teardown

            with patch.object(lifepo4wered_supervisor.time, "monotonic", clock.monotonic):
                self.assertTrue(launcher._handle_loss("daemon", 0))

        self.assertEqual(recovery_times, [102.0])
        self.assertEqual([process.name for process in replacements], ["replacement-daemon"])
        self.assertTrue(all(check <= 105.0 for check in teardown_checks))

    def test_live_controller_with_an_expired_pi_zero_marker_is_recovered(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "old-daemon", status=0)
            lifecycle = FakeProcess(events, "stalled-lifecycle")
            replacements: list[FakeProcess] = []

            def spawn_daemon():
                replacement = FakeProcess(events, "replacement-daemon")
                replacement.pi_value = 1
                replacements.append(replacement)
                events.append("start:replacement-daemon")
                return replacement

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=lambda _daemon, _generation: FakeProcess(events, "replacement-lifecycle"),
                read_pi_running=lambda process, _deadline: process.pi_value,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            supervisor.marker_store.write("pi_zero_verified", phase_started=90.0)
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._confirm_teardown = lambda _deadline: False

            with patch.object(lifepo4wered_supervisor.time, "monotonic", clock.monotonic):
                self.assertTrue(launcher._handle_loss("daemon", 0))

        self.assertEqual([process.name for process in replacements], ["replacement-daemon"])
        self.assertIn("term:stalled-lifecycle", events)
        self.assertIn("start:replacement-daemon", events)

    def test_expected_daemon_exit_waits_through_each_controller_owned_phase(self) -> None:
        for phase in (
            "daemon_stop_requested",
            "daemon_stopped",
            "pi_zero_verified",
            "pi_running_reasserted",
            "host_request_inflight",
        ):
            with self.subTest(phase=phase):
                self.assertEqual(
                    lifepo4wered_supervisor.recovery_decision(
                        origin="daemon",
                        status=1,
                        marker={"phase": phase, "phase_started": 12.5},
                        now=50.0,
                    ),
                    ("await_controller", None),
                )


class RecoveryLoopTests(SupervisorTestCase):

    def test_recovery_terms_reaps_children_and_verifies_pi_before_controller(self) -> None:
        supervisor, events, _daemon, _lifecycle, replacements, controllers, _clock = self.make_supervisor(
            confirm_teardown=lambda _deadline: False
        )
        supervisor.marker_store.write("recovery_required", phase_started=10)

        self.assertEqual(supervisor.recover(), "recovered")
        self.assertEqual(
            events,
            [
                "term:old-lifecycle",
                "reap:old-lifecycle",
                "term:old-daemon",
                "reap:old-daemon",
                "start:daemon-1",
                "start:controller-2",
            ],
        )
        self.assertEqual(controllers, [(replacements[0].pid, 2)])
        self.assertFalse(supervisor.marker_store.path.exists())

    def test_kills_lifecycle_after_cleanup_grace_and_reaps_before_daemon(self) -> None:
        supervisor, events, _daemon, _lifecycle, _replacements, _controllers, clock = self.make_supervisor(
            confirm_teardown=lambda _deadline: False,
            lifecycle_exits_on_term=False,
        )

        self.assertEqual(supervisor.recover(), "recovered")
        self.assertLess(events.index("kill:old-lifecycle"), events.index("term:old-daemon"))
        self.assertLess(events.index("reap:old-lifecycle"), events.index("term:old-daemon"))
        self.assertGreaterEqual(sum(clock.sleeps), 6.0)

    def test_teardown_confirmed_during_controller_cleanup_cancels_daemon_recovery(self) -> None:
        checks = 0

        def confirm(_deadline):
            nonlocal checks
            checks += 1
            return checks >= 2

        supervisor, events, _daemon, _lifecycle, replacements, controllers, _clock = self.make_supervisor(
            confirm_teardown=confirm,
            lifecycle_exits_on_term=False,
        )

        self.assertEqual(supervisor.recover(), "teardown_confirmed")
        self.assertNotIn("term:old-daemon", events)
        self.assertEqual(replacements, [])
        self.assertEqual(controllers, [])

    def test_marker_written_while_reaping_controller_starts_its_own_watchdog(self) -> None:
        """A post-stop host-acceptance marker must delay replacement recovery."""
        supervisor, events, _daemon, lifecycle, replacements, controllers, clock = self.make_supervisor(
            confirm_teardown=lambda _deadline: clock.monotonic() >= 102.0,
        )
        supervisor.marker_store.write("daemon_stop_requested", phase_started=99.0)
        original_wait = lifecycle.wait

        def write_host_acceptance_after_reap(timeout=None):
            result = original_wait(timeout)
            supervisor.marker_store.write(
                "host_accepted_unconfirmed",
                phase_started=clock.monotonic(),
            )
            return result

        lifecycle.wait = write_host_acceptance_after_reap

        self.assertEqual(supervisor.recover(), "teardown_confirmed")
        self.assertGreaterEqual(clock.monotonic(), 102.0)
        self.assertNotIn("term:old-daemon", events)
        self.assertEqual(replacements, [])
        self.assertEqual(controllers, [])

    def test_lost_inflight_request_starts_watchdog_when_recovery_takes_ownership(self) -> None:
        supervisor, events, _daemon, _lifecycle, replacements, controllers, clock = self.make_supervisor(
            confirm_teardown=lambda _deadline: clock.monotonic() >= 107.0,
        )
        supervisor.marker_store.write("host_request_inflight", phase_started=90.0)
        clock.value = 105.0

        self.assertEqual(supervisor.recover(), "teardown_confirmed")
        self.assertGreaterEqual(clock.monotonic(), 107.0)
        self.assertNotIn("term:old-daemon", events)
        self.assertEqual(replacements, [])
        self.assertEqual(controllers, [])

    def test_launcher_keeps_one_inflight_watchdog_deadline_across_recovery(self) -> None:
        supervisor, _events, _daemon, _lifecycle, _replacements, _controllers, clock = self.make_supervisor(
            confirm_teardown=lambda _deadline: False,
        )
        supervisor.marker_store.write("host_request_inflight", phase_started=90.0)
        clock.value = 105.0
        launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
        launcher.supervisor = supervisor

        self.assertTrue(launcher._perform_recovery("watchdog", 105.0))
        self.assertLess(clock.monotonic(), 110.1)

    def test_replacement_probe_receives_its_remaining_deadline(self) -> None:
        deadlines: list[float] = []

        def read_pi_running(process, deadline):
            deadlines.append(deadline)
            return process.pi_value

        supervisor, events, _daemon, _lifecycle, _replacements, _controllers, _clock = self.make_supervisor(
            confirm_teardown=lambda _deadline: False,
            read_pi_running=read_pi_running,
        )
        candidate = FakeProcess(events, "candidate")
        candidate.pi_value = 1

        self.assertTrue(supervisor._replacement_is_ready(candidate))
        self.assertEqual(deadlines, [105.0])

    def test_failed_replacement_is_cleaned_before_retry_and_backoff(self) -> None:
        supervisor, events, _daemon, _lifecycle, replacements, controllers, clock = self.make_supervisor(
            confirm_teardown=lambda _deadline: False,
            replacement_values=(0, 1),
        )

        self.assertEqual(supervisor.recover(), "recovered")
        self.assertIn("term:daemon-1", events)
        self.assertLess(events.index("reap:daemon-1"), events.index("start:daemon-2"))
        self.assertEqual(controllers, [(replacements[1].pid, 2)])
        self.assertIn(1.0, clock.sleeps)

    def test_failed_replacement_spawn_is_retried(self) -> None:
        supervisor, events, _daemon, _lifecycle, replacements, controllers, clock = (
            self.make_supervisor(
                confirm_teardown=lambda _deadline: False,
                replacement_values=(OSError("spawn failed"), 1),
            )
        )

        self.assertEqual(supervisor.recover(), "recovered")
        self.assertEqual(events.count("start:daemon-failed"), 1)
        self.assertEqual(controllers, [(replacements[0].pid, 2)])
        self.assertIn(1.0, clock.sleeps)

    def test_controller_retry_keeps_the_verified_replacement_daemon_running(self) -> None:
        supervisor, events, _daemon, _lifecycle, replacements, controllers, clock = self.make_supervisor(
            confirm_teardown=lambda _deadline: False,
            replacement_values=(1, 1),
            controller_statuses=(1, None),
        )

        self.assertEqual(supervisor.recover(), "recovered")
        self.assertEqual([event for event in events if event.startswith("start:daemon-")], ["start:daemon-1"])
        self.assertNotIn("term:daemon-1", events)
        self.assertEqual(controllers, [(replacements[0].pid, 2), (replacements[0].pid, 2)])
        self.assertIn(1.0, clock.sleeps)

    def test_controller_retry_replaces_a_daemon_lost_during_backoff(self) -> None:
        """A second controller must never be accepted for a dead first daemon PID."""
        supervisor, events, daemon, _lifecycle, replacements, controllers, clock = self.make_supervisor(
            confirm_teardown=lambda _deadline: False,
            replacement_values=(1,),
            controller_statuses=(1, None),
        )
        daemon.pi_value = 1
        original_sleep = clock.sleep

        def lose_daemon_during_retry(seconds):
            original_sleep(seconds)
            if seconds >= 1.0:
                daemon.status = 42
                daemon.pi_value = 0

        supervisor._sleep = lose_daemon_during_retry

        self.assertEqual(supervisor.recover(), "recovered")
        self.assertEqual(controllers[:1], [(daemon.pid, 2)])
        self.assertNotIn((daemon.pid, 2), controllers[1:])
        self.assertEqual(len(replacements), 1)
        self.assertEqual(controllers[-1], (replacements[0].pid, 3))
        self.assertIn("reap:old-daemon", events)

    def test_watchdog_uses_phase_timestamp_as_its_single_deadline(self) -> None:
        deadlines: list[float] = []
        supervisor, _events, _daemon, _lifecycle, _replacements, _controllers, clock = self.make_supervisor(
            confirm_teardown=lambda deadline: deadlines.append(deadline) or False
        )

        self.assertFalse(supervisor.watch_for_teardown(watchdog_started=98.0))
        self.assertEqual(set(deadlines), {103.0})
        self.assertAlmostEqual(clock.monotonic(), 103.0)

    def test_retry_sleep_is_truncated_to_supervisor_stop_budget(self) -> None:
        supervisor, _events, _daemon, _lifecycle, _replacements, _controllers, clock = (
            self.make_supervisor(confirm_teardown=lambda _deadline: False)
        )
        supervisor.stop_deadline = clock.monotonic() + 0.25

        self.assertTrue(supervisor._sleep_bounded(10.0))
        self.assertEqual(clock.sleeps, [0.25])
class LauncherLossTests(SupervisorTestCase):
    def test_external_stop_retains_zero_only_for_a_fresh_vendor_handoff(self) -> None:
        """An unmarked systemd-style stop must reassert PI_RUNNING despite identical teardown evidence."""
        for marked in (False, True):
            with self.subTest(marked=marked), tempfile.TemporaryDirectory() as directory:
                marker_path = pathlib.Path(directory) / "marker.json"
                handoff_path = pathlib.Path(directory) / "ups-handoff.json"
                events: list[str] = []
                clock = FakeClock()
                daemon = FakeProcess(events, "daemon")
                daemon.pi_value = 0
                replacements: list[FakeProcess] = []

                def spawn_daemon():
                    replacement = FakeProcess(events, "replacement-daemon")
                    replacement.pi_value = 1
                    replacements.append(replacement)
                    return replacement

                supervisor, *_ = self.make_supervisor(
                    marker_path=marker_path,
                    daemon_process=daemon,
                    lifecycle_process=FakeProcess(events, "lifecycle"),
                    spawn_daemon=spawn_daemon,
                    spawn_lifecycle=lambda _daemon, _generation: FakeProcess(events, "replacement-lifecycle"),
                    read_pi_running=lambda process, _deadline: process.pi_value,
                    confirm_teardown=lambda _deadline: True,
                    monotonic=clock.monotonic,
                    sleep=clock.sleep,
                )
                launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
                launcher.runtime_nonce = "runtime"
                launcher.supervisor = supervisor
                launcher._read_pi = lambda process, _deadline: process.pi_value
                launcher._confirm_teardown = lambda _deadline: True
                launcher.external_signal = signal.SIGTERM
                launcher.deferred_status = 128 + signal.SIGTERM
                launcher.ups_handoff_store = lifepo4wered_supervisor.UpsShutdownHandoffStore(
                    path=handoff_path,
                    runtime_nonce="runtime",
                    daemon_pid=daemon.pid,
                )
                if marked:
                    handoff_path.write_text(
                        json.dumps(
                            {
                                "schema_version": 1,
                                "runtime_nonce": "runtime",
                                "daemon_pid": daemon.pid,
                                "handoff_started": 99.0,
                            }
                        ),
                        encoding="utf-8",
                    )

                self.assertTrue(launcher._handle_external_stop())
                self.assertEqual(launcher.teardown_confirmed, marked)
                self.assertEqual(len(replacements), 0 if marked else 1)
                self.assertEqual(
                    launcher.supervisor.daemon_process.pi_value,
                    0 if marked else 1,
                )

    def test_bridge_retry_reclassifies_a_daemon_exit_during_backoff(self) -> None:
        """A worker retry must not leave a concurrent daemon loss for cleanup to hide."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            daemon = FakeProcess(events, "daemon")
            daemon.pi_value = 1

            class LossDuringBackoffClock(FakeClock):
                def __init__(self) -> None:
                    super().__init__()
                    self.lost = False

                def sleep(self, seconds: float) -> None:
                    super().sleep(seconds)
                    if not self.lost:
                        self.lost = True
                        daemon.status = 41
                        daemon.pi_value = 0

            clock = LossDuringBackoffClock()
            replacements: list[FakeProcess] = []

            def spawn_daemon():
                replacement = FakeProcess(events, "replacement-daemon")
                replacement.pi_value = 1
                replacements.append(replacement)
                return replacement

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=FakeProcess(events, "lifecycle"),
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=lambda _daemon, generation: FakeProcess(events, f"lifecycle-{generation}"),
                read_pi_running=lambda process, _deadline: process.pi_value,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._confirm_teardown = lambda _deadline: False
            launcher._read_pi = lambda process, _deadline: process.pi_value
            launcher.mqtt_worker_restart_attempts["bridge"] = 1
            launcher._spawn_bridge = lambda: self.fail("bridge restart must wait for daemon attribution")

            with patch.object(lifepo4wered_supervisor.time, "monotonic", clock.monotonic):
                self.assertFalse(launcher._handle_loss("bridge", 17))

        self.assertEqual(launcher.deferred_status, 41)
        self.assertEqual([process.name for process in replacements], ["replacement-daemon"])
        self.assertEqual(replacements[0].pi_value, 1)

    def test_bridge_retry_retries_after_a_transient_pi_read_during_backoff(self) -> None:
        """A transient PI probe failure must be rechecked before the worker is abandoned."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "daemon")
            daemon.pi_value = 1
            reads = 0

            def read_pi(process, _deadline):
                nonlocal reads
                reads += 1
                if reads == 2:
                    raise RuntimeError("transient PI_RUNNING read failure")
                return process.pi_value

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=FakeProcess(events, "lifecycle"),
                spawn_daemon=lambda: self.fail("a verified daemon must not be replaced"),
                spawn_lifecycle=lambda _daemon, _generation: self.fail("controller restart is not expected"),
                read_pi_running=read_pi,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._confirm_teardown = lambda _deadline: False
            launcher._read_pi = read_pi
            launcher.mqtt_worker_restart_attempts["bridge"] = 1
            restarted_bridges: list[FakeProcess] = []

            def spawn_bridge():
                bridge = FakeProcess(events, "replacement-bridge")
                restarted_bridges.append(bridge)
                return bridge

            launcher._spawn_bridge = spawn_bridge

            self.assertTrue(launcher._handle_loss("bridge", 17))

        self.assertEqual([bridge.name for bridge in restarted_bridges], ["replacement-bridge"])
        self.assertIsNone(launcher.deferred_status)
        self.assertGreaterEqual(reads, 3)

    def test_cleanup_reaps_the_final_replacement_after_repeated_unknown_post_kill_reads(self) -> None:
        """Cleanup must not finish with its final PI_RUNNING reassertion daemon still alive."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            old_daemon = FakeProcess(events, "old-daemon")
            old_daemon.pi_value = 0
            replacements: list[FakeProcess] = []
            controllers: list[FakeProcess] = []
            post_kill_reads = 0

            def spawn_daemon():
                replacement = FakeProcess(events, f"replacement-daemon-{len(replacements) + 1}")
                replacement.pi_value = 1
                replacements.append(replacement)
                return replacement

            def spawn_lifecycle(_daemon, generation):
                controller = FakeProcess(events, f"replacement-controller-{generation}")
                controllers.append(controller)
                return controller

            def read_pi(process, _deadline):
                nonlocal post_kill_reads
                if process.poll() is None:
                    return 1
                post_kill_reads += 1
                if post_kill_reads % 2:
                    raise RuntimeError("post-kill PI_RUNNING read failed")
                return 0

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=old_daemon,
                lifecycle_process=FakeProcess(events, "lifecycle"),
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=spawn_lifecycle,
                read_pi_running=read_pi,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._read_pi = read_pi
            launcher._confirm_teardown = lambda _deadline: False

            with patch.object(lifepo4wered_supervisor.time, "monotonic", clock.monotonic):
                launcher._cleanup()

        self.assertEqual(len(replacements), lifepo4wered_supervisor.CLEANUP_REASSERTION_ATTEMPTS + 1)
        self.assertTrue(all(process.poll() is not None for process in replacements))
        self.assertTrue(all(f"reap:{process.name}" in events for process in replacements))
        self.assertTrue(all(process.poll() is not None for process in controllers))

    def test_cleanup_reasserts_again_after_stopping_the_replacement_controller_flips_pi_zero(self) -> None:
        """No replacement controller may invalidate cleanup's last PI_RUNNING verification."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            pi_state = {"value": 0}
            old_daemon = FakeProcess(events, "old-daemon")
            old_daemon.pi_value = 0
            old_controller = FakeProcess(events, "old-controller")
            replacements: list[FakeProcess] = []

            def spawn_daemon():
                replacement = FakeProcess(events, f"replacement-daemon-{len(replacements) + 1}")
                replacement.pi_value = 1
                pi_state["value"] = 1
                replacements.append(replacement)
                return replacement

            def spawn_lifecycle(_daemon, generation):
                controller = FakeProcess(events, f"replacement-controller-{generation}")
                original_terminate = controller.terminate

                def terminate() -> None:
                    pi_state["value"] = 0
                    original_terminate()

                controller.terminate = terminate
                return controller

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=old_daemon,
                lifecycle_process=old_controller,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=spawn_lifecycle,
                read_pi_running=lambda _process, _deadline: pi_state["value"],
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._confirm_teardown = lambda _deadline: False
            launcher._read_pi = lambda _process, _deadline: pi_state["value"]

            launcher._cleanup()

        self.assertEqual(len(replacements), 2)
        self.assertEqual(pi_state["value"], 1)

    def test_cleanup_reasserts_pi_after_a_real_worker_flips_state_after_a_live_read(self) -> None:
        """Cleanup must not trust PI_RUNNING read while the original daemon can still run."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            pi_path = pathlib.Path(directory) / "pi-running"
            pi_path.write_text("1", encoding="utf-8")
            child_code = (
                "import pathlib, signal, sys, time\n"
                "state = pathlib.Path(sys.argv[1])\n"
                "ready = pathlib.Path(sys.argv[2])\n"
                "replacement_started = pathlib.Path(sys.argv[3])\n"
                "def stop(_signum, _frame):\n"
                "    if not replacement_started.exists():\n"
                "        state.write_text('0', encoding='utf-8')\n"
                "    raise SystemExit(0)\n"
                "signal.signal(signal.SIGTERM, stop)\n"
                "ready.write_text('ready', encoding='utf-8')\n"
                "while True:\n"
                "    time.sleep(1)\n"
            )
            replacement_code = (
                "import pathlib, sys, time\n"
                "pathlib.Path(sys.argv[1]).write_text('1', encoding='utf-8')\n"
                "while True:\n"
                "    time.sleep(1)\n"
            )
            daemon_ready = pathlib.Path(directory) / "daemon-ready"
            bridge_ready = pathlib.Path(directory) / "bridge-ready"
            replacement_started = pathlib.Path(directory) / "replacement-started"
            daemon = subprocess.Popen(
                [sys.executable, "-c", child_code, str(pi_path), str(daemon_ready), str(replacement_started)]
            )
            lifecycle = subprocess.Popen([sys.executable, "-c", "import time\nwhile True: time.sleep(1)\n"])
            bridge = subprocess.Popen(
                [sys.executable, "-c", child_code, str(pi_path), str(bridge_ready), str(replacement_started)]
            )
            replacements: list[subprocess.Popen[str]] = []
            controllers: list[subprocess.Popen[str]] = []
            read_states: list[tuple[bool, int]] = []
            try:
                deadline = time.monotonic() + 2
                while not (daemon_ready.exists() and bridge_ready.exists()) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(daemon_ready.exists() and bridge_ready.exists())

                def spawn_daemon():
                    replacement_started.write_text("yes", encoding="utf-8")
                    replacement = subprocess.Popen([sys.executable, "-c", replacement_code, str(pi_path)])
                    replacements.append(replacement)
                    return replacement

                def spawn_lifecycle(_daemon, _generation):
                    controller = subprocess.Popen(
                        [sys.executable, "-c", "import time\nwhile True: time.sleep(1)\n"]
                    )
                    controllers.append(controller)
                    return controller

                def read_pi(process, _deadline):
                    value = int(pi_path.read_text(encoding="utf-8"))
                    read_states.append((process.poll() is None, value))
                    return value

                supervisor, *_ = self.make_supervisor(
                    marker_path=marker_path,
                    daemon_process=daemon,
                    lifecycle_process=lifecycle,
                    spawn_daemon=spawn_daemon,
                    spawn_lifecycle=spawn_lifecycle,
                    read_pi_running=read_pi,
                    confirm_teardown=lambda _deadline: False,
                )
                launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
                launcher.supervisor = supervisor
                launcher.bridge_process = bridge
                launcher._read_pi = read_pi
                launcher._confirm_teardown = lambda _deadline: False

                launcher._cleanup()

                self.assertEqual(read_states[0], (False, 0))
                self.assertEqual(len(replacements), 1)
                self.assertEqual(pi_path.read_text(encoding="utf-8"), "1")
                self.assertIsNotNone(replacements[0].poll())
            finally:
                for process in (daemon, lifecycle, bridge, *replacements, *controllers):
                    if process.poll() is None:
                        process.kill()
                    process.wait()

    def test_cleanup_recovers_from_real_pi_read_failure_before_force_stopping_daemon(self) -> None:
        """An unreadable cleanup state is ambiguous, not proof PI_RUNNING stayed set."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            pi_path = pathlib.Path(directory) / "pi-running"
            child_code = "import time\nwhile True:\n    time.sleep(1)\n"
            daemon = subprocess.Popen([sys.executable, "-c", child_code])
            lifecycle = subprocess.Popen([sys.executable, "-c", child_code])
            replacements: list[subprocess.Popen[str]] = []
            controllers: list[subprocess.Popen[str]] = []
            read_attempts = 0

            def spawn_daemon():
                replacement = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        "import pathlib, sys, time\npathlib.Path(sys.argv[1]).write_text('1')\nwhile True:\n    time.sleep(1)\n",
                        str(pi_path),
                    ]
                )
                replacements.append(replacement)
                return replacement

            def spawn_lifecycle(_daemon, _generation):
                controller = subprocess.Popen([sys.executable, "-c", child_code])
                controllers.append(controller)
                return controller

            def read_pi(process, _deadline):
                nonlocal read_attempts
                if process is daemon:
                    read_attempts += 1
                    if read_attempts == 1:
                        raise RuntimeError("simulated PI_RUNNING read failure")
                    return 0
                return int(pi_path.read_text(encoding="utf-8"))

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=spawn_lifecycle,
                read_pi_running=read_pi,
                confirm_teardown=lambda _deadline: False,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._read_pi = read_pi
            launcher._confirm_teardown = lambda _deadline: False
            try:
                launcher._cleanup()
            finally:
                for process in (daemon, lifecycle, *replacements, *controllers):
                    if process.poll() is None:
                        process.kill()
                    process.wait()

            self.assertEqual(read_attempts, 1)
            self.assertEqual(len(replacements), 1)
            self.assertEqual(pi_path.read_text(encoding="utf-8"), "1")
            self.assertIsNotNone(replacements[0].poll())
            self.assertEqual(len(controllers), 1)
            self.assertIsNotNone(controllers[0].poll())

    def test_run_retries_initial_lifecycle_and_bridge_spawn_failures(self) -> None:
        """Initial optional-worker spawn errors must not abandon a verified daemon."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            daemon = FakeProcess(events, "daemon")
            daemon.pi_value = 1
            inspected = threading.Event()
            finish = threading.Event()
            result: dict[str, object] = {}

            class BridgeAfterInspection(FakeProcess):
                def __init__(self) -> None:
                    super().__init__(events, "replacement-bridge")
                    self.poll_calls = 0

                def poll(self):
                    self.poll_calls += 1
                    if self.poll_calls == 1:
                        return None
                    inspected.set()
                    if finish.wait(timeout=5):
                        launcher.supervisor.marker_store.write("teardown_confirmed")
                        self.status = 0
                        return self.status
                    return None

            class TestLauncher(lifepo4wered_supervisor.Launcher):
                def _spawn_daemon(self):
                    return daemon

                def _spawn_lifecycle(self, _daemon, _generation):
                    lifecycle_attempts.append(1)
                    if len(lifecycle_attempts) == 1:
                        raise OSError("initial lifecycle spawn failure")
                    return FakeProcess(events, "lifecycle")

                def _spawn_bridge(self):
                    bridge_attempts.append(1)
                    if len(bridge_attempts) == 1:
                        raise OSError("initial bridge spawn failure")
                    return BridgeAfterInspection()

                def _read_pi(self, process, _deadline):
                    return process.pi_value

                def _confirm_teardown(self, _deadline):
                    return False

            lifecycle_attempts: list[int] = []
            bridge_attempts: list[int] = []
            launcher = TestLauncher(SimpleNamespace(marker_path=marker_path))

            def launch() -> None:
                try:
                    result["status"] = launcher.run()
                except BaseException as error:  # pragma: no cover - asserted below
                    result["error"] = error

            with patch.object(lifepo4wered_supervisor.signal, "signal"), patch.object(
                lifepo4wered_supervisor,
                "recovery_retry_delay",
                return_value=0.0,
            ):
                thread = threading.Thread(target=launch)
                thread.start()
                try:
                    self.assertTrue(inspected.wait(timeout=2), result)
                    self.assertNotIn("error", result)
                    self.assertEqual(lifecycle_attempts, [1, 1])
                    self.assertEqual(bridge_attempts, [1, 1])
                    self.assertIsNone(daemon.poll())
                    self.assertEqual(daemon.pi_value, 1)
                finally:
                    finish.set()
                    thread.join(timeout=5)

            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", result)
            self.assertEqual(result.get("status"), 0)

    def test_run_retries_a_transient_initial_daemon_spawn_and_reasserts_pi_running(self) -> None:
        """A first Popen failure must use normal recovery rather than abandon the board."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            daemon_attempts: list[int] = []
            pi_reads: list[int] = []

            class TeardownBridge(FakeProcess):
                def __init__(self) -> None:
                    super().__init__(events, "bridge")
                    self.poll_calls = 0

                def poll(self):
                    self.poll_calls += 1
                    if self.poll_calls == 1:
                        return None
                    launcher.supervisor.marker_store.write("teardown_confirmed")
                    self.status = 0
                    return self.status

            class TestLauncher(lifepo4wered_supervisor.Launcher):
                def _spawn_daemon(self):
                    daemon_attempts.append(1)
                    if len(daemon_attempts) == 1:
                        raise OSError("transient initial daemon spawn failure")
                    daemon = FakeProcess(events, "daemon")
                    daemon.pi_value = 1
                    return daemon

                def _spawn_lifecycle(self, _daemon, _generation):
                    return FakeProcess(events, "lifecycle")

                def _spawn_bridge(self):
                    return TeardownBridge()

                def _read_pi(self, process, _deadline):
                    pi_reads.append(process.pi_value)
                    return process.pi_value

                def _confirm_teardown(self, _deadline):
                    return False

            launcher = TestLauncher(SimpleNamespace(marker_path=marker_path))
            try:
                with patch.object(lifepo4wered_supervisor.signal, "signal"), patch.object(
                    lifepo4wered_supervisor,
                    "recovery_retry_delay",
                    return_value=0.0,
                ):
                    result: object = launcher.run()
            except BaseException as error:
                result = error

        self.assertEqual(result, 0)
        self.assertEqual(daemon_attempts, [1, 1])
        self.assertIn(1, pi_reads)

    def test_sigterm_during_initial_popen_failures_waits_for_verified_pi_running(self) -> None:
        """A pre-supervisor stop cannot make the launcher exit before it has made the board safe."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            daemon_attempts: list[int] = []
            pi_reads: list[int] = []
            daemon = FakeProcess(events, "daemon")
            daemon.pi_value = 1

            class TestLauncher(lifepo4wered_supervisor.Launcher):
                def _spawn_daemon(self):
                    daemon_attempts.append(1)
                    if len(daemon_attempts) == 1:
                        self._set_signal(signal.SIGTERM, None)
                    if len(daemon_attempts) < 4:
                        raise OSError("initial Popen failure")
                    return daemon

                def _spawn_lifecycle(self, _daemon, _generation):
                    return FakeProcess(events, "lifecycle")

                def _spawn_bridge(self):
                    return FakeProcess(events, "bridge")

                def _read_pi(self, process, _deadline):
                    pi_reads.append(process.pi_value)
                    return process.pi_value

                def _confirm_teardown(self, _deadline):
                    return False

            launcher = TestLauncher(SimpleNamespace(marker_path=marker_path, stop_budget=30.0))
            with patch.object(lifepo4wered_supervisor.signal, "signal"), patch.object(
                lifepo4wered_supervisor,
                "recovery_retry_delay",
                return_value=0.0,
            ):
                status = launcher.run()

        self.assertEqual(status, 128 + signal.SIGTERM)
        self.assertEqual(daemon_attempts, [1, 1, 1, 1])
        self.assertIn(1, pi_reads)
        self.assertEqual(daemon.pi_value, 1)

    def test_missing_mqtt_configuration_retries_without_stopping_a_verified_daemon(self) -> None:
        """A failing MQTT resolver is an isolated worker failure, not a power-supervision failure."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            marker_path = root / "marker.json"
            resolver_attempts = root / "resolver-attempts"
            resolver = root / "missing-mqtt.py"
            resolver.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, time\n"
                f"path = pathlib.Path({str(resolver_attempts)!r})\n"
                "count = int(path.read_text()) + 1 if path.exists() else 1\n"
                "path.write_text(str(count))\n"
                "time.sleep(0.02)\n"
                "raise SystemExit(1)\n",
                encoding="utf-8",
            )
            resolver.chmod(0o755)
            events: list[str] = []
            pi_reads: list[int] = []
            daemon = FakeProcess(events, "daemon")
            daemon.pi_value = 1
            result: dict[str, object] = {}

            class TestLauncher(lifepo4wered_supervisor.Launcher):
                def _spawn_daemon(self):
                    return daemon

                def _read_pi(self, process, _deadline):
                    pi_reads.append(process.pi_value)
                    return process.pi_value

                def _confirm_teardown(self, _deadline):
                    return False

            launcher = TestLauncher(
                SimpleNamespace(
                    marker_path=marker_path,
                    stop_budget=30.0,
                    mqtt_config_program=str(resolver),
                    startup_config_program="",
                    mqtt_host="unused",
                    mqtt_port=1883,
                    mqtt_username="",
                    mqtt_password="",
                    mqtt_tls=False,
                    discovery_prefix="homeassistant",
                    topic_prefix="lifepo4wered",
                    device_name="LiFePO4wered Pi",
                    device_identifier="lifepo4wered_pi",
                    log_level="INFO",
                    poll_interval=30,
                    include_variables="",
                )
            )

            def launch() -> None:
                try:
                    result["status"] = launcher.run()
                except BaseException as error:  # pragma: no cover - asserted below
                    result["error"] = error

            with patch.object(lifepo4wered_supervisor.signal, "signal"):
                thread = threading.Thread(target=launch)
                thread.start()
                try:
                    deadline = time.monotonic() + 3.0
                    while not resolver_attempts.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                finally:
                    launcher._set_signal(signal.SIGTERM, None)
                    thread.join(timeout=5)

            self.assertFalse(thread.is_alive(), result)
            self.assertNotIn("error", result)
            self.assertTrue(resolver_attempts.exists(), result)
            self.assertGreaterEqual(int(resolver_attempts.read_text(encoding="utf-8")), 1)
            self.assertIn(1, pi_reads)
            self.assertEqual(daemon.pi_value, 1)
            self.assertEqual(result.get("status"), 128 + signal.SIGTERM)

    def test_active_marker_bridge_failure_recovers_and_restarts_without_poisoning_exit_status(self) -> None:
        """A failed bridge cannot turn a completed transition recovery into launcher exit."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            old_daemon = FakeProcess(events, "old-daemon")
            old_daemon.pi_value = 1
            replacement = FakeProcess(events, "replacement-daemon")
            replacement.pi_value = 1
            inspected = threading.Event()
            finish = threading.Event()
            result: dict[str, object] = {}

            class FailingBridge(FakeProcess):
                def __init__(self) -> None:
                    super().__init__(events, "failed-bridge")
                    self.poll_calls = 0

                def poll(self):
                    self.poll_calls += 1
                    if self.poll_calls == 1:
                        return None
                    launcher.supervisor.marker_store.write("daemon_stop_requested")
                    self.status = 42
                    return self.status

            class BridgeAfterInspection(FakeProcess):
                def __init__(self) -> None:
                    super().__init__(events, "replacement-bridge")
                    self.poll_calls = 0

                def poll(self):
                    self.poll_calls += 1
                    if self.poll_calls == 1:
                        return None
                    inspected.set()
                    if finish.wait(timeout=5):
                        launcher.supervisor.marker_store.write("teardown_confirmed")
                        self.status = 0
                        return self.status
                    return None

            class TestLauncher(lifepo4wered_supervisor.Launcher):
                def _spawn_daemon(self):
                    daemon_attempts.append(1)
                    return old_daemon if len(daemon_attempts) == 1 else replacement

                def _spawn_lifecycle(self, _daemon, generation):
                    return FakeProcess(events, f"lifecycle-{generation}")

                def _spawn_bridge(self):
                    bridge_attempts.append(1)
                    if len(bridge_attempts) == 1:
                        return FailingBridge()
                    return BridgeAfterInspection()

                def _read_pi(self, process, _deadline):
                    return process.pi_value

                def _confirm_teardown(self, _deadline):
                    return False

            daemon_attempts: list[int] = []
            bridge_attempts: list[int] = []
            launcher = TestLauncher(SimpleNamespace(marker_path=marker_path))

            def launch() -> None:
                try:
                    result["status"] = launcher.run()
                except BaseException as error:  # pragma: no cover - asserted below
                    result["error"] = error

            with patch.object(lifepo4wered_supervisor.signal, "signal"), patch.object(
                lifepo4wered_supervisor,
                "recovery_retry_delay",
                return_value=0.0,
            ):
                thread = threading.Thread(target=launch)
                thread.start()
                try:
                    self.assertTrue(inspected.wait(timeout=2), result)
                    self.assertNotIn("error", result)
                    self.assertEqual(daemon_attempts, [1, 1])
                    self.assertEqual(bridge_attempts, [1, 1])
                    self.assertIs(launcher.supervisor.daemon_process, replacement)
                    self.assertIsNone(replacement.poll())
                    self.assertEqual(replacement.pi_value, 1)
                    self.assertIsNone(launcher.deferred_status)
                finally:
                    finish.set()
                    thread.join(timeout=5)

            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", result)
            self.assertEqual(result.get("status"), 0)

    def test_failed_bridge_spawn_retries_without_stopping_the_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "daemon")
            daemon.pi_value = 1
            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=FakeProcess(events, "lifecycle"),
                spawn_daemon=lambda: self.fail("daemon restart is not expected"),
                spawn_lifecycle=lambda _daemon, _generation: self.fail("lifecycle restart is not expected"),
                read_pi_running=lambda process, _deadline: process.pi_value,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._read_pi = lambda process, _deadline: process.pi_value
            launcher._confirm_teardown = lambda _deadline: False
            attempts = 0

            def spawn_bridge():
                nonlocal attempts
                attempts += 1
                if attempts < 3:
                    raise OSError("temporary bridge spawn failure")
                return FakeProcess(events, "replacement-bridge")

            launcher._spawn_bridge = spawn_bridge

            self.assertTrue(launcher._restart_mqtt_worker("bridge"))

        self.assertEqual(attempts, 3)
        self.assertAlmostEqual(sum(clock.sleeps), 3.0)
        self.assertLessEqual(max(clock.sleeps), 0.05)
        self.assertIsNotNone(launcher.bridge_process)
        self.assertIsNone(daemon.poll())

    def test_worker_retry_uses_the_loss_deadline_across_all_pi_probes(self) -> None:
        """A delayed teardown after worker-side PI probes is rejected at the original T+5 boundary."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "old-daemon")
            daemon.pi_value = 0
            lifecycle = FakeProcess(events, "lifecycle")
            replacements: list[FakeProcess] = []
            recovery_times: list[float] = []
            teardown_checks: list[float] = []

            def read_pi(process, deadline):
                if process is daemon:
                    clock.value = min(deadline, clock.monotonic() + 2.0)
                    return 0
                return 1

            def confirm_teardown(_deadline):
                teardown_checks.append(clock.monotonic())
                return clock.monotonic() >= 105.2

            def spawn_daemon():
                recovery_times.append(clock.monotonic())
                replacement = FakeProcess(events, "replacement-daemon")
                replacement.pi_value = 1
                replacements.append(replacement)
                return replacement

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=lambda _daemon, _generation: FakeProcess(events, "replacement-lifecycle"),
                read_pi_running=read_pi,
                confirm_teardown=confirm_teardown,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._read_pi = read_pi
            launcher._confirm_teardown = confirm_teardown
            launcher._spawn_bridge = lambda: FakeProcess(events, "replacement-bridge")

            with patch.object(lifepo4wered_supervisor.time, "monotonic", clock.monotonic):
                self.assertTrue(launcher._restart_mqtt_worker_after_loss("bridge", 17))

        self.assertEqual(recovery_times, [105.0])
        self.assertEqual([process.name for process in replacements], ["replacement-daemon"])
        self.assertTrue(all(check <= 105.0 for check in teardown_checks))

    def test_worker_loss_records_time_before_its_first_daemon_probe(self) -> None:
        """The pre-retry PI probe cannot give an unmarked worker loss a second timeout window."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "old-daemon")
            daemon.pi_value = 0
            lifecycle = FakeProcess(events, "lifecycle")
            replacements: list[FakeProcess] = []
            recovery_times: list[float] = []
            teardown_checks: list[float] = []

            def read_pi(process, deadline):
                if process is daemon:
                    clock.value = min(deadline, clock.monotonic() + 2.0)
                    return 0
                return 1

            def confirm_teardown(_deadline):
                teardown_checks.append(clock.monotonic())
                return clock.monotonic() >= 105.2

            def spawn_daemon():
                recovery_times.append(clock.monotonic())
                replacement = FakeProcess(events, "replacement-daemon")
                replacement.pi_value = 1
                replacements.append(replacement)
                return replacement

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=lambda _daemon, _generation: FakeProcess(events, "replacement-lifecycle"),
                read_pi_running=read_pi,
                confirm_teardown=confirm_teardown,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._read_pi = read_pi
            launcher._confirm_teardown = confirm_teardown
            launcher._spawn_bridge = lambda: FakeProcess(events, "replacement-bridge")

            with patch.object(lifepo4wered_supervisor.time, "monotonic", clock.monotonic):
                self.assertFalse(launcher._handle_loss("bridge", 17))

        self.assertEqual(recovery_times, [105.0])
        self.assertEqual([process.name for process in replacements], ["replacement-daemon"])
        self.assertTrue(all(check <= 105.0 for check in teardown_checks))

    def test_bridge_backoff_enforces_a_transition_deadline_before_its_max_delay(self) -> None:
        """A bridge retry must not postpone controller-owned recovery past five seconds."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []

            class TransitionClock(FakeClock):
                def __init__(self) -> None:
                    super().__init__()
                    self.transition_started = False
                    self.start_transition = None

                def sleep(self, seconds: float) -> None:
                    end = self.value + seconds
                    if not self.transition_started and self.value < 101.0 <= end:
                        self.value = 101.0
                        self.transition_started = True
                        assert self.start_transition is not None
                        self.start_transition()
                    self.sleeps.append(seconds)
                    self.value = end

            clock = TransitionClock()
            old_daemon = FakeProcess(events, "old-daemon")
            old_daemon.pi_value = 1
            lifecycle = FakeProcess(events, "lifecycle")
            replacements: list[FakeProcess] = []
            recovery_times: list[float] = []

            def spawn_daemon():
                recovery_times.append(clock.monotonic())
                replacement = FakeProcess(events, "replacement-daemon")
                replacement.pi_value = 1
                replacements.append(replacement)
                return replacement

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=old_daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=lambda _daemon, generation: FakeProcess(events, f"lifecycle-{generation}"),
                read_pi_running=lambda process, _deadline: process.pi_value,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            clock.start_transition = lambda: supervisor.marker_store.write(
                "pi_zero_verified", phase_started=clock.monotonic()
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._read_pi = lambda process, _deadline: process.pi_value
            launcher._confirm_teardown = lambda _deadline: False
            launcher.mqtt_worker_restart_attempts["bridge"] = 5
            launcher._spawn_bridge = lambda: FakeProcess(events, "replacement-bridge")

            with patch.object(lifepo4wered_supervisor.time, "monotonic", clock.monotonic):
                self.assertTrue(launcher._restart_mqtt_worker("bridge"))

        self.assertTrue(clock.transition_started)
        self.assertEqual(recovery_times, [106.0])
        self.assertEqual([process.name for process in replacements], ["replacement-daemon"])
        self.assertIsNotNone(launcher.bridge_process)

    def test_bridge_backoff_caps_a_blocking_pi_probe_at_the_transition_deadline(self) -> None:
        """A PI probe that reaches the phase deadline must trigger recovery before retry returns."""
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            old_daemon = FakeProcess(events, "old-daemon")
            old_daemon.pi_value = 1
            lifecycle = FakeProcess(events, "lifecycle")
            recovery_times: list[float] = []

            def spawn_daemon():
                recovery_times.append(clock.monotonic())
                replacement = FakeProcess(events, "replacement-daemon")
                replacement.pi_value = 1
                return replacement

            def blocking_read(process, deadline):
                if process is old_daemon:
                    clock.value = deadline
                return process.pi_value

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=old_daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=lambda _daemon, generation: FakeProcess(events, f"lifecycle-{generation}"),
                read_pi_running=blocking_read,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            supervisor.marker_store.write("pi_zero_verified", phase_started=96.0)
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._read_pi = blocking_read
            launcher._confirm_teardown = lambda _deadline: False

            with patch.object(lifepo4wered_supervisor.time, "monotonic", clock.monotonic):
                result = launcher._wait_for_mqtt_worker_retry(10.0)

        self.assertTrue(result)
        self.assertEqual(recovery_times, [101.0])

    def test_expected_daemon_exit_does_not_interrupt_live_controller(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "daemon", status=1)
            lifecycle = FakeProcess(events, "lifecycle")
            replacements: list[FakeProcess] = []

            def spawn_daemon():
                replacement = FakeProcess(events, "replacement-daemon")
                replacement.pi_value = 1
                replacements.append(replacement)
                return replacement

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=lambda _daemon, _generation: FakeProcess(events, "replacement-lifecycle"),
                read_pi_running=lambda process, _deadline: 0 if process is daemon else 1,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            supervisor.marker_store.write("daemon_stop_requested", phase_started=clock.monotonic() - 1)
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._confirm_teardown = lambda _deadline: False

            with patch.object(lifepo4wered_supervisor.time, "monotonic", clock.monotonic):
                self.assertTrue(launcher._handle_loss("daemon", 1))

        self.assertIsNone(lifecycle.poll())
        self.assertNotIn("term:lifecycle", events)
        self.assertEqual(replacements, [])

    def test_cleanup_force_stops_daemon_after_unclassified_teardown_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            checks: list[float] = []
            daemon = FakeProcess(events, "daemon")
            lifecycle = FakeProcess(events, "lifecycle")
            bridge = FakeProcess(events, "bridge")
            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=lambda: None,
                spawn_lifecycle=lambda _daemon, _generation: None,
                read_pi_running=lambda _process, _deadline: 1,
                confirm_teardown=lambda deadline: checks.append(deadline) or True,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher.bridge_process = bridge

            launcher._cleanup()

        self.assertEqual(checks, [102.0])
        self.assertIn("kill:daemon", events)
        self.assertNotIn("term:daemon", events)

    def test_cleanup_recovers_a_transition_started_while_stopping_the_lifecycle_worker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "old-daemon")
            daemon.pi_value = 1
            lifecycle = FakeProcess(events, "lifecycle")

            def spawn_daemon():
                replacement = FakeProcess(events, "replacement-daemon")
                replacement.pi_value = 1
                events.append("start:replacement-daemon")
                return replacement

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=lambda _daemon, _generation: FakeProcess(events, "replacement-lifecycle"),
                read_pi_running=lambda process, _deadline: process.pi_value,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            original_wait = lifecycle.wait

            def finish_started_transition(timeout=None):
                result = original_wait(timeout)
                daemon.status = 0
                daemon.pi_value = 0
                supervisor.marker_store.write("pi_zero_verified", phase_started=clock.monotonic())
                return result

            lifecycle.wait = finish_started_transition
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._confirm_teardown = lambda _deadline: False

            launcher._cleanup()

        self.assertIn("start:replacement-daemon", events)
        self.assertIn("kill:replacement-daemon", events)

    def test_cleanup_does_not_recover_after_teardown_was_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "daemon")
            lifecycle = FakeProcess(events, "lifecycle")
            replacements: list[FakeProcess] = []

            def spawn_daemon():
                replacement = FakeProcess(events, "replacement-daemon")
                replacement.pi_value = 1
                replacements.append(replacement)
                return replacement

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=lambda _daemon, _generation: FakeProcess(events, "replacement-lifecycle"),
                read_pi_running=lambda process, _deadline: process.pi_value,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            supervisor.marker_store.write("pi_zero_verified", phase_started=clock.monotonic())
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher.teardown_confirmed = True
            launcher._confirm_teardown = lambda _deadline: False

            launcher._cleanup()

        self.assertEqual(replacements, [])
        self.assertNotIn("term:daemon", events)
        self.assertIn("kill:daemon", events)

    def test_run_handles_a_reaped_daemon_only_once_while_controller_is_live(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []

            class ControllerOwnedExitProcess(FakeProcess):
                def __init__(self) -> None:
                    super().__init__(events, "daemon")
                    self.poll_calls = 0

                def poll(self):
                    self.poll_calls += 1
                    if self.poll_calls <= 5:
                        return None
                    launcher.supervisor.marker_store.write("daemon_stop_requested")
                    self.status = 1
                    return self.status

            daemon = ControllerOwnedExitProcess()
            lifecycle = FakeProcess(events, "lifecycle")

            class TeardownBridge(FakeProcess):
                def __init__(self) -> None:
                    super().__init__(events, "bridge")
                    self.poll_calls = 0

                def poll(self):
                    self.poll_calls += 1
                    if self.poll_calls == 1:
                        return None
                    launcher.supervisor.marker_store.write("teardown_confirmed")
                    self.status = 0
                    return self.status

            bridge = TeardownBridge()

            class TestLauncher(lifepo4wered_supervisor.Launcher):
                def _spawn_daemon(self):
                    return daemon

                def _spawn_lifecycle(self, _daemon, _generation):
                    return lifecycle

                def _spawn_bridge(self):
                    return bridge

                def _read_pi(self, _process, _deadline):
                    return 1

                def _confirm_teardown(self, _deadline):
                    return False

            launcher = TestLauncher(SimpleNamespace(marker_path=marker_path))

            with patch.object(lifepo4wered_supervisor.signal, "signal"):
                self.assertEqual(launcher.run(), 0)

        self.assertEqual(daemon.poll_calls, 7)
        self.assertEqual(events.count("reap:daemon"), 1)

    def test_unmarked_exit_75_restarts_the_controller_without_stopping_a_verified_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "daemon")
            daemon.pi_value = 1
            original_terminate = daemon.terminate

            def daemon_terminate() -> None:
                daemon.pi_value = 0
                original_terminate()

            daemon.terminate = daemon_terminate
            lifecycle = FakeProcess(events, "lifecycle", status=75)
            replacements: list[FakeProcess] = []
            controllers: list[tuple[int, int]] = []

            def spawn_daemon():
                replacement = FakeProcess(events, "replacement-daemon")
                replacement.pi_value = 1
                replacements.append(replacement)
                return replacement

            def spawn_lifecycle(process, generation):
                controllers.append((process.pid, generation))
                return FakeProcess(events, "replacement-lifecycle")

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=spawn_lifecycle,
                read_pi_running=lambda process, _deadline: process.pi_value,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._confirm_teardown = lambda _deadline: False

            self.assertTrue(launcher._handle_loss("lifecycle", 75))

        self.assertEqual(daemon.pi_value, 1)
        self.assertNotIn("term:daemon", events)
        self.assertEqual(replacements, [])
        self.assertEqual(controllers, [(daemon.pid, 2)])

    def test_bridge_loss_recovers_an_active_daemon_transition_and_restarts_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker_path = pathlib.Path(directory) / "marker.json"
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "old-daemon")
            lifecycle = FakeProcess(events, "old-lifecycle")
            daemon.pi_value = 1

            def spawn_daemon():
                replacement = FakeProcess(events, "replacement-daemon")
                replacement.pi_value = 1
                events.append("start:replacement-daemon")
                return replacement

            def spawn_lifecycle(process, generation):
                events.append(f"start:controller-{generation}:{process.pid}")
                return FakeProcess(events, f"controller-{generation}")

            supervisor, *_ = self.make_supervisor(
                marker_path=marker_path,
                daemon_process=daemon,
                lifecycle_process=lifecycle,
                spawn_daemon=spawn_daemon,
                spawn_lifecycle=spawn_lifecycle,
                read_pi_running=lambda process, _deadline: process.pi_value,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            supervisor.marker_store.write("daemon_stop_requested", phase_started=99.0)
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._confirm_teardown = lambda _deadline: False
            launcher._read_pi = lambda _process, _deadline: 1
            restarted_bridges: list[FakeProcess] = []

            def spawn_bridge():
                bridge = FakeProcess(events, "replacement-bridge")
                restarted_bridges.append(bridge)
                return bridge

            launcher._spawn_bridge = spawn_bridge

            self.assertTrue(launcher._handle_loss("bridge", 42))

        self.assertIn("term:old-lifecycle", events)
        self.assertIn("term:old-daemon", events)
        self.assertIn("start:replacement-daemon", events)
        self.assertTrue(any(event.startswith("start:controller-2:") for event in events))
        self.assertEqual([bridge.name for bridge in restarted_bridges], ["replacement-bridge"])


class LauncherDeadlineAndConfigTests(SupervisorTestCase):
    def test_initial_spawn_after_an_expired_external_stop_budget_proves_pi_before_exit(self) -> None:
        """A delayed first daemon launch must not turn an already-expired stop budget into PI=0."""
        with tempfile.TemporaryDirectory() as directory:
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "delayed-first-daemon")
            daemon.pi_value = 1
            attempts = 0
            pi_probes: list[tuple[int, bool]] = []

            class TestLauncher(lifepo4wered_supervisor.Launcher):
                def _spawn_daemon(self):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        clock.value = 101.0
                        raise OSError("daemon socket is not ready yet")
                    return daemon

                def _read_pi(self, process, _deadline):
                    pi_probes.append((process.pid, process.poll() is None))
                    return process.pi_value

                def _confirm_teardown(self, _deadline):
                    return False

            launcher = TestLauncher(
                SimpleNamespace(marker_path=pathlib.Path(directory) / "marker.json", stop_budget=0.1)
            )
            with patch.object(lifepo4wered_supervisor.signal, "signal"), patch.object(
                lifepo4wered_supervisor.time, "monotonic", clock.monotonic
            ), patch.object(lifepo4wered_supervisor.time, "sleep", clock.sleep):
                launcher._set_signal(signal.SIGTERM, None)
                self.assertEqual(launcher.run(), 128 + signal.SIGTERM)

        self.assertEqual(attempts, 2)
        self.assertEqual(pi_probes[0], (daemon.pid, True))
        self.assertIn("reap:delayed-first-daemon", events)

    def test_mqtt_resolver_cannot_run_past_the_active_phase_deadline(self) -> None:
        """A blocking resolver must consume the worker phase budget, not an extra five seconds."""
        with tempfile.TemporaryDirectory() as directory:
            resolver = pathlib.Path(directory) / "slow-resolver.py"
            resolver.write_text(
                "#!/usr/bin/env python3\nimport time\ntime.sleep(2)\n",
                encoding="utf-8",
            )
            resolver.chmod(0o755)
            launcher = lifepo4wered_supervisor.Launcher(
                SimpleNamespace(mqtt_config_program=str(resolver))
            )
            started = time.monotonic()
            try:
                with self.assertRaises(RuntimeError):
                    launcher._mqtt_settings(deadline=started + 0.1)
            except TypeError as error:
                self.fail(f"MQTT resolver must accept its active deadline: {error}")
            self.assertLess(time.monotonic() - started, 0.5)

    def test_worker_resolver_is_bounded_by_each_loss_or_transition_deadline(self) -> None:
        """A resolver running across either absolute deadline cannot leave a worker accepted."""
        for boundary in ("unmarked-loss", "controller-transition"):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                resolver_started = root / "resolver-started"
                resolver = root / "slow-resolver.py"
                resolver.write_text(
                    "#!/usr/bin/env python3\n"
                    "from pathlib import Path\n"
                    f"Path({str(resolver_started)!r}).write_text('started', encoding='utf-8')\n"
                    "import time\n"
                    "time.sleep(2)\n",
                    encoding="utf-8",
                )
                resolver.chmod(0o755)
                events: list[str] = []
                daemon = FakeProcess(events, "daemon")
                daemon.pi_value = 1
                supervisor, *_ = self.make_supervisor(
                    marker_path=root / "marker.json",
                    daemon_process=daemon,
                    lifecycle_process=FakeProcess(events, "lifecycle"),
                    spawn_daemon=lambda: self.fail("resolver expiry must not restart the daemon here"),
                    spawn_lifecycle=lambda _daemon, _generation: self.fail("not a lifecycle test"),
                    read_pi_running=lambda process, _deadline: process.pi_value,
                    confirm_teardown=lambda _deadline: False,
                )
                launcher = lifepo4wered_supervisor.Launcher(
                    SimpleNamespace(mqtt_config_program=str(resolver))
                )
                launcher.supervisor = supervisor
                launcher._read_pi = lambda process, _deadline: process.pi_value
                launcher._confirm_teardown = lambda _deadline: False
                launcher._perform_recovery = lambda *_args, **_kwargs: False
                started = time.monotonic()
                unmarked_loss_deadline = None
                if boundary == "unmarked-loss":
                    unmarked_loss_deadline = started + 0.5
                else:
                    supervisor.marker_store.write("pi_zero_verified", phase_started=started - 4.5)

                self.assertFalse(
                    launcher._restart_mqtt_worker(
                        "bridge", unmarked_loss_deadline=unmarked_loss_deadline
                    )
                )
                self.assertTrue(resolver_started.exists())
                self.assertIsNone(launcher.bridge_process)
                self.assertLess(time.monotonic() - started, 1.0)

    def test_worker_spawn_rechecks_daemon_before_accepting_the_worker(self) -> None:
        """A worker started after PI_RUNNING falls to zero cannot be accepted as healthy."""
        with tempfile.TemporaryDirectory() as directory:
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "daemon")
            daemon.pi_value = 1
            supervisor, *_ = self.make_supervisor(
                marker_path=pathlib.Path(directory) / "marker.json",
                daemon_process=daemon,
                lifecycle_process=FakeProcess(events, "lifecycle"),
                spawn_daemon=lambda: self.fail("daemon recovery is owned by the caller"),
                spawn_lifecycle=lambda _daemon, _generation: self.fail("not a lifecycle test"),
                read_pi_running=lambda process, _deadline: process.pi_value,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._read_pi = lambda process, _deadline: process.pi_value
            launcher._confirm_teardown = lambda _deadline: False

            def spawn_bridge():
                daemon.status = 47
                daemon.pi_value = 0
                return FakeProcess(events, "late-bridge")

            launcher._spawn_bridge = spawn_bridge
            self.assertFalse(launcher._restart_mqtt_worker("bridge"))
            self.assertIsNone(launcher.bridge_process)
            self.assertIn("term:late-bridge", events)

    def test_worker_spawn_rechecks_a_new_transition_marker_before_accepting_the_worker(self) -> None:
        """A worker racing a completed host transition must be stopped, not published as live."""
        with tempfile.TemporaryDirectory() as directory:
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "daemon")
            daemon.pi_value = 1
            supervisor, *_ = self.make_supervisor(
                marker_path=pathlib.Path(directory) / "marker.json",
                daemon_process=daemon,
                lifecycle_process=FakeProcess(events, "lifecycle"),
                spawn_daemon=lambda: self.fail("a completed transition must not restart a worker daemon"),
                spawn_lifecycle=lambda _daemon, _generation: self.fail("not a lifecycle test"),
                read_pi_running=lambda process, _deadline: process.pi_value,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(SimpleNamespace())
            launcher.supervisor = supervisor
            launcher._read_pi = lambda process, _deadline: process.pi_value
            launcher._confirm_teardown = lambda _deadline: False

            def spawn_bridge():
                supervisor.marker_store.write("teardown_confirmed", phase_started=clock.monotonic())
                return FakeProcess(events, "transition-racing-bridge")

            launcher._spawn_bridge = spawn_bridge
            self.assertFalse(launcher._restart_mqtt_worker("bridge"))
            self.assertIsNone(launcher.bridge_process)
            self.assertIn("term:transition-racing-bridge", events)

    def test_startup_config_failures_are_bounded_and_reported_to_the_launcher(self) -> None:
        """Nonzero, timeout, and partial config writers must not be silently accepted."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            cases = {
                "nonzero": (
                    "#!/usr/bin/env python3\n"
                    "from pathlib import Path\n"
                    f"path = Path({str(root / 'nonzero-attempts')!r})\n"
                    "path.write_text(str(int(path.read_text()) + 1) if path.exists() else '1')\n"
                    "raise SystemExit(7)\n"
                ),
                "partial": (
                    "#!/usr/bin/env python3\n"
                    "from pathlib import Path\n"
                    f"Path({str(root / 'partial-write')!r}).write_text('mismatched-readback')\n"
                    f"path = Path({str(root / 'partial-attempts')!r})\n"
                    "path.write_text(str(int(path.read_text()) + 1) if path.exists() else '1')\n"
                    "raise SystemExit(7)\n"
                ),
                "timeout": (
                    "#!/bin/sh\n"
                    f"printf started > {str(root / 'timeout-attempt')!s}\n"
                    "sleep 2\n"
                ),
            }
            for name, program in cases.items():
                with self.subTest(name=name):
                    path = root / f"{name}.py"
                    path.write_text(program, encoding="utf-8")
                    path.chmod(0o755)
                    launcher = lifepo4wered_supervisor.Launcher(
                        SimpleNamespace(startup_config_program=str(path))
                    )
                    started = time.monotonic()
                    output = io.StringIO()
                    budget = 0.25 if name == "timeout" else 6.0
                    try:
                        with redirect_stderr(output):
                            outcome = launcher._apply_startup_configuration(deadline=started + budget)
                    except TypeError as error:
                        self.fail(f"startup configuration must return a bounded outcome: {error}")
                    self.assertFalse(outcome)
                    self.assertIn("attempt", output.getvalue())
                    self.assertIn("not applied", output.getvalue())
                    self.assertLess(time.monotonic() - started, budget + 0.6)
                    if name == "timeout":
                        self.assertTrue((root / "timeout-attempt").exists())
                    else:
                        self.assertEqual((root / f"{name}-attempts").read_text(encoding="utf-8"), "3")
                    if name == "partial":
                        self.assertEqual(
                            (root / "partial-write").read_text(encoding="utf-8"), "mismatched-readback"
                        )

    def test_config_failure_leaves_the_verified_daemon_and_worker_supervision_live(self) -> None:
        """A visible UPS-config failure must not sacrifice the live power-management runtime."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            config = root / "failing-config.py"
            config.write_text("#!/usr/bin/env python3\nraise SystemExit(7)\n", encoding="utf-8")
            config.chmod(0o755)
            events: list[str] = []
            clock = FakeClock()
            daemon = FakeProcess(events, "daemon")
            daemon.pi_value = 1
            supervisor, *_ = self.make_supervisor(
                marker_path=root / "marker.json",
                daemon_process=daemon,
                lifecycle_process=FakeProcess(events, "lifecycle"),
                spawn_daemon=lambda: self.fail("config failure must not replace a verified daemon"),
                spawn_lifecycle=lambda _daemon, _generation: self.fail("not a lifecycle test"),
                read_pi_running=lambda process, _deadline: process.pi_value,
                confirm_teardown=lambda _deadline: False,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
            launcher = lifepo4wered_supervisor.Launcher(
                SimpleNamespace(startup_config_program=str(config))
            )
            launcher.supervisor = supervisor
            launcher._read_pi = lambda process, _deadline: process.pi_value
            launcher._confirm_teardown = lambda _deadline: False
            launcher._spawn_bridge = lambda: FakeProcess(events, "bridge")

            with redirect_stderr(io.StringIO()):
                self.assertFalse(launcher._apply_startup_configuration(deadline=time.monotonic() + 0.2))
            self.assertTrue(launcher._restart_mqtt_worker("bridge"))

        self.assertIsNone(daemon.poll())
        self.assertIsNotNone(launcher.bridge_process)


if __name__ == "__main__":
    unittest.main()
