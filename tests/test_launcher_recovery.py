from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
SUPERVISOR_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "app" / "lifepo4wered_supervisor.py"


CHILD_SCRIPT = r'''#!/usr/bin/env python3
import json
import os
import pathlib
import signal
import sys
import time

role = pathlib.Path(sys.argv[0]).name
log = pathlib.Path(os.environ["PROCESS_LOG"])

def record(value):
    with log.open("a", encoding="utf-8") as stream:
        stream.write(value + "\n")
        stream.flush()

if role == "fake-cli":
    pi_file = os.environ.get("PI_VALUE_FILE")
    print(pathlib.Path(pi_file).read_text(encoding="utf-8").strip() if pi_file else "1")
    raise SystemExit(0)

if role == "fake-mqtt-config":
    sys.stdout.buffer.write(b"unused\0" b"1883\0" b"\0" b"\0" b"false\0" b"30\0" b"homeassistant\0" b"lifepo4wered\0" b"LiFePO4wered Pi\0" b"lifepo4wered_pi\0" b"\0" b"INFO\0")
    raise SystemExit(0)

if role == "fake-lifecycle":
    generation = sys.argv[sys.argv.index("--controller-generation") + 1]
    daemon_pid = sys.argv[sys.argv.index("--daemon-pid") + 1]
    record(f"lifecycle:{generation}:{daemon_pid}")
    if "WRITE_PHASE" in os.environ and os.environ.get("WRITE_PHASE_GENERATION", generation) == generation:
        marker_path = pathlib.Path(sys.argv[sys.argv.index("--transition-marker") + 1])
        marker_path.write_text(json.dumps({
            "schema_version": 1,
            "runtime_nonce": sys.argv[sys.argv.index("--runtime-nonce") + 1],
            "daemon_pid": int(daemon_pid),
            "controller_generation": int(generation),
            "phase": os.environ["WRITE_PHASE"],
            "phase_started": time.monotonic(),
        }), encoding="utf-8")
    if generation == "1" and os.environ.get("FIRST_LIFECYCLE_EXIT", "75") != "stay":
        time.sleep(float(os.environ.get("LIFECYCLE_EXIT_DELAY", "0")))
        raise SystemExit(int(os.environ.get("FIRST_LIFECYCLE_EXIT", "75")))

if role == "fake-bridge" and "FIRST_BRIDGE_EXIT" in os.environ:
    count_file = pathlib.Path(os.environ["BRIDGE_COUNT_FILE"])
    count = int(count_file.read_text(encoding="utf-8")) + 1 if count_file.exists() else 1
    count_file.write_text(str(count), encoding="utf-8")
    if count == 1:
        raise SystemExit(int(os.environ["FIRST_BRIDGE_EXIT"]))

if role == "fake-daemon":
    count_file = pathlib.Path(os.environ["DAEMON_COUNT_FILE"])
    count = int(count_file.read_text(encoding="utf-8")) + 1 if count_file.exists() else 1
    count_file.write_text(str(count), encoding="utf-8")
    pi_file = pathlib.Path(os.environ["PI_VALUE_FILE"])
    pi_file.write_text(os.environ.get("INITIAL_PI_RUNNING", "1") if count == 1 else "1", encoding="utf-8")
    if count == 1 and "FIRST_DAEMON_EXIT" in os.environ:
        raise SystemExit(int(os.environ["FIRST_DAEMON_EXIT"]))

record(f"start:{role}:{os.getpid()}")

def stop(signum, _frame):
    record(f"signal:{role}:{signum}")
    if role == "fake-lifecycle" and os.environ.get("LIFECYCLE_IGNORE_TERM") == "true":
        return
    raise SystemExit(0)

signal.signal(signal.SIGTERM, stop)
while True:
    time.sleep(0.05)
'''


class LauncherSubprocessTests(unittest.TestCase):
    def wait_for(self, path: pathlib.Path, text: str, timeout: float = 8.0) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            content = path.read_text(encoding="utf-8") if path.exists() else ""
            if text in content:
                return content
            time.sleep(0.05)
        self.fail(f"Timed out waiting for {text!r}; log={content!r}")

    def start_launcher(self, root: pathlib.Path, **overrides: str) -> tuple[subprocess.Popen, pathlib.Path]:
        child = root / "child.py"
        child.write_text(CHILD_SCRIPT, encoding="utf-8")
        child.chmod(0o755)
        for name in ("fake-daemon", "fake-lifecycle", "fake-bridge", "fake-cli", "fake-mqtt-config"):
            (root / name).symlink_to(child)
        log = root / "process.log"
        env = os.environ.copy()
        env.update(
            {
                "PROCESS_LOG": str(log),
                "PI_VALUE_FILE": str(root / "pi-running"),
                "DAEMON_COUNT_FILE": str(root / "daemon-count"),
            }
        )
        env.update(overrides)
        return (
            subprocess.Popen(
                [
                    sys.executable,
                    str(SUPERVISOR_PATH),
                    "--daemon-program", str(root / "fake-daemon"),
                    "--lifecycle-program", str(root / "fake-lifecycle"),
                    "--bridge-program", str(root / "fake-bridge"),
                    "--cli-path", str(root / "fake-cli"),
                    "--marker-path", str(root / "transition.json"),
                    "--supervisor-url", "http://127.0.0.1:1/info",
                    "--mqtt-config-program", str(root / "fake-mqtt-config"),
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ),
            log,
        )

    def test_unmarked_lifecycle_exit_75_restarts_with_the_verified_daemon_pid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            process, log = self.start_launcher(root)
            try:
                content = self.wait_for(log, "lifecycle:2:")
                lifecycle_lines = [line for line in content.splitlines() if line.startswith("lifecycle:")]
                first_pid = lifecycle_lines[0].split(":")[2]
                second_pid = lifecycle_lines[1].split(":")[2]
                self.assertEqual(first_pid, second_pid)
                process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=8)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)

        self.assertEqual(process.returncode, 128 + signal.SIGTERM, stdout + stderr)
        self.assertNotIn("signal:fake-daemon:15", content)

    def test_unmarked_daemon_failure_is_deferred_until_recovery_then_propagated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            process, log = self.start_launcher(
                root,
                FIRST_DAEMON_EXIT="42",
                FIRST_LIFECYCLE_EXIT="stay",
            )
            try:
                stdout, stderr = process.communicate(timeout=8)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)

            content = log.read_text(encoding="utf-8")

        self.assertEqual(process.returncode, 42, stdout + stderr + content)

    def test_initial_daemon_is_verified_before_lifecycle_starts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            process, log = self.start_launcher(
                root,
                INITIAL_PI_RUNNING="0",
                FIRST_LIFECYCLE_EXIT="stay",
            )
            try:
                content = self.wait_for(log, "lifecycle:2:")
                process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=12)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)
            content = log.read_text(encoding="utf-8")
            daemon_count = (root / "daemon-count").read_text(encoding="utf-8")

        self.assertEqual(process.returncode, 128 + signal.SIGTERM, stdout + stderr + content)
        self.assertIn("lifecycle:2:", content)
        self.assertNotIn("lifecycle:1:", content)
        self.assertEqual(daemon_count, "2")

    def test_initial_unmarked_zero_exit_recovers(self) -> None:
        """Only the vendor handoff may retain an initial zero."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            process, log = self.start_launcher(
                root,
                FIRST_DAEMON_EXIT="0",
                INITIAL_PI_RUNNING="0",
            )
            try:
                content = self.wait_for(log, "lifecycle:2:")
                process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=12)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)

            content = log.read_text(encoding="utf-8") if log.exists() else ""
            daemon_count = (root / "daemon-count").read_text(encoding="utf-8")
            pi_running = (root / "pi-running").read_text(encoding="utf-8")

        self.assertEqual(process.returncode, 128 + signal.SIGTERM, stdout + stderr + content)
        self.assertEqual(daemon_count, "2")
        self.assertEqual(pi_running, "1")
        self.assertIn("lifecycle:2:", content)

    def test_expired_live_controller_is_term_killed_and_reaped_before_verified_replacement(self) -> None:
        """A stuck active controller must not outlive its phase deadline or strand PI_RUNNING=0."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            process, log = self.start_launcher(
                root,
                FIRST_LIFECYCLE_EXIT="stay",
                WRITE_PHASE="pi_zero_verified",
                WRITE_PHASE_GENERATION="1",
                LIFECYCLE_IGNORE_TERM="true",
            )
            try:
                content = self.wait_for(log, "lifecycle:2:", timeout=20)
                lifecycle_lines = [line for line in content.splitlines() if line.startswith("lifecycle:")]
                first_controller_pid = int(lifecycle_lines[0].split(":")[2])
                self.assertIn("signal:fake-lifecycle:15", content)
                with self.assertRaises(ProcessLookupError):
                    os.kill(first_controller_pid, 0)
                self.assertEqual((root / "pi-running").read_text(encoding="utf-8"), "1")
                self.assertEqual((root / "daemon-count").read_text(encoding="utf-8"), "2")
                process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=12)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)

        self.assertEqual(process.returncode, 128 + signal.SIGTERM, stdout + stderr + content)

    def test_external_sigterm_trusts_validated_teardown_marker_without_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            process, log = self.start_launcher(
                root,
                INITIAL_PI_RUNNING="1",
                FIRST_LIFECYCLE_EXIT="stay",
                WRITE_PHASE="teardown_confirmed",
            )
            try:
                self.wait_for(root / "transition.json", "teardown_confirmed")
                started = time.monotonic()
                process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=3)
                elapsed = time.monotonic() - started
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)
            content = log.read_text(encoding="utf-8")

        self.assertLess(elapsed, 2.0)
        self.assertEqual(process.returncode, 128 + signal.SIGTERM, stdout + stderr + content)
        self.assertNotIn("lifecycle:2:", content)

    def test_unmarked_lifecycle_failure_restarts_without_stopping_the_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            process, log = self.start_launcher(
                root,
                FIRST_LIFECYCLE_EXIT="1",
                LIFECYCLE_EXIT_DELAY="0.2",
            )
            try:
                content = self.wait_for(log, "lifecycle:2:")
                process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=8)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)
            content = log.read_text(encoding="utf-8")

        self.assertEqual(process.returncode, 128 + signal.SIGTERM, stdout + stderr + content)
        self.assertIn("lifecycle:2:", content)
        self.assertNotIn("signal:fake-daemon:15", content)

    def test_unmarked_bridge_failure_restarts_without_stopping_the_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            bridge_count = root / "bridge-count"
            process, log = self.start_launcher(
                root,
                BRIDGE_COUNT_FILE=str(bridge_count),
                FIRST_BRIDGE_EXIT="1",
                FIRST_LIFECYCLE_EXIT="stay",
            )
            try:
                content = self.wait_for(log, "start:fake-bridge:")
                process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=8)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)
            content = log.read_text(encoding="utf-8")
            bridge_restarts = bridge_count.read_text(encoding="utf-8")

        self.assertEqual(process.returncode, 128 + signal.SIGTERM, stdout + stderr + content)
        self.assertEqual(bridge_restarts, "2")
        self.assertNotIn("signal:fake-daemon:15", content)

if __name__ == "__main__":
    unittest.main()
