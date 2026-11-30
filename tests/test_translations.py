"""Every control has a name on screen, in English, in both files.

Home Assistant renders an entity's name from ``strings.json`` at build time and
from ``translations/en.json`` at runtime. A key present in one and missing from
the other shows the user a raw key like ``reminder_interval`` instead of
"Remind me every", and nothing in the test suite or hassfest catches it. So
this file checks the two are identical and that every entity, every option a
select offers, and every field of the config and options flows has a label.

Run: python3 tests/test_translations.py
"""

import importlib.util
import json
import os
import re
import sys
import unittest

BASE = os.path.join(
    os.path.dirname(__file__), "..", "custom_components", "hidratespark_bluetooth_proxy"
)

# Platform module -> the section of strings.json its entities are named in.
PLATFORMS = (
    "binary_sensor", "button", "number", "select", "sensor", "switch", "time",
)


def _load_protocol():
    spec = importlib.util.spec_from_file_location("protocol", os.path.join(BASE, "protocol.py"))
    m = importlib.util.module_from_spec(spec)
    sys.modules["protocol"] = m
    spec.loader.exec_module(m)
    return m


protocol = _load_protocol()

with open(os.path.join(BASE, "strings.json"), encoding="utf-8") as fh:
    STRINGS = json.load(fh)
with open(os.path.join(BASE, "translations", "en.json"), encoding="utf-8") as fh:
    EN = json.load(fh)


def source(platform):
    with open(os.path.join(BASE, f"{platform}.py"), encoding="utf-8") as fh:
        return fh.read()


def keys_in(platform):
    """Every translation_key the platform's entity descriptions declare."""
    return re.findall(r'translation_key="([a-z0-9_]+)"', source(platform))


class TheTwoFilesTest(unittest.TestCase):
    def test_they_are_identical(self):
        # en.json is a copy of strings.json. If they drift, the name a user sees
        # at runtime is not the name hassfest validated.
        self.assertEqual(STRINGS, EN)

    def test_both_have_the_sections_home_assistant_reads(self):
        for name, doc in (("strings.json", STRINGS), ("translations/en.json", EN)):
            with self.subTest(name):
                self.assertIn("config", doc)
                self.assertIn("options", doc)
                self.assertIn("entity", doc)


class EveryEntityIsNamedTest(unittest.TestCase):
    def test_every_platform_has_a_section(self):
        for platform in PLATFORMS:
            with self.subTest(platform):
                self.assertIn(platform, STRINGS["entity"])

    def test_every_entity_has_a_name(self):
        for platform in PLATFORMS:
            section = STRINGS["entity"].get(platform, {})
            for key in keys_in(platform):
                with self.subTest(platform=platform, key=key):
                    self.assertIn(key, section, "no entry in strings.json")
                    self.assertTrue(section[key].get("name"), "entry has no name")

    def test_no_section_names_an_entity_that_no_longer_exists(self):
        for platform in PLATFORMS:
            declared = set(keys_in(platform))
            with self.subTest(platform):
                self.assertEqual(
                    set(STRINGS["entity"].get(platform, {})) - declared,
                    set(),
                    "a leftover translation key: either stale or a typo",
                )

    def test_every_platform_declares_at_least_one_entity(self):
        for platform in PLATFORMS:
            with self.subTest(platform):
                self.assertTrue(keys_in(platform), "found no translation_key at all")


class EveryChoiceIsNamedTest(unittest.TestCase):
    """A select's options are keys, not labels — each needs its own string."""

    def test_the_glow_colours_offered_are_the_colours_we_can_write(self):
        self.assertEqual(
            set(STRINGS["entity"]["select"]["glow_colour"]["state"]),
            set(protocol.GLOW_COLOURS),
        )

    def test_the_glow_styles_offered_are_the_styles_the_bottle_has(self):
        self.assertEqual(
            set(STRINGS["entity"]["select"]["glow_style"]["state"]),
            set(protocol.LIGHTS),
        )

    def test_every_choice_has_a_label(self):
        for key, entry in STRINGS["entity"]["select"].items():
            for option, label in entry.get("state", {}).items():
                with self.subTest(select=key, option=option):
                    self.assertTrue(label.strip(), "an empty label shows the raw key")


class EveryFlowFieldIsLabelledTest(unittest.TestCase):
    def test_every_setup_step_field_has_a_label(self):
        for step, body in STRINGS["config"]["step"].items():
            with self.subTest(step=step):
                self.assertTrue(body.get("title"))
                for field, label in body.get("data", {}).items():
                    self.assertTrue(label.strip(), f"{field} has no label")

    def test_every_options_step_field_has_a_label(self):
        for step, body in STRINGS["options"]["step"].items():
            with self.subTest(step=step):
                for field, label in body.get("data", {}).items():
                    self.assertTrue(label.strip(), f"{field} has no label")

    def test_every_reason_the_setup_can_abort_is_explained(self):
        reasons = re.findall(r'async_abort\(reason="([a-z0-9_]+)"\)', source("config_flow"))
        for reason in reasons:
            with self.subTest(reason):
                self.assertTrue(STRINGS["config"]["abort"].get(reason))


if __name__ == "__main__":
    unittest.main(verbosity=2)
