import http.server
import json
import pathlib
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "app"
sys.path.insert(0, str(APP_PATH))

import lifepo4wered_host_state


class _ResponseHandler(http.server.BaseHTTPRequestHandler):
    status = 200
    body = b"{}"
    delay = 0.0

    def do_GET(self) -> None:
        if self.delay:
            time.sleep(self.delay)
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        try:
            self.wfile.write(self.body)
        except BrokenPipeError:
            pass

    def log_message(self, _format: str, *_args: object) -> None:
        return


class LocalSupervisor:
    def __init__(self, status: int, body: object, delay: float = 0.0) -> None:
        handler = type(
            "ConfiguredResponseHandler",
            (_ResponseHandler,),
            {
                "status": status,
                "body": body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"),
                "delay": delay,
            },
        )
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> str:
        self.thread.start()
        host, port = self.server.server_address
        return f"http://{host}:{port}/info"

    def __exit__(self, *_args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)


class SlowDripSupervisor:
    """A local Supervisor endpoint that defeats per-read socket timeouts."""

    def __init__(self, *, drip: str) -> None:
        body = b'{"result":"ok","data":{"state":"running"}}'

        class DripHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                try:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                    self.wfile.flush()
                    if drip == "headers":
                        for index in range(20):
                            self.wfile.write(f"X-Drip-{index}: value\r\n".encode("ascii"))
                            self.wfile.flush()
                            time.sleep(0.03)
                    self.wfile.write(
                        f"Content-Length: {len(body)}\r\nContent-Type: application/json\r\n\r\n".encode("ascii")
                    )
                    self.wfile.flush()
                    if drip == "body":
                        for byte in body:
                            self.wfile.write(bytes((byte,)))
                            self.wfile.flush()
                            time.sleep(0.03)
                    else:
                        self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, _format: str, *_args: object) -> None:
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DripHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> str:
        self.thread.start()
        host, port = self.server.server_address
        return f"http://{host}:{port}/info"

    def __exit__(self, *_args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)


def fake_dbus(state: str = "running", delay: float = 0.0):
    calls: list[tuple[list[str], float]] = []

    def run(command: list[str], *, capture_output: bool, text: bool, timeout: float, check: bool):
        calls.append((command, timeout))
        if delay:
            time.sleep(min(delay, timeout))
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=f'variant       string "{state}"\n',
            stderr="",
        )

    return run, calls


class HostTeardownDetectionTests(unittest.TestCase):
    def check(self, url: str, dbus_state: str = "running", watchdog: float = 1.0) -> bool:
        run, _calls = fake_dbus(dbus_state)
        return lifepo4wered_host_state.confirm_host_teardown(
            deadline=time.monotonic() + watchdog,
            supervisor_token="token",
            supervisor_url=url,
            run=run,
        )

    def test_accepts_systemd_stopping_without_http(self) -> None:
        run, calls = fake_dbus("stopping")
        self.assertTrue(
            lifepo4wered_host_state.confirm_host_teardown(
                deadline=time.monotonic() + 1,
                supervisor_token="token",
                supervisor_url="http://127.0.0.1:1/info",
                run=run,
            )
        )
        self.assertLessEqual(calls[0][1], 1)

    def test_accepts_supervisor_http_200_shutdown_state(self) -> None:
        with LocalSupervisor(200, {"result": "ok", "data": {"state": "shutdown"}}) as url:
            self.assertTrue(self.check(url))

    def test_accepts_exact_http_400_shutdown_state_error(self) -> None:
        with LocalSupervisor(
            400,
            {"result": "error", "message": "System is not ready with state: shutdown"},
        ) as url:
            self.assertTrue(self.check(url))

    def test_curl_probe_classifies_shutdown_json_before_its_deadline(self) -> None:
        """Replacing curl with an unbounded/non-JSON probe must fail this check."""
        completed = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=b'{"result":"ok","data":{"state":"shutdown"}}\n200',
            stderr=b"",
        )
        with patch.object(lifepo4wered_host_state.subprocess, "run", return_value=completed) as run:
            self.assertTrue(
                lifepo4wered_host_state._supervisor_shutdown_state(
                    deadline=time.monotonic() + 2,
                    supervisor_token="token",
                    supervisor_url="http://127.0.0.1:1/info",
                    monotonic=time.monotonic,
                )
            )

        command = run.call_args.args[0]
        self.assertEqual(command[0], "curl")
        self.assertIn("--max-time", command)
        self.assertLessEqual(float(command[command.index("--max-time") + 1]), 2)
        self.assertEqual(run.call_args.kwargs["input"], b"Authorization: Bearer token\n")

    def test_curl_response_after_deadline_is_not_authoritative(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=b'{"result":"ok","data":{"state":"shutdown"}}\n200',
            stderr=b"",
        )
        clock = iter((0.0, 2.1)).__next__
        with patch.object(lifepo4wered_host_state.subprocess, "run", return_value=completed):
            self.assertFalse(
                lifepo4wered_host_state._supervisor_shutdown_state(
                    deadline=2.0,
                    supervisor_token="token",
                    supervisor_url="http://127.0.0.1:1/info",
                    monotonic=clock,
                )
            )

    def test_rejects_non_authoritative_responses(self) -> None:
        cases = (
            (200, {"result": "ok", "data": {"state": "running"}}),
            (200, {"result": "ok", "data": {"state": "stopping"}}),
            (200, b"not-json"),
            (401, {"result": "error", "message": "Unauthorized"}),
            (400, {"result": "error", "message": "System is not ready with state: stopping"}),
        )
        for status, body in cases:
            with self.subTest(status=status, body=body):
                with LocalSupervisor(status, body) as url:
                    self.assertFalse(self.check(url))

    def test_dbus_and_http_share_one_absolute_deadline(self) -> None:
        run, calls = fake_dbus("running", delay=0.06)
        started = time.monotonic()
        with LocalSupervisor(200, {"result": "ok", "data": {"state": "running"}}, delay=0.2) as url:
            result = lifepo4wered_host_state.confirm_host_teardown(
                deadline=started + 0.12,
                supervisor_token="token",
                supervisor_url=url,
                run=run,
            )
            elapsed = time.monotonic() - started

        self.assertFalse(result)
        self.assertLess(elapsed, 0.35)
        self.assertLessEqual(calls[0][1], 0.12)

    def test_slow_drip_headers_cannot_extend_the_absolute_http_deadline(self) -> None:
        run, _calls = fake_dbus("running")
        started = time.monotonic()
        with SlowDripSupervisor(drip="headers") as url:
            result = lifepo4wered_host_state.confirm_host_teardown(
                deadline=started + 0.2,
                supervisor_token="token",
                supervisor_url=url,
                run=run,
            )
            elapsed = time.monotonic() - started

        self.assertFalse(result)
        self.assertLess(elapsed, 0.5)

    def test_slow_drip_body_cannot_extend_the_absolute_http_deadline(self) -> None:
        run, _calls = fake_dbus("running")
        started = time.monotonic()
        with SlowDripSupervisor(drip="body") as url:
            result = lifepo4wered_host_state.confirm_host_teardown(
                deadline=started + 0.2,
                supervisor_token="token",
                supervisor_url=url,
                run=run,
            )
            elapsed = time.monotonic() - started

        self.assertFalse(result)
        self.assertLess(elapsed, 0.5)

    def test_slow_dbus_reserves_time_for_authoritative_supervisor_shutdown(self) -> None:
        run, calls = fake_dbus("running", delay=1.0)
        started = time.monotonic()
        with LocalSupervisor(200, {"result": "ok", "data": {"state": "shutdown"}}) as url:
            self.assertTrue(
                lifepo4wered_host_state.confirm_host_teardown(
                    deadline=started + 0.4,
                    supervisor_token="token",
                    supervisor_url=url,
                    run=run,
                )
            )
        self.assertLessEqual(calls[0][1], 0.2)

    def test_expired_deadline_performs_no_probe(self) -> None:
        run, calls = fake_dbus("stopping")
        self.assertFalse(
            lifepo4wered_host_state.confirm_host_teardown(
                deadline=time.monotonic() - 1,
                supervisor_token="token",
                supervisor_url="http://127.0.0.1:1/info",
                run=run,
            )
        )
        self.assertEqual(calls, [])
if __name__ == "__main__":
    unittest.main()
