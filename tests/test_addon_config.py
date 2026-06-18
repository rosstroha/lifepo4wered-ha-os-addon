import pathlib
import re
import unittest

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "config.yaml"
DOCS_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "DOCS.md"
TRANSLATIONS_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "translations" / "en.yaml"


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
            {"mqtt_host", "mqtt_port", "mqtt_username", "mqtt_password", "include_variables"},
        )


if __name__ == "__main__":
    unittest.main()
