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

    def test_run_script_can_apply_ups_timeout_configuration(self) -> None:
        content = RUN_SH_PATH.read_text(encoding="utf-8")
        self.assertIn('/usr/local/bin/lifepo4wered-cli set "${register_key}" "${register_value}"', content)
        self.assertIn('actual_value="$(get_register_value "${register_key}")"', content)
        self.assertIn('if [ "${actual_value}" != "${register_value}" ]; then', content)
        self.assertIn('apply_timeout_register "pi_boot_timeout_seconds" "PI_BOOT_TO"', content)
        self.assertIn('apply_timeout_register "pi_shutdown_timeout_seconds" "PI_SHDN_TO"', content)
        self.assertNotIn('register_value="$(((timeout_seconds + 9) / 10))"', content)

    def test_run_script_can_apply_autoboot_and_waketime_configuration(self) -> None:
        content = RUN_SH_PATH.read_text(encoding="utf-8")
        self.assertIn('apply_auto_boot_mode_register "auto_boot_mode"', content)
        self.assertIn('apply_integer_register "wake_time_minutes" "WAKE_TIME" "0" "65535"', content)

    def test_run_script_can_persist_config_to_flash(self) -> None:
        content = RUN_SH_PATH.read_text(encoding="utf-8")
        self.assertIn('persist_config="$(bashio::config \'persist_to_flash\')"', content)
        self.assertIn('/usr/local/bin/lifepo4wered-cli set "CFG_WRITE" "0x46"', content)

    def test_run_script_logs_unmanaged_register_state(self) -> None:
        content = RUN_SH_PATH.read_text(encoding="utf-8")
        self.assertIn('log_unmanaged_register_state "pi_boot_timeout_seconds" "PI_BOOT_TO"', content)
        self.assertIn('log_unmanaged_register_state "pi_shutdown_timeout_seconds" "PI_SHDN_TO"', content)
        self.assertIn('log_unmanaged_register_state "auto_boot_mode" "AUTO_BOOT"', content)
        self.assertIn('log_unmanaged_register_state "wake_time_minutes" "WAKE_TIME"', content)

    def test_run_script_traps_and_stops_daemon(self) -> None:
        content = RUN_SH_PATH.read_text(encoding="utf-8")
        self.assertIn("trap", content)
        self.assertIn("kill", content)


if __name__ == "__main__":
    unittest.main()
