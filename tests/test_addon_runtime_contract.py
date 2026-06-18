import pathlib
import unittest

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
DOCKERFILE_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "Dockerfile"
RUN_SH_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "run.sh"


class DockerfileContractTests(unittest.TestCase):
    def test_dockerfile_builds_and_installs_daemon_binary(self) -> None:
        content = DOCKERFILE_PATH.read_text(encoding="utf-8")
        self.assertIn("build/lifepo4wered-daemon", content)
        self.assertIn("/usr/local/sbin/lifepo4wered-daemon", content)


class RunScriptContractTests(unittest.TestCase):
    def test_run_script_starts_daemon_foreground(self) -> None:
        content = RUN_SH_PATH.read_text(encoding="utf-8")
        self.assertIn("/usr/local/sbin/lifepo4wered-daemon -f", content)

    def test_run_script_traps_and_stops_daemon(self) -> None:
        content = RUN_SH_PATH.read_text(encoding="utf-8")
        self.assertIn("trap", content)
        self.assertIn("kill", content)


if __name__ == "__main__":
    unittest.main()
