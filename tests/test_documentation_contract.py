import pathlib
import unittest

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
DOCUMENTATION_PATHS = (
    PROJECT_ROOT / "README.md",
    PROJECT_ROOT / "lifepo4wered_pi" / "README.md",
    PROJECT_ROOT / "lifepo4wered_pi" / "DOCS.md",
)


class HostSetupDocumentationTests(unittest.TestCase):
    def test_docs_require_i2c_and_uart_host_setup(self) -> None:
        for path in DOCUMENTATION_PATHS:
            with self.subTest(path=path):
                content = path.read_text(encoding="utf-8")

                self.assertIn("GPIO2/GPIO3", content)
                self.assertIn("GPIO14/TX", content)
                self.assertIn("serial login console", content)
                self.assertIn("https://www.home-assistant.io/common-tasks/os/", content)
                self.assertIn("reboot", content.lower())
                self.assertIn("/dev/i2c-1", content)

    def test_docs_warn_about_uart_tx_conflicts(self) -> None:
        for path in DOCUMENTATION_PATHS:
            with self.subTest(path=path):
                content = path.read_text(encoding="utf-8")

                self.assertIn("holds TX high after shutdown", content)

    def test_docs_explain_shutdown_timeout_fallback_without_uart(self) -> None:
        for path in DOCUMENTATION_PATHS:
            with self.subTest(path=path):
                content = path.read_text(encoding="utf-8")

                self.assertIn("actual host shutdown completion", content)
                self.assertIn("not proof that Home Assistant OS is safe to power off", content)


if __name__ == "__main__":
    unittest.main()
