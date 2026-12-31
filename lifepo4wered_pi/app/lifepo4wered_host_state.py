"""Confirm that Home Assistant OS teardown has actually begun."""

from __future__ import annotations

import json
import subprocess
import time
from typing import Any
from urllib.parse import urlsplit

SHUTDOWN_NOT_READY_MESSAGE = "System is not ready with state: shutdown"
HTTP_PROBE_RESERVE_SECONDS = 0.2
DBUS_COMMAND = [
    "dbus-send",
    "--system",
    "--print-reply",
    "--dest=org.freedesktop.systemd1",
    "/org/freedesktop/systemd1",
    "org.freedesktop.DBus.Properties.Get",
    "string:org.freedesktop.systemd1.Manager",
    "string:SystemState",
]


def _remaining(deadline: float, monotonic: Any) -> float:
    return max(0.0, deadline - monotonic())


def _systemd_is_stopping(*, deadline: float, run: Any, monotonic: Any) -> bool:
    remaining = _remaining(deadline, monotonic)
    if remaining <= 0:
        return False
    http_reserve = min(HTTP_PROBE_RESERVE_SECONDS, remaining / 2)
    try:
        completed = run(
            DBUS_COMMAND,
            capture_output=True,
            text=True,
            timeout=min(2.0, remaining - http_reserve),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0 and 'string "stopping"' in completed.stdout


def _supervisor_shutdown_state(
    *,
    deadline: float,
    supervisor_token: str,
    supervisor_url: str,
    monotonic: Any,
) -> bool:
    remaining = _remaining(deadline, monotonic)
    if remaining <= 0:
        return False

    parsed = urlsplit(supervisor_url)
    if parsed.scheme != "http" or not parsed.hostname:
        return False

    if "\r" in supervisor_token or "\n" in supervisor_token:
        return False
    timeout = min(2.0, remaining)
    try:
        completed = subprocess.run(
            [
                "curl",
                "--silent",
                "--show-error",
                "--noproxy",
                "*",
                "--max-time",
                str(timeout),
                "--header",
                "@-",
                "--write-out",
                "\n%{http_code}",
                supervisor_url,
            ],
            input=f"Authorization: Bearer {supervisor_token}\n".encode(),
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if monotonic() > deadline:
        return False
    if completed.returncode != 0 or not isinstance(completed.stdout, bytes):
        return False
    body, separator, status_bytes = completed.stdout.rpartition(b"\n")
    if separator != b"\n":
        return False
    try:
        status = int(status_bytes)
    except ValueError:
        return False
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False

    if status == 200:
        data = payload.get("data")
        return isinstance(data, dict) and data.get("state") == "shutdown"
    return (
        status == 400
        and payload.get("result") == "error"
        and payload.get("message") == SHUTDOWN_NOT_READY_MESSAGE
    )

def confirm_host_teardown(
    *,
    deadline: float,
    supervisor_token: str,
    supervisor_url: str = "http://supervisor/info",
    run: Any = subprocess.run,
    monotonic: Any = time.monotonic,
) -> bool:
    """Perform one bounded check for an authoritative host-teardown signal."""
    if _remaining(deadline, monotonic) <= 0:
        return False
    if _systemd_is_stopping(deadline=deadline, run=run, monotonic=monotonic):
        return True
    return _supervisor_shutdown_state(
        deadline=deadline,
        supervisor_token=supervisor_token,
        supervisor_url=supervisor_url,
        monotonic=monotonic,
    )
