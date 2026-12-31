import json
import os
import pathlib
import subprocess
import tempfile
import time
import unittest

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
DOCKERFILE_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "Dockerfile"
HELPER_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "app" / "lifepo4wered_host_shutdown.sh"
PATCH_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "patches" / "lifepo4wered-daemon-supervisor-shutdown.patch"
SUPERVISOR_SHUTDOWN_URL = "http://supervisor/host/shutdown"


class VendorDaemonPatchTests(unittest.TestCase):
    def test_dockerfile_applies_the_maintained_shutdown_patch(self) -> None:
        content = DOCKERFILE_PATH.read_text(encoding="utf-8")

        self.assertIn("lifepo4wered-daemon-supervisor-shutdown.patch", content)
        self.assertIn("patch -d /tmp/lifepo4wered-src -p1", content)

    def test_patch_replaces_only_the_non_systemd_container_shutdown(self) -> None:
        self.assertTrue(PATCH_PATH.exists(), f"Missing maintained patch: {PATCH_PATH}")
        if not PATCH_PATH.exists():
            return

        changes = [
            line
            for line in PATCH_PATH.read_text(encoding="utf-8").splitlines()
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
        ]

        self.assertEqual(
            changes,
            [
                '-  char *params[3] = {"init", "0", NULL};',
                '-  execv("/sbin/init", params);',
                '+  char *params[2] = {"lifepo4wered-host-shutdown", NULL};',
                '+  execv("/usr/local/sbin/lifepo4wered-host-shutdown", params);',
            ],
        )


class HostShutdownHelperTests(unittest.TestCase):
    def run_helper(self, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(HELPER_PATH)], capture_output=True, check=False, env=env, text=True)

    def make_fake_curl(self, directory: pathlib.Path, *, wait_for_release: bool = False) -> pathlib.Path:
        curl_path = directory / "curl"
        wait = (
            'while [ ! -e "${FAKE_CURL_RELEASE}" ]; do sleep 0.01; done\n'
            if wait_for_release
            else ""
        )
        curl_path.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$@\" > \"${FAKE_CURL_ARGS}\"\n"
            + wait
            + "exit \"${FAKE_CURL_STATUS:-0}\"\n",
            encoding="utf-8",
        )
        curl_path.chmod(0o755)
        return curl_path

    def helper_environment(self, fake_curl_dir: pathlib.Path, args_path: pathlib.Path) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{fake_curl_dir}:{env['PATH']}"
        env["FAKE_CURL_ARGS"] = str(args_path)
        env["LIFEPO4WERED_UPS_SHUTDOWN_HANDOFF_PATH"] = str(args_path.parent / "ups-handoff.json")
        env["LIFEPO4WERED_UPS_SHUTDOWN_HANDOFF_NONCE"] = "0123456789abcdef0123456789abcdef"
        return env

    def test_helper_requires_a_supervisor_token_without_calling_curl(self) -> None:
        self.assertTrue(HELPER_PATH.exists(), f"Missing host-shutdown helper: {HELPER_PATH}")
        if not HELPER_PATH.exists():
            return

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = pathlib.Path(temp_dir)
            args_path = temp_path / "curl-args"
            self.make_fake_curl(temp_path)
            env = self.helper_environment(temp_path, args_path)
            env.pop("SUPERVISOR_TOKEN", None)

            result = self.run_helper(env)
            curl_called = args_path.exists()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SUPERVISOR_TOKEN", result.stderr)
        self.assertFalse(curl_called)
        self.assertNotIn("/sbin/init", result.stdout + result.stderr)

    def test_helper_posts_authenticated_non_forced_host_shutdown(self) -> None:
        self.assertTrue(HELPER_PATH.exists(), f"Missing host-shutdown helper: {HELPER_PATH}")
        if not HELPER_PATH.exists():
            return

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = pathlib.Path(temp_dir)
            args_path = temp_path / "curl-args"
            self.make_fake_curl(temp_path)
            env = self.helper_environment(temp_path, args_path)
            env["SUPERVISOR_TOKEN"] = "test-supervisor-token"

            result = self.run_helper(env)
            curl_args = args_path.read_text(encoding="utf-8").splitlines()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            curl_args,
            [
                "--fail",
                "--silent",
                "--show-error",
                "--connect-timeout",
                "5",
                "--max-time",
                "15",
                "--request",
                "POST",
                "--header",
                "Authorization: Bearer test-supervisor-token",
                "--header",
                "Content-Type: application/json",
                "--data",
                "{}",
                SUPERVISOR_SHUTDOWN_URL,
            ],
        )
        self.assertNotIn("force", " ".join(curl_args).lower())
        self.assertIn("accepted", result.stdout.lower())

    def test_helper_persists_an_authenticated_handoff_before_a_sleeping_post(self) -> None:
        """Removing the pre-POST handoff must make this test fail before curl starts."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = pathlib.Path(temp_dir)
            args_path = temp_path / "curl-args"
            release_path = temp_path / "release-curl"
            self.make_fake_curl(temp_path, wait_for_release=True)
            env = self.helper_environment(temp_path, args_path)
            env["SUPERVISOR_TOKEN"] = "test-supervisor-token"
            env["FAKE_CURL_RELEASE"] = str(release_path)
            process = subprocess.Popen(
                [str(HELPER_PATH)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                deadline = time.monotonic() + 2
                while not args_path.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(args_path.exists(), "the fake curl did not begin its sleeping POST")
                handoff_path = pathlib.Path(env["LIFEPO4WERED_UPS_SHUTDOWN_HANDOFF_PATH"])
                handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
                self.assertEqual(set(handoff), {"schema_version", "runtime_nonce", "daemon_pid", "handoff_started"})
                self.assertEqual(handoff["schema_version"], 1)
                self.assertEqual(handoff["runtime_nonce"], "0123456789abcdef0123456789abcdef")
                self.assertEqual(handoff["daemon_pid"], process.pid)
                self.assertGreater(handoff["handoff_started"], 0)
                release_path.touch()
                stdout, stderr = process.communicate(timeout=2)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)

        self.assertEqual(process.returncode, 0, stdout + stderr)

    def test_helper_fails_without_container_shutdown_fallback_when_supervisor_rejects_or_times_out(self) -> None:
        self.assertTrue(HELPER_PATH.exists(), f"Missing host-shutdown helper: {HELPER_PATH}")
        if not HELPER_PATH.exists():
            return

        for curl_status, scenario in ((22, "rejects"), (28, "times out")):
            with self.subTest(scenario=scenario):
                with tempfile.TemporaryDirectory() as temp_dir:
                    temp_path = pathlib.Path(temp_dir)
                    args_path = temp_path / "curl-args"
                    self.make_fake_curl(temp_path)
                    env = self.helper_environment(temp_path, args_path)
                    env["SUPERVISOR_TOKEN"] = "test-supervisor-token"
                    env["FAKE_CURL_STATUS"] = str(curl_status)

                    result = self.run_helper(env)
                    curl_called = args_path.exists()

                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(curl_called)
                self.assertIn("critical", result.stderr.lower())
                self.assertIn("supervisor", result.stderr.lower())
                self.assertNotIn("/sbin/init", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
