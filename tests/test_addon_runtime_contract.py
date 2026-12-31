import os
import pathlib
import subprocess
import tempfile
import unittest

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
RUN_SH_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "run.sh"


class RunScriptContractTests(unittest.TestCase):
    def test_missing_mqtt_service_hands_off_to_the_supervisor_before_preflight(self) -> None:
        """The entrypoint must start power supervision even when MQTT metadata is absent."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            fake_supervisor = root / "fake-supervisor.py"
            invocation = root / "supervisor-invocation"
            bash_environment = root / "bash-environment"
            fake_supervisor.write_text(
                "import pathlib, sys\n"
                f"pathlib.Path({str(invocation)!r}).write_text(' '.join(sys.argv[1:]), encoding='utf-8')\n",
                encoding="utf-8",
            )
            bash_environment.write_text(
                "bashio::config() {\n"
                "  case \"$1\" in\n"
                "    mqtt_tls) echo false ;;\n"
                "    poll_interval_seconds) echo 30 ;;\n"
                "    mqtt_discovery_prefix) echo homeassistant ;;\n"
                "    mqtt_topic_prefix) echo lifepo4wered ;;\n"
                "    device_name) echo 'LiFePO4wered Pi' ;;\n"
                "    device_identifier) echo lifepo4wered_pi ;;\n"
                "    include_variables) echo null ;;\n"
                "    log_level) echo info ;;\n"
                "    persist_to_flash) echo false ;;\n"
                "    *) echo null ;;\n"
                "  esac\n"
                "}\n"
                "bashio::services() { return 1; }\n"
                "bashio::var.is_empty() { [ -z \"$1\" ] || [ \"$1\" = null ]; }\n"
                "bashio::log.fatal() { :; }\n"
                "bashio::log.warning() { :; }\n"
                "bashio::log.info() { :; }\n",
                encoding="utf-8",
            )
            environment = os.environ.copy()
            environment.update(
                {
                    "BASH_ENV": str(bash_environment),
                    "LIFEPO4WERED_SUPERVISOR_PROGRAM": str(fake_supervisor),
                }
            )
            completed = subprocess.run(
                ["bash", str(RUN_SH_PATH)],
                env=environment,
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertTrue(invocation.exists(), completed.stdout + completed.stderr)
            self.assertIn("--mqtt-config-program", invocation.read_text(encoding="utf-8"))

if __name__ == "__main__":
    unittest.main()
