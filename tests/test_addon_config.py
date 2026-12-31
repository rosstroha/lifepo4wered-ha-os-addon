import pathlib
import re
import unittest

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "config.yaml"
DOCS_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "DOCS.md"
TRANSLATIONS_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "translations" / "en.yaml"
REPOSITORY_PATH = PROJECT_ROOT / "repository.yaml"


def parse_top_level_mapping(content: str, section: str) -> dict[str, str]:
    lines = content.splitlines()
    in_section = False
    values: dict[str, str] = {}

    for line in lines:
        if not in_section:
            if line.strip() == f"{section}:":
                in_section = True
            continue

        if not line.strip():
            continue

        if not line.startswith("  "):
            break

        if line.startswith("    "):
            continue

        key, _, raw_value = line.strip().partition(":")
        values[key] = raw_value.strip()

    return values


def parse_root_mapping(content: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in content.splitlines():
        if not line.strip() or line.startswith(" "):
            continue
        key, _, raw_value = line.partition(":")
        values[key.strip()] = raw_value.strip()
    return values


def strip_yaml_string(value: str) -> str:
    value = value.strip()
    if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
        return value[1:-1]
    return value


def parse_translation_descriptions(content: str) -> dict[str, str]:
    descriptions: dict[str, str] = {}
    current_key: str | None = None

    for line in content.splitlines():
        if line.startswith("  ") and not line.startswith("    ") and line.strip().endswith(":"):
            current_key = line.strip()[:-1]
            continue
        if current_key and line.startswith("    description:"):
            _, _, raw_description = line.partition(":")
            descriptions[current_key] = raw_description.strip()

    return descriptions


def parse_docs_optional_keys(content: str) -> set[str]:
    keys: set[str] = set()
    for line in content.splitlines():
        match = re.match(r"- `([^`]+)`: Optional", line.strip())
        if match:
            keys.add(match.group(1))
    return keys


class AddonConfigSchemaTests(unittest.TestCase):
    def test_optional_fields_are_consistent_between_docs_and_translations(self) -> None:
        docs_optional = parse_docs_optional_keys(DOCS_PATH.read_text(encoding="utf-8"))
        translation_descriptions = parse_translation_descriptions(TRANSLATIONS_PATH.read_text(encoding="utf-8"))
        translation_optional = {
            key for key, description in translation_descriptions.items() if description.startswith("Optional")
        }

        self.assertEqual(docs_optional, translation_optional)

    def test_fields_described_as_optional_are_truly_optional_in_schema(self) -> None:
        options = parse_top_level_mapping(CONFIG_PATH.read_text(encoding="utf-8"), "options")
        schema = parse_top_level_mapping(CONFIG_PATH.read_text(encoding="utf-8"), "schema")
        translation_descriptions = parse_translation_descriptions(TRANSLATIONS_PATH.read_text(encoding="utf-8"))
        optional_keys = [key for key, description in translation_descriptions.items() if description.startswith("Optional")]

        self.assertGreater(len(optional_keys), 0)
        for key in optional_keys:
            self.assertNotIn(key, options, f"{key} should not be in options defaults if it is optional")
            self.assertIn(key, schema, f"{key} missing in schema")
            self.assertTrue(
                strip_yaml_string(schema[key]).endswith("?"),
                f"{key} schema should be optional, got {schema[key]}",
            )


class OptionalKeyCoverageTests(unittest.TestCase):
    def test_expected_optional_keys(self) -> None:
        docs_optional = parse_docs_optional_keys(DOCS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(
            docs_optional,
            {
                "mqtt_host",
                "mqtt_port",
                "mqtt_username",
                "mqtt_password",
                "include_variables",
                "pi_boot_timeout_seconds",
                "pi_shutdown_timeout_seconds",
                "auto_boot_mode",
                "wake_time_minutes",
            },
        )


class UpsOptionRangeTests(unittest.TestCase):
    def test_timeout_schema_matches_register_capacity(self) -> None:
        schema = parse_top_level_mapping(CONFIG_PATH.read_text(encoding="utf-8"), "schema")
        self.assertEqual(strip_yaml_string(schema["pi_boot_timeout_seconds"]), "int(0,2550)?")
        self.assertEqual(strip_yaml_string(schema["pi_shutdown_timeout_seconds"]), "int(0,2550)?")

    def test_wake_time_schema_matches_register_capacity(self) -> None:
        schema = parse_top_level_mapping(CONFIG_PATH.read_text(encoding="utf-8"), "schema")
        self.assertEqual(strip_yaml_string(schema["wake_time_minutes"]), "int(0,65535)?")


class UpdateMetadataTests(unittest.TestCase):
    def test_safety_release_version_is_0_2_5(self) -> None:
        addon_map = parse_root_mapping(CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(strip_yaml_string(addon_map["version"]), "0.2.5")

    def test_repository_and_addon_urls_use_published_repo(self) -> None:
        expected_repo_url = "https://github.com/rosstroha/lifepo4wered-ha-os-addon"

        repository_map = parse_root_mapping(REPOSITORY_PATH.read_text(encoding="utf-8"))
        addon_map = parse_root_mapping(CONFIG_PATH.read_text(encoding="utf-8"))

        self.assertEqual(strip_yaml_string(repository_map["url"]), expected_repo_url)
        self.assertEqual(strip_yaml_string(addon_map["url"]), expected_repo_url)

    def test_addon_config_uses_local_build_mode(self) -> None:
        addon_map = parse_root_mapping(CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertNotIn("image", addon_map)

    def test_addon_config_enables_supervisor_api_for_ups_shutdown(self) -> None:
        addon_map = parse_root_mapping(CONFIG_PATH.read_text(encoding="utf-8"))

        self.assertEqual(addon_map.get("hassio_api"), "true")


if __name__ == "__main__":
    unittest.main()
