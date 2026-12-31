#!/usr/bin/env python3
"""Crash-safe lifecycle transition markers shared by controller and launcher."""

from __future__ import annotations

import json
import math
import os
import pathlib
import tempfile
import time
from typing import Any

SCHEMA_VERSION = 1
UPS_SHUTDOWN_HANDOFF_SCHEMA_VERSION = 1
PHASES = frozenset(
    {
        "daemon_stop_requested",
        "daemon_stopped",
        "pi_zero_verified",
        "pi_running_reasserted",
        "recovery_required",
        "host_request_inflight",
        "host_accepted_unconfirmed",
        "host_outcome_ambiguous",
        "teardown_confirmed",
    }
)


class TransitionMarkerStore:
    """Atomically persist and validate one controller transition."""

    def __init__(
        self,
        *,
        path: pathlib.Path | str,
        runtime_nonce: str,
        daemon_pid: int,
        controller_generation: int,
    ) -> None:
        self.path = pathlib.Path(path)
        self.runtime_nonce = runtime_nonce
        self.daemon_pid = daemon_pid
        self.controller_generation = controller_generation

    def write(self, phase: str, *, phase_started: float | None = None) -> None:
        if phase not in PHASES:
            raise ValueError(f"Unknown transition phase: {phase}")
        marker = {
            "schema_version": SCHEMA_VERSION,
            "runtime_nonce": self.runtime_nonce,
            "daemon_pid": self.daemon_pid,
            "controller_generation": self.controller_generation,
            "phase": phase,
            "phase_started": time.monotonic() if phase_started is None else phase_started,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                delete=False,
            ) as temporary:
                temporary_name = temporary.name
                json.dump(marker, temporary, separators=(",", ":"))
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_name, self.path)
            temporary_name = None
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if temporary_name is not None:
                try:
                    os.unlink(temporary_name)
                except FileNotFoundError:
                    pass

    def read_validated(self) -> dict[str, Any] | None:
        try:
            marker = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(marker, dict) or set(marker) != {
            "schema_version",
            "runtime_nonce",
            "daemon_pid",
            "controller_generation",
            "phase",
            "phase_started",
        }:
            return None
        phase_started = marker.get("phase_started")
        if (
            type(marker.get("schema_version")) is not int
            or marker.get("schema_version") != SCHEMA_VERSION
            or not isinstance(marker.get("runtime_nonce"), str)
            or marker.get("runtime_nonce") != self.runtime_nonce
            or type(marker.get("daemon_pid")) is not int
            or marker.get("daemon_pid") != self.daemon_pid
            or type(marker.get("controller_generation")) is not int
            or marker.get("controller_generation") != self.controller_generation
            or marker.get("phase") not in PHASES
            or isinstance(phase_started, bool)
            or not isinstance(phase_started, (int, float))
            or not math.isfinite(phase_started)
        ):
            return None
        return marker

    def consume(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            return


class UpsShutdownHandoffStore:
    """Validate the daemon-owned UPS shutdown handoff without reusing controller phases."""

    def __init__(
        self,
        *,
        path: pathlib.Path | str,
        runtime_nonce: str,
        daemon_pid: int,
    ) -> None:
        self.path = pathlib.Path(path)
        self.runtime_nonce = runtime_nonce
        self.daemon_pid = daemon_pid

    def read_validated(self) -> dict[str, Any] | None:
        try:
            marker = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(marker, dict) or set(marker) != {
            "schema_version",
            "runtime_nonce",
            "daemon_pid",
            "handoff_started",
        }:
            return None
        handoff_started = marker.get("handoff_started")
        if (
            type(marker.get("schema_version")) is not int
            or marker.get("schema_version") != UPS_SHUTDOWN_HANDOFF_SCHEMA_VERSION
            or not isinstance(marker.get("runtime_nonce"), str)
            or marker.get("runtime_nonce") != self.runtime_nonce
            or type(marker.get("daemon_pid")) is not int
            or marker.get("daemon_pid") != self.daemon_pid
            or isinstance(handoff_started, bool)
            or not isinstance(handoff_started, (int, float))
            or not math.isfinite(handoff_started)
        ):
            return None
        return marker

    def consume(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            return
