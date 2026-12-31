#!/usr/bin/env python3
"""Supervise lifecycle recovery without relying on Supervisor restarts."""

from __future__ import annotations

import argparse
import os
import pathlib
import secrets
import signal
import subprocess
import sys
import time
from typing import Any

from lifepo4wered_host_state import confirm_host_teardown
from lifepo4wered_lifecycle import read_pi_running
from lifepo4wered_transition import TransitionMarkerStore, UpsShutdownHandoffStore

DEFINITIVE_PHASES = frozenset(
    {
        "daemon_stop_requested",
        "daemon_stopped",
        "pi_zero_verified",
        "pi_running_reasserted",
        "recovery_required",
    }
)
WATCHDOG_PHASES = frozenset({"host_request_inflight", "host_accepted_unconfirmed", "host_outcome_ambiguous"})
CONTROLLER_IN_PROGRESS_PHASES = frozenset(
    {
        "daemon_stop_requested",
        "daemon_stopped",
        "pi_zero_verified",
        "pi_running_reasserted",
        "host_request_inflight",
    }
)
CONTROLLER_PHASE_TIMEOUTS = {
    "daemon_stop_requested": 20.0,
    "daemon_stopped": 5.0,
    "pi_zero_verified": 5.0,
    "pi_running_reasserted": 5.0,
    "recovery_required": 5.0,
    "host_request_inflight": 5.0,
    "host_accepted_unconfirmed": 5.0,
    "host_outcome_ambiguous": 5.0,
}
RETRY_DELAYS = (0.0, 1.0, 2.0, 4.0, 8.0, 10.0)
CLEANUP_REASSERTION_ATTEMPTS = 3
UNMARKED_LOSS_WATCHDOG_SECONDS = 5.0
UPS_SHUTDOWN_HANDOFF_MAX_AGE_SECONDS = 30.0
STARTUP_CONFIG_RETRY_DELAYS = (0.0, 1.0, 2.0)


def recovery_retry_delay(attempt: int) -> float:
    return RETRY_DELAYS[min(max(0, attempt), len(RETRY_DELAYS) - 1)]


def recovery_decision(
    *, origin: str, status: int, marker: dict[str, Any] | None, now: float
) -> tuple[str, float | None]:
    """Attribute a child loss without confusing identical exit statuses."""
    if marker is not None and origin in {"lifecycle", "daemon", "bridge"}:
        phase = marker["phase"]
        if origin == "daemon" and phase in CONTROLLER_IN_PROGRESS_PHASES:
            return "await_controller", None
        if phase in DEFINITIVE_PHASES:
            return "definitive", None
        if phase == "host_request_inflight":
            return "watchdog", now
        if phase in WATCHDOG_PHASES:
            return "watchdog", float(marker["phase_started"])
        if phase == "teardown_confirmed":
            return "teardown", None
    if origin == "lifecycle":
        if status == 75:
            return "definitive", None
        if status == 76:
            return "watchdog", now
        return "defer", None
    if origin == "daemon":
        return "definitive", None
    return "defer", None


def expired_controller_phase_recovery(
    marker: dict[str, Any], now: float
) -> tuple[str, float | None] | None:
    """Return recovery ownership when a live controller misses its phase deadline."""
    timeout = CONTROLLER_PHASE_TIMEOUTS.get(marker["phase"])
    if timeout is None or now < float(marker["phase_started"]) + timeout:
        return None
    if marker["phase"] in WATCHDOG_PHASES:
        return "watchdog", float(marker["phase_started"])
    return "definitive", None


class RuntimeSupervisor:
    """Own the daemon/controller pair and perform in-process recovery."""

    def __init__(
        self,
        *,
        marker_path: pathlib.Path | str,
        runtime_nonce: str,
        daemon_process: Any,
        lifecycle_process: Any,
        controller_generation: int,
        spawn_daemon: Any,
        spawn_lifecycle: Any,
        read_pi_running: Any,
        confirm_teardown: Any,
        monotonic: Any = time.monotonic,
        sleep: Any = time.sleep,
        stop_deadline: float | None = None,
    ) -> None:
        self.marker_path = pathlib.Path(marker_path)
        self.runtime_nonce = runtime_nonce
        self.daemon_process = daemon_process
        self.lifecycle_process = lifecycle_process
        self.controller_generation = controller_generation
        self._spawn_daemon = spawn_daemon
        self._spawn_lifecycle = spawn_lifecycle
        self._read_pi_running = read_pi_running
        self._confirm_teardown = confirm_teardown
        self._monotonic = monotonic
        self._sleep = sleep
        self.stop_deadline = stop_deadline
        self.marker_store = self._new_marker_store(daemon_process.pid, controller_generation)

    def _new_marker_store(self, daemon_pid: int, generation: int) -> TransitionMarkerStore:
        return TransitionMarkerStore(
            path=self.marker_path,
            runtime_nonce=self.runtime_nonce,
            daemon_pid=daemon_pid,
            controller_generation=generation,
        )

    def _deadline(self, seconds: float) -> float:
        deadline = self._monotonic() + seconds
        if self.stop_deadline is not None:
            deadline = min(deadline, self.stop_deadline)
        return deadline

    def _sleep_bounded(self, seconds: float) -> bool:
        if self.stop_deadline is not None:
            seconds = min(seconds, max(0.0, self.stop_deadline - self._monotonic()))
        if seconds <= 0:
            return False
        self._sleep(seconds)
        return True

    def _teardown_now(self, deadline: float | None = None) -> bool:
        if deadline is not None and self._monotonic() >= deadline:
            return False
        return bool(self._confirm_teardown(deadline or self._deadline(2.0)))

    @staticmethod
    def _reap(process: Any) -> None:
        try:
            process.wait(timeout=0)
        except (TimeoutError, subprocess.TimeoutExpired):
            process.wait()

    def _stop_process(
        self,
        process: Any,
        grace: float,
        *,
        watch_teardown: bool = False,
        teardown_deadline: float | None = None,
    ) -> bool:
        """TERM, optionally observe teardown, KILL if needed, and always reap."""
        teardown_confirmed = False
        if process is None:
            return False
        if process.poll() is None:
            process.terminate()
        deadline = self._deadline(grace)
        while process.poll() is None and self._monotonic() < deadline:
            confirmation_deadline = deadline
            if teardown_deadline is not None:
                confirmation_deadline = min(confirmation_deadline, teardown_deadline)
            if watch_teardown and self._teardown_now(confirmation_deadline):
                teardown_confirmed = True
            self._sleep_bounded(min(0.1, max(0.0, deadline - self._monotonic())))
        if process.poll() is None:
            process.kill()
        self._reap(process)
        return teardown_confirmed

    def _replacement_is_ready(self, process: Any) -> bool:
        deadline = self._deadline(5.0)
        while self._monotonic() < deadline:
            if process.poll() is not None:
                self._reap(process)
                return False
            try:
                if self._read_pi_running(process, deadline) == 1:
                    return True
            except Exception:
                pass
            self._sleep_bounded(min(0.1, max(0.0, deadline - self._monotonic())))
        return False

    def _daemon_is_verified_running(self, process: Any, deadline: float | None = None) -> bool:
        if process.poll() is not None:
            return False
        if deadline is not None and self._monotonic() >= deadline:
            return False
        try:
            probe_deadline = self._deadline(2.0)
            if deadline is not None:
                probe_deadline = min(probe_deadline, deadline)
            return self._read_pi_running(process, probe_deadline) == 1 and self._monotonic() <= probe_deadline
        except Exception:
            return False

    def _restart_lifecycle_for_verified_daemon(
        self,
        *,
        teardown_deadline: float | None = None,
        ignore_teardown: bool = False,
    ) -> str:
        """Restore the controller without disturbing a daemon at PI_RUNNING=1."""
        verification_deadline = None if ignore_teardown else teardown_deadline
        if verification_deadline is not None and self._monotonic() >= verification_deadline:
            # The watchdog deadline bounds teardown attribution, not the
            # replacement proof needed to restore PI_RUNNING afterwards.
            verification_deadline = None
        self.lifecycle_process = None
        self.controller_generation += 1
        self.marker_store = self._new_marker_store(self.daemon_process.pid, self.controller_generation)
        attempt = 0
        while True:
            if not self._daemon_is_verified_running(self.daemon_process, verification_deadline):
                return "daemon_lost"
            delay = recovery_retry_delay(attempt)
            if delay and not self._sleep_bounded(delay):
                return "stop_budget_exhausted"
            if not ignore_teardown and self._teardown_now(teardown_deadline):
                return "teardown_confirmed"
            if not self._daemon_is_verified_running(self.daemon_process, verification_deadline):
                return "daemon_lost"

            self.marker_store.consume()
            try:
                controller = self._spawn_lifecycle(self.daemon_process, self.controller_generation)
            except Exception:
                self.marker_store.write("recovery_required")
            else:
                self._sleep_bounded(0.05)
                if controller.poll() is not None:
                    self._reap(controller)
                    self.marker_store.write("recovery_required")
                elif not self._daemon_is_verified_running(self.daemon_process, verification_deadline):
                    self._stop_process(controller, 2.0)
                    return "daemon_lost"
                else:
                    self.lifecycle_process = controller
                    return "recovered"
            attempt += 1

    def watch_for_teardown(self, *, watchdog_started: float) -> bool:
        """Use one five-second deadline, including time already elapsed."""
        deadline = watchdog_started + UNMARKED_LOSS_WATCHDOG_SECONDS
        if self.stop_deadline is not None:
            deadline = min(deadline, self.stop_deadline)
        while self._monotonic() < deadline:
            if self._confirm_teardown(deadline):
                return True
            if not self._sleep_bounded(min(0.2, max(0.0, deadline - self._monotonic()))):
                break
        return False

    def recover(
        self,
        *,
        inflight_watchdog_started: float | None = None,
        watchdog_deadline: float | None = None,
        restart_lifecycle: bool = True,
        ignore_teardown: bool = False,
    ) -> str:
        """Restore a live verified daemon/controller pair or stop for teardown."""
        teardown_during_cleanup = self._stop_process(
            self.lifecycle_process,
            6.0,
            watch_teardown=not ignore_teardown,
            teardown_deadline=watchdog_deadline,
        )
        if teardown_during_cleanup and not ignore_teardown:
            return "teardown_confirmed"

        marker = self.marker_store.read_validated()
        if marker is not None:
            mode, watchdog_started = recovery_decision(
                origin="lifecycle",
                status=0,
                marker=marker,
                now=self._monotonic(),
            )
            if mode == "teardown" and not ignore_teardown:
                return "teardown_confirmed"
            if mode == "watchdog" and not ignore_teardown:
                if marker["phase"] == "host_request_inflight" and inflight_watchdog_started is not None:
                    watchdog_started = inflight_watchdog_started
                if watchdog_started is None:
                    watchdog_started = self._monotonic()
                if self.watch_for_teardown(watchdog_started=watchdog_started):
                    return "teardown_confirmed"

        if not ignore_teardown and self._teardown_now(watchdog_deadline):
            return "teardown_confirmed"

        if marker is None and self._daemon_is_verified_running(
            self.daemon_process, watchdog_deadline
        ):
            if restart_lifecycle:
                lifecycle_result = self._restart_lifecycle_for_verified_daemon(
                    teardown_deadline=watchdog_deadline,
                    ignore_teardown=ignore_teardown,
                )
                if lifecycle_result != "daemon_lost":
                    return lifecycle_result
            else:
                return "recovered"

        self._stop_process(self.daemon_process, 2.0)

        attempt = 0
        while True:
            delay = recovery_retry_delay(attempt)
            if delay and not self._sleep_bounded(delay):
                return "stop_budget_exhausted"
            if not ignore_teardown and self._teardown_now(watchdog_deadline):
                return "teardown_confirmed"

            try:
                candidate = self._spawn_daemon()
            except Exception:
                attempt += 1
                continue
            if self._replacement_is_ready(candidate):
                self.daemon_process = candidate
                if restart_lifecycle:
                    return self._restart_lifecycle_for_verified_daemon(
                        teardown_deadline=watchdog_deadline,
                        ignore_teardown=ignore_teardown,
                    )
                self.marker_store.consume()
                return "recovered"
            if candidate.poll() is None:
                self._stop_process(candidate, 2.0)
            attempt += 1


def _status_code(status: int) -> int:
    return 128 - status if status < 0 else status


def _failure_status(status: int) -> int:
    """Keep an unexpected successful child exit from becoming launcher success."""
    return _status_code(status) or 1


class Launcher:
    """Start all children, attribute their exits, and gate process shutdown."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.runtime_nonce = secrets.token_hex(16)
        self.generation = 1
        self.deferred_status: int | None = None
        self.external_signal: int | None = None
        self.teardown_confirmed = False
        self.supervisor: RuntimeSupervisor | None = None
        self.bridge_process: subprocess.Popen[Any] | None = None
        self.mqtt_worker_restart_attempts = {"lifecycle": 0, "bridge": 0}
        self._startup_stop_deadline: float | None = None
        self._mqtt_operation_deadline: float | None = None
        self.ups_handoff_store: UpsShutdownHandoffStore | None = None
        self._ups_shutdown_handoff_started: float | None = None

    def _mqtt_settings(
        self, *, deadline: float | None = None
    ) -> tuple[str, int, str, str, bool, int, str, str, str, str, str, str]:
        remaining = 5.0 if deadline is None else max(0.0, deadline - time.monotonic())
        if remaining <= 0:
            raise RuntimeError("MQTT configuration deadline expired")
        try:
            completed = subprocess.run(
                [self.args.mqtt_config_program, "--mqtt-args"],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=min(5.0, remaining),
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeError("MQTT configuration resolver is unavailable") from error
        fields = completed.stdout.split(b"\0")
        if completed.returncode != 0 or len(fields) != 13 or fields[-1] != b"":
            raise RuntimeError("MQTT configuration is unavailable")
        try:
            (
                mqtt_host,
                mqtt_port,
                mqtt_username,
                mqtt_password,
                mqtt_tls_value,
                poll_interval,
                discovery_prefix,
                topic_prefix,
                device_name,
                device_identifier,
                include_variables,
                log_level,
            ) = [field.decode("utf-8") for field in fields[:-1]]
            mqtt_port_value = int(mqtt_port)
            poll_interval_value = int(poll_interval)
        except (UnicodeDecodeError, ValueError) as error:
            raise RuntimeError("MQTT configuration is malformed") from error
        if (
            not mqtt_host
            or not 1 <= mqtt_port_value <= 65535
            or poll_interval_value < 1
            or mqtt_tls_value not in {"true", "false"}
        ):
            raise RuntimeError("MQTT configuration is malformed")
        mqtt_tls = mqtt_tls_value == "true"
        return (
            mqtt_host,
            mqtt_port_value,
            mqtt_username,
            mqtt_password,
            mqtt_tls,
            poll_interval_value,
            discovery_prefix,
            topic_prefix,
            device_name,
            device_identifier,
            include_variables,
            log_level,
        )

    @staticmethod
    def _common_mqtt_args(
        settings: tuple[str, int, str, str, bool, int, str, str, str, str, str, str]
    ) -> list[str]:
        (
            mqtt_host,
            mqtt_port,
            mqtt_username,
            mqtt_password,
            mqtt_tls,
            _poll_interval,
            discovery_prefix,
            topic_prefix,
            device_name,
            device_identifier,
            _include_variables,
            log_level,
        ) = settings
        result = [
            "--mqtt-host", mqtt_host,
            "--mqtt-port", str(mqtt_port),
            "--mqtt-username", mqtt_username,
            "--mqtt-password", mqtt_password,
            "--discovery-prefix", discovery_prefix,
            "--topic-prefix", topic_prefix,
            "--device-name", device_name,
            "--device-identifier", device_identifier,
            "--log-level", log_level,
        ]
        if mqtt_tls:
            result.append("--mqtt-tls")
        return result

    def _spawn_daemon(self) -> subprocess.Popen[Any]:
        environment = os.environ.copy()
        environment["LIFEPO4WERED_UPS_SHUTDOWN_HANDOFF_PATH"] = self._ups_handoff_path()
        environment["LIFEPO4WERED_UPS_SHUTDOWN_HANDOFF_NONCE"] = self.runtime_nonce
        return subprocess.Popen([self.args.daemon_program, "-f"], env=environment)

    def _ups_handoff_path(self) -> str:
        return getattr(self.args, "ups_handoff_path", "/run/lifepo4wered-ups-shutdown-handoff.json")

    def _spawn_lifecycle(self, daemon: subprocess.Popen[Any], generation: int) -> subprocess.Popen[Any]:
        mqtt_settings = self._mqtt_settings(deadline=self._mqtt_operation_deadline)
        command = [
            sys.executable,
            self.args.lifecycle_program,
            "--daemon-pid", str(daemon.pid),
            "--cli-path", self.args.cli_path,
            "--runtime-nonce", self.runtime_nonce,
            "--controller-generation", str(generation),
            "--transition-marker", self.args.marker_path,
            *self._common_mqtt_args(mqtt_settings),
        ]
        return subprocess.Popen(command)

    def _spawn_bridge(self) -> subprocess.Popen[Any]:
        mqtt_settings = self._mqtt_settings(deadline=self._mqtt_operation_deadline)
        command = [
            sys.executable,
            self.args.bridge_program,
            *self._common_mqtt_args(mqtt_settings),
            "--poll-interval", str(mqtt_settings[5]),
            "--include-variables", mqtt_settings[10],
        ]
        return subprocess.Popen(command)

    def _read_pi(self, _process: subprocess.Popen[Any], deadline: float) -> int:
        return read_pi_running(self.args.cli_path, deadline=deadline)

    def _confirm_teardown(self, deadline: float) -> bool:
        return confirm_host_teardown(
            deadline=deadline,
            supervisor_token=os.getenv("SUPERVISOR_TOKEN", ""),
            supervisor_url=self.args.supervisor_url,
        )

    def _daemon_verified_running(self, deadline: float | None = None) -> bool:
        assert self.supervisor is not None
        daemon = self.supervisor.daemon_process
        if daemon.poll() is not None:
            return False
        probe_deadline = deadline if deadline is not None else self.supervisor._deadline(2.0)
        if self.supervisor._monotonic() >= probe_deadline:
            return False
        try:
            return (
                self._read_pi(daemon, probe_deadline) == 1
                and self.supervisor._monotonic() <= probe_deadline
            )
        except Exception:
            return False

    def _unmarked_loss_deadline(self, loss_detected: float) -> float:
        assert self.supervisor is not None
        deadline = loss_detected + UNMARKED_LOSS_WATCHDOG_SECONDS
        if self.supervisor.stop_deadline is not None:
            deadline = min(deadline, self.supervisor.stop_deadline)
        return deadline

    def _unmarked_loss_probe_deadline(self, loss_detected: float) -> float:
        assert self.supervisor is not None
        return min(self.supervisor._deadline(2.0), self._unmarked_loss_deadline(loss_detected))

    def _ups_shutdown_handoff(self) -> float | None:
        """Consume one authenticated vendor-helper handoff for this daemon PID."""
        if self._ups_shutdown_handoff_started is not None:
            return self._ups_shutdown_handoff_started
        if self.ups_handoff_store is None or self.supervisor is None:
            return None
        marker = self.ups_handoff_store.read_validated()
        if marker is None:
            return None
        self.ups_handoff_store.consume()
        started = float(marker["handoff_started"])
        now = self.supervisor._monotonic()
        if started > now or now - started > UPS_SHUTDOWN_HANDOFF_MAX_AGE_SECONDS:
            return None
        self._ups_shutdown_handoff_started = started
        return started

    def _worker_operation_deadline(
        self,
        *,
        unmarked_loss_deadline: float | None,
        transition_deadline: float | None,
    ) -> float | None:
        assert self.supervisor is not None
        deadlines = [
            candidate
            for candidate in (
                unmarked_loss_deadline,
                transition_deadline,
                self.supervisor.stop_deadline,
            )
            if candidate is not None
        ]
        return min(deadlines) if deadlines else None

    def _enforce_controller_deadline_during_worker_backoff(self) -> tuple[bool, float | None]:
        """Recover an overdue controller transition and return its next deadline."""
        assert self.supervisor is not None
        marker = self.supervisor.marker_store.read_validated()
        if marker is None:
            return True, None
        now = self.supervisor._monotonic()
        recovery = expired_controller_phase_recovery(marker, now)
        if recovery is not None:
            mode, watchdog_started = recovery
            return self._perform_recovery(mode, watchdog_started), None
        timeout = CONTROLLER_PHASE_TIMEOUTS.get(marker["phase"])
        if timeout is None:
            return True, None
        return True, float(marker["phase_started"]) + timeout

    def _wait_for_mqtt_worker_retry(
        self, delay: float, *, unmarked_loss_deadline: float | None = None
    ) -> bool:
        """Keep isolated MQTT worker retries responsive to controller deadlines."""
        assert self.supervisor is not None
        deadline = self.supervisor._monotonic() + delay
        while True:
            transition_ok, transition_deadline = self._enforce_controller_deadline_during_worker_backoff()
            if not transition_ok:
                return False
            now = self.supervisor._monotonic()
            operation_deadline = self._worker_operation_deadline(
                unmarked_loss_deadline=unmarked_loss_deadline,
                transition_deadline=transition_deadline,
            )
            if operation_deadline is not None and now >= operation_deadline:
                return False
            probe_deadline = self.supervisor._deadline(2.0)
            if operation_deadline is not None:
                probe_deadline = min(probe_deadline, operation_deadline)
            if self.external_signal is not None:
                return False
            daemon_verified = self._daemon_verified_running(probe_deadline)
            reached_transition_deadline = (
                transition_deadline is not None
                and self.supervisor._monotonic() >= transition_deadline
            )
            transition_ok, transition_deadline = self._enforce_controller_deadline_during_worker_backoff()
            if not transition_ok:
                return False
            operation_deadline = self._worker_operation_deadline(
                unmarked_loss_deadline=unmarked_loss_deadline,
                transition_deadline=transition_deadline,
            )
            if (
                operation_deadline is not None
                and self.supervisor._monotonic() >= operation_deadline
            ):
                return False
            if reached_transition_deadline:
                continue
            if not daemon_verified:
                return False
            now = self.supervisor._monotonic()
            if now >= deadline:
                return True
            sleep_for = min(0.05, deadline - now)
            if operation_deadline is not None:
                sleep_for = min(sleep_for, max(0.0, operation_deadline - now))
            if sleep_for <= 0.0 or not self.supervisor._sleep_bounded(sleep_for):
                return False

    def _restart_mqtt_worker(
        self, origin: str, *, unmarked_loss_deadline: float | None = None
    ) -> bool:
        """Restart a failed MQTT worker without coupling it to daemon availability."""
        assert self.supervisor is not None
        if origin not in self.mqtt_worker_restart_attempts:
            raise ValueError(f"Unknown MQTT worker: {origin}")
        while True:
            attempt = self.mqtt_worker_restart_attempts[origin]
            self.mqtt_worker_restart_attempts[origin] = attempt + 1
            delay = recovery_retry_delay(attempt)
            if delay and not self._wait_for_mqtt_worker_retry(
                delay, unmarked_loss_deadline=unmarked_loss_deadline
            ):
                return False
            transition_ok, transition_deadline = self._enforce_controller_deadline_during_worker_backoff()
            if not transition_ok:
                return False
            operation_deadline = self._worker_operation_deadline(
                unmarked_loss_deadline=unmarked_loss_deadline,
                transition_deadline=transition_deadline,
            )
            if self.external_signal is not None or not self._daemon_verified_running(operation_deadline):
                return False

            try:
                self._mqtt_operation_deadline = operation_deadline
                if origin == "lifecycle":
                    next_generation = self.supervisor.controller_generation
                    if self.supervisor.lifecycle_process is not None:
                        next_generation += 1
                    worker = self._spawn_lifecycle(self.supervisor.daemon_process, next_generation)
                else:
                    worker = self._spawn_bridge()
            except Exception:
                continue
            finally:
                self._mqtt_operation_deadline = None

            if worker.poll() is not None:
                self.supervisor._reap(worker)
                continue
            transition_ok, transition_deadline = self._enforce_controller_deadline_during_worker_backoff()
            post_spawn_marker = self.supervisor.marker_store.read_validated()
            operation_deadline = self._worker_operation_deadline(
                unmarked_loss_deadline=unmarked_loss_deadline,
                transition_deadline=transition_deadline,
            )
            if (
                not transition_ok
                or post_spawn_marker is not None
                or self.external_signal is not None
                or not self._daemon_verified_running(operation_deadline)
            ):
                if post_spawn_marker is not None and post_spawn_marker["phase"] == "teardown_confirmed":
                    self.teardown_confirmed = True
                self.supervisor._stop_process(worker, 2.0)
                return False
            if origin == "lifecycle":
                if self.supervisor.lifecycle_process is not None:
                    self.supervisor.lifecycle_process = None
                    self.supervisor.controller_generation = next_generation
                    self.supervisor.marker_store = self.supervisor._new_marker_store(
                        self.supervisor.daemon_process.pid,
                        next_generation,
                    )
                self.supervisor.lifecycle_process = worker
            else:
                self.bridge_process = worker
            return True

    def _restart_mqtt_worker_after_loss(self, origin: str, status: int) -> bool:
        """Reclassify daemon state whenever a worker retry cannot continue."""
        assert self.supervisor is not None
        loss_detected = self.supervisor._monotonic()
        while True:
            if self._restart_mqtt_worker(
                origin,
                unmarked_loss_deadline=self._unmarked_loss_deadline(loss_detected),
            ):
                return True
            if self.external_signal is not None or self.teardown_confirmed:
                return False

            daemon = self.supervisor.daemon_process
            daemon_status = daemon.poll()
            if daemon_status is not None:
                self.supervisor._reap(daemon)
                if not self._handle_loss("daemon", daemon_status):
                    return False
                if origin == "lifecycle":
                    return True
                continue

            if self._daemon_verified_running(self._unmarked_loss_probe_deadline(loss_detected)):
                continue

            if self.deferred_status is None:
                self.deferred_status = _failure_status(status)
            if not self._perform_recovery(
                "definitive",
                None,
                ignore_teardown=True,
                recovery_deadline=self._unmarked_loss_deadline(loss_detected),
            ):
                return False
            if origin == "lifecycle":
                return True
            loss_detected = self.supervisor._monotonic()

    def _set_signal(self, signum: int, _frame: Any) -> None:
        if self.external_signal is None:
            self.external_signal = signum
            self.deferred_status = 128 + signum
            self._startup_stop_deadline = time.monotonic() + self.args.stop_budget
            if self.supervisor is not None:
                self.supervisor.stop_deadline = self._startup_stop_deadline

    def _perform_recovery(
        self,
        mode: str,
        watchdog_started: float | None,
        *,
        restart_lifecycle: bool = True,
        ignore_teardown: bool = False,
        recovery_deadline: float | None = None,
    ) -> bool:
        assert self.supervisor is not None
        watchdog_deadline = recovery_deadline
        if ignore_teardown:
            confirmed = False
        elif mode == "watchdog":
            watchdog_started = (
                self.supervisor._monotonic() if watchdog_started is None else watchdog_started
            )
            watchdog_deadline = self._unmarked_loss_deadline(watchdog_started)
            confirmed = self.supervisor.watch_for_teardown(
                watchdog_started=watchdog_started
            )
        else:
            confirmed = self._confirm_teardown(time.monotonic() + 2.0)
        if confirmed and not ignore_teardown:
            self.teardown_confirmed = True
            return False
        result = self.supervisor.recover(
            inflight_watchdog_started=watchdog_started if mode == "watchdog" else None,
            watchdog_deadline=watchdog_deadline,
            restart_lifecycle=restart_lifecycle,
            ignore_teardown=ignore_teardown,
        )
        if result == "recovered":
            self.ups_handoff_store = UpsShutdownHandoffStore(
                path=self._ups_handoff_path(),
                runtime_nonce=self.runtime_nonce,
                daemon_pid=self.supervisor.daemon_process.pid,
            )
            self._ups_shutdown_handoff_started = None
        if result == "teardown_confirmed":
            self.teardown_confirmed = True
            return False
        if result == "stop_budget_exhausted" and self.external_signal is not None:
            # Supervisor will enforce its own stop timeout. Exiting here could
            # strand the board at PI_RUNNING=0, so remain alive until killed.
            while True:
                time.sleep(1)
        return result == "recovered"

    def _sleep_initial_retry(self, seconds: float) -> bool:
        if self._startup_stop_deadline is not None:
            seconds = min(seconds, max(0.0, self._startup_stop_deadline - time.monotonic()))
        if seconds <= 0:
            return False
        time.sleep(seconds)
        return True

    def _spawn_initial_daemon(self) -> subprocess.Popen[Any] | None:
        """Retry transient daemon launch failures with the same bounded recovery backoff."""
        attempt = 0
        while True:
            if self.external_signal is not None and self._confirm_teardown(time.monotonic() + 2.0):
                self.teardown_confirmed = True
                return None
            if attempt:
                delay = recovery_retry_delay(attempt)
                if delay and not self._sleep_initial_retry(delay):
                    # A stop deadline cannot authorize exiting before a daemon has
                    # established PI_RUNNING=1. Keep trying until teardown is
                    # authoritative or a daemon can verify that safe state.
                    time.sleep(0.1)
            try:
                return self._spawn_daemon()
            except OSError:
                attempt += 1

    def _apply_startup_configuration(self, *, deadline: float | None = None) -> bool:
        """Apply requested UPS settings with bounded, visible failures after PI=1."""
        config_program = getattr(self.args, "startup_config_program", "")
        if not config_program:
            return True
        deadline = time.monotonic() + 10.0 if deadline is None else deadline
        for attempt, delay in enumerate(STARTUP_CONFIG_RETRY_DELAYS, start=1):
            if delay:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(delay, remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                completed = subprocess.run(
                    [config_program, "--apply-ups-config"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=min(5.0, remaining),
                )
            except (OSError, subprocess.SubprocessError) as error:
                print(
                    f"ERROR: requested UPS configuration attempt {attempt} failed: {error}",
                    file=sys.stderr,
                )
                continue
            if completed.returncode == 0:
                return True
            print(
                f"ERROR: requested UPS configuration attempt {attempt} exited {completed.returncode}",
                file=sys.stderr,
            )
        print(
            "ERROR: requested UPS configuration was not applied; continuing with the verified daemon and MQTT supervision.",
            file=sys.stderr,
        )
        return False

    def _recover_expired_controller_transition(
        self, marker: dict[str, Any] | None = None
    ) -> bool | None:
        """Recover a controller that remains alive past an active marker deadline."""
        assert self.supervisor is not None
        active_marker = marker or self.supervisor.marker_store.read_validated()
        if active_marker is None:
            return None
        recovery = expired_controller_phase_recovery(active_marker, time.monotonic())
        if recovery is None:
            return None
        mode, watchdog_started = recovery
        return self._perform_recovery(mode, watchdog_started)

    def _handle_loss(self, origin: str, status: int) -> bool:
        assert self.supervisor is not None
        marker = self.supervisor.marker_store.read_validated()
        unowned_daemon_loss = False
        mode, watchdog_started = recovery_decision(
            origin=origin,
            status=status,
            marker=marker,
            now=time.monotonic(),
        )
        if mode == "await_controller":
            controller = self.supervisor.lifecycle_process
            controller_status = None if controller is None else controller.poll()
            if controller is not None and controller_status is None:
                expired_recovery = self._recover_expired_controller_transition(marker)
                if expired_recovery is not None:
                    return expired_recovery
                return True
            mode, watchdog_started = recovery_decision(
                origin="lifecycle",
                status=0 if controller_status is None else controller_status,
                marker=marker,
                now=time.monotonic(),
            )
        if mode == "teardown":
            self.teardown_confirmed = True
            return False
        if origin == "daemon" and marker is None:
            loss_detected = self.supervisor._monotonic()
            handoff_started = self._ups_shutdown_handoff()
            if handoff_started is not None:
                mode = "watchdog"
                watchdog_started = handoff_started
                pi_running = 0
            else:
                try:
                    pi_running = self._read_pi(
                        self.supervisor.daemon_process,
                        self._unmarked_loss_probe_deadline(loss_detected),
                    )
                except Exception:
                    pi_running = None
                mode = "definitive"
                watchdog_started = None
                unowned_daemon_loss = True
            if (status != 0 or pi_running != 0) and self.deferred_status is None:
                self.deferred_status = _failure_status(status)
            if mode == "watchdog" and watchdog_started is None:
                watchdog_started = loss_detected
        if mode == "defer":
            loss_detected: float | None = None
            if origin in self.mqtt_worker_restart_attempts and marker is None:
                loss_detected = self.supervisor._monotonic()
                if self._daemon_verified_running(
                    self._unmarked_loss_probe_deadline(loss_detected)
                ):
                    return self._restart_mqtt_worker_after_loss(origin, status)
            if self.deferred_status is None:
                self.deferred_status = _failure_status(status)
            if loss_detected is None:
                loss_detected = self.supervisor._monotonic()
            if self._daemon_verified_running(self._unmarked_loss_probe_deadline(loss_detected)):
                return False
            self._perform_recovery(
                "definitive",
                None,
                ignore_teardown=True,
                recovery_deadline=self._unmarked_loss_deadline(loss_detected),
            )
            return False
        recovered = self._perform_recovery(
            mode,
            watchdog_started,
            ignore_teardown=unowned_daemon_loss,
        )
        if not recovered:
            return False
        if origin == "bridge":
            return self._restart_mqtt_worker_after_loss("bridge", status)
        if self.deferred_status is not None:
            return False
        return True

    def _cleanup(self) -> None:
        if self.supervisor is None:
            return
        stopped_lifecycle = self.supervisor.lifecycle_process
        self.supervisor._stop_process(stopped_lifecycle, 6.0)
        if self.bridge_process is not None:
            self.supervisor._stop_process(self.bridge_process, 2.0)
        marker = self.supervisor.marker_store.read_validated()
        validate_unmarked_state = False
        if marker is not None:
            mode, watchdog_started = recovery_decision(
                origin="lifecycle",
                status=0,
                marker=marker,
                now=time.monotonic(),
            )
            if mode == "teardown":
                self.teardown_confirmed = True
            elif not self.teardown_confirmed and mode in {"definitive", "watchdog"}:
                self._perform_recovery(mode, watchdog_started)
        elif not self.teardown_confirmed:
            if self.supervisor._teardown_now():
                self.teardown_confirmed = True
            else:
                validate_unmarked_state = True
        if validate_unmarked_state and not self.teardown_confirmed:
            daemon = self.supervisor.daemon_process
            if daemon.poll() is None:
                daemon.kill()
                self.supervisor._reap(daemon)
            loss_detected = self.supervisor._monotonic()
            try:
                pi_running = self._read_pi(daemon, self._unmarked_loss_probe_deadline(loss_detected))
            except Exception:
                pi_running = None
            if pi_running != 1:
                self._perform_recovery(
                    "definitive",
                    None,
                    ignore_teardown=True,
                )
        if self.supervisor.lifecycle_process is not stopped_lifecycle:
            self.supervisor._stop_process(self.supervisor.lifecycle_process, 6.0)
        if self.teardown_confirmed:
            daemon = self.supervisor.daemon_process
            if daemon.poll() is None:
                daemon.kill()
                self.supervisor._reap(daemon)
            return
        for _attempt in range(CLEANUP_REASSERTION_ATTEMPTS):
            daemon = self.supervisor.daemon_process
            if daemon.poll() is None:
                daemon.kill()
                self.supervisor._reap(daemon)
            loss_detected = self.supervisor._monotonic()
            try:
                pi_running = self._read_pi(daemon, self._unmarked_loss_probe_deadline(loss_detected))
            except Exception:
                pi_running = None
            if pi_running == 1:
                return
            if not self._perform_recovery(
                "watchdog",
                loss_detected,
                restart_lifecycle=False,
            ):
                return
        daemon = self.supervisor.daemon_process
        if daemon.poll() is None:
            daemon.kill()
            self.supervisor._reap(daemon)

    def _handle_external_stop(self) -> bool:
        """Resolve an external stop without treating generic teardown as UPS provenance."""
        assert self.supervisor is not None
        handoff_started = self._ups_shutdown_handoff()
        if handoff_started is not None:
            if self._confirm_teardown(time.monotonic() + 2.0):
                self.teardown_confirmed = True
                return True
            self._perform_recovery("watchdog", handoff_started)
            return True
        marker = self.supervisor.marker_store.read_validated()
        if marker is not None:
            mode, watchdog_started = recovery_decision(
                origin="lifecycle",
                status=0,
                marker=marker,
                now=time.monotonic(),
            )
            if mode == "teardown":
                self.teardown_confirmed = True
                return True
            if mode in {"definitive", "watchdog"}:
                self._perform_recovery(mode, watchdog_started)
                return True
        if self._daemon_verified_running() and self._confirm_teardown(time.monotonic() + 2.0):
            self.teardown_confirmed = True
            return True
        if self._daemon_verified_running():
            return True
        # Generic systemd/Supervisor stopping is insufficient to retain an
        # unowned zero. Reassert first, then cleanup may leave the verified
        # one intact for an ordinary reboot.
        self._perform_recovery("definitive", None, ignore_teardown=True)
        return True

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self._set_signal)
        signal.signal(signal.SIGINT, self._set_signal)
        daemon = self._spawn_initial_daemon()
        if daemon is None:
            return self.deferred_status or 0
        self.supervisor = RuntimeSupervisor(
            marker_path=self.args.marker_path,
            runtime_nonce=self.runtime_nonce,
            daemon_process=daemon,
            lifecycle_process=None,
            controller_generation=self.generation,
            spawn_daemon=self._spawn_daemon,
            spawn_lifecycle=self._spawn_lifecycle,
            read_pi_running=self._read_pi,
            confirm_teardown=self._confirm_teardown,
            # A stop received before the first daemon launch cannot consume the
            # PI_RUNNING=1 verification budget. It applies only after that
            # first safe state is established.
            stop_deadline=None,
        )
        self.ups_handoff_store = UpsShutdownHandoffStore(
            path=self._ups_handoff_path(),
            runtime_nonce=self.runtime_nonce,
            daemon_pid=daemon.pid,
        )

        try:
            if not self.supervisor._replacement_is_ready(daemon):
                initial_status = daemon.poll()
                if initial_status is not None:
                    self.supervisor._reap(daemon)
                    if not self._handle_loss("daemon", initial_status):
                        return self.deferred_status or 0
                elif not self._perform_recovery("definitive", None):
                    return self.deferred_status or 0
                if self.deferred_status is not None:
                    return self.deferred_status
            if self.external_signal is not None:
                # The daemon is now verified at PI_RUNNING=1. Honour an
                # already-expired stop request by entering cleanup, which
                # force-reaps the process without sending it through a stale
                # recovery deadline.
                self.supervisor.stop_deadline = None
                return self.deferred_status or 0
            self._apply_startup_configuration(deadline=time.monotonic() + 10.0)
            if self.supervisor.lifecycle_process is None:
                if not self._restart_mqtt_worker_after_loss("lifecycle", 1):
                    return self.deferred_status or 1
            if self.bridge_process is None and not self._restart_mqtt_worker_after_loss("bridge", 1):
                return self.deferred_status or 1
            handled_daemon_exit = None
            while True:
                if self.external_signal is not None:
                    if self._handle_external_stop():
                        break

                lifecycle_status = self.supervisor.lifecycle_process.poll()
                if lifecycle_status is not None:
                    self.supervisor._reap(self.supervisor.lifecycle_process)
                    if not self._handle_loss("lifecycle", lifecycle_status):
                        break
                    continue

                expired_recovery = self._recover_expired_controller_transition()
                if expired_recovery is not None:
                    if not expired_recovery:
                        break
                    continue

                daemon = self.supervisor.daemon_process
                daemon_status = None if daemon is handled_daemon_exit else daemon.poll()
                if daemon_status is not None:
                    self.supervisor._reap(daemon)
                    handled_daemon_exit = daemon
                    if not self._handle_loss("daemon", daemon_status):
                        break
                    continue

                bridge_status = self.bridge_process.poll()
                if bridge_status is not None:
                    self.supervisor._reap(self.bridge_process)
                    if not self._handle_loss("bridge", bridge_status):
                        break
                    continue
                time.sleep(0.05)
        finally:
            self._cleanup()
        return self.deferred_status or 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--daemon-program", default="/usr/local/sbin/lifepo4wered-daemon")
    parser.add_argument("--lifecycle-program", default="/usr/local/bin/lifepo4wered_lifecycle.py")
    parser.add_argument("--bridge-program", default="/usr/local/bin/lifepo4wered_bridge.py")
    parser.add_argument("--cli-path", default="/usr/local/bin/lifepo4wered-cli")
    parser.add_argument("--marker-path", default="/run/lifepo4wered-transition.json")
    parser.add_argument("--supervisor-url", default="http://supervisor/info")
    parser.add_argument("--stop-budget", type=float, default=30.0)
    parser.add_argument("--mqtt-config-program", required=True)
    parser.add_argument("--startup-config-program", default="")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    return Launcher(parse_args(sys.argv[1:] if argv is None else argv)).run()


if __name__ == "__main__":
    raise SystemExit(main())
