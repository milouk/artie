"""Tests for the translation API; no GUI or ScreenScraper account needed."""

import os
import struct
import symtable
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import i18n
from i18n import _, N_, ngettext, pgettext


def _write_catalog(path: Path) -> None:
    """Write a small real GNU MO catalog without external dependencies."""
    messages = {
        "": "Content-Type: text/plain; charset=UTF-8\nPlural-Forms: nplurals=2; plural=(n != 1);\n",
        "Back": "Terug",
        "{count} game\0{count} games": "{count} spel\0{count} spellen",
        "noun\x04Back": "Achterkant",
    }
    pairs = sorted((key.encode(), value.encode()) for key, value in messages.items())
    size = len(pairs)
    originals = b""
    translations = b""
    originals_table = []
    translations_table = []
    originals_start = 28 + size * 16
    translations_start = originals_start + sum(len(key) + 1 for key, _value in pairs)
    for key, value in pairs:
        originals_table.append((len(key), originals_start + len(originals)))
        translations_table.append((len(value), translations_start + len(translations)))
        originals += key + b"\0"
        translations += value + b"\0"
    data = struct.pack("<7I", 0x950412DE, 0, size, 28, 28 + 8 * size, 0, 0)
    for length, offset in originals_table + translations_table:
        data += struct.pack("<2I", length, offset)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data + originals + translations)


class I18nTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(i18n.configure, "en")
        self.localedir = Path(self.temp.name)
        _write_catalog(self.localedir / "nl" / "LC_MESSAGES" / "artie.mo")
        self.muos_language_file = self.localedir / "muos-language"
        language_file_patch = patch.object(i18n, "MUOS_LANGUAGE_FILE", self.muos_language_file)
        language_file_patch.start()
        self.addCleanup(language_file_patch.stop)

    def test_default_language_is_english(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            i18n.configure(localedir=self.localedir)
        self.assertEqual(_("Back"), "Back")

    def test_explicit_dutch_translation(self) -> None:
        i18n.configure("nl", self.localedir)
        self.assertEqual(_("Back"), "Terug")

    def test_regional_dutch_falls_back_to_dutch(self) -> None:
        i18n.configure("nl-BE.UTF-8", self.localedir)
        self.assertEqual(_("Back"), "Terug")

    def test_environment_language(self) -> None:
        with patch.dict(os.environ, {"ARTIE_LANG": "nl"}):
            i18n.configure(localedir=self.localedir)
        self.assertEqual(_("Back"), "Terug")

    def test_muos_dutch(self) -> None:
        with patch.dict(os.environ, {"ARTIE_MUOS_LANG": "Dutch"}, clear=True):
            i18n.configure(localedir=self.localedir)
        self.assertEqual(_("Back"), "Terug")

    def test_muos_language_trims_whitespace_and_ignores_case(self) -> None:
        with patch.dict(os.environ, {"ARTIE_MUOS_LANG": "  DUTCH\n"}, clear=True):
            i18n.configure(localedir=self.localedir)
        self.assertEqual(_("Back"), "Terug")

    def test_muos_american_english(self) -> None:
        with patch.dict(os.environ, {"ARTIE_MUOS_LANG": "English (American)"}, clear=True):
            i18n.configure(localedir=self.localedir)
        self.assertEqual(_("Back"), "Back")

    def test_muos_unsupported_language_falls_back(self) -> None:
        with patch.dict(os.environ, {"ARTIE_MUOS_LANG": "Unknown language"}, clear=True):
            i18n.configure(localedir=self.localedir)
        self.assertEqual(_("Back"), "Back")

    def test_muos_settings_file_fallback(self) -> None:
        self.muos_language_file.write_text("Dutch\n", encoding="utf-8")
        with patch.dict(os.environ, {}, clear=True):
            i18n.configure(localedir=self.localedir)
        self.assertEqual(_("Back"), "Terug")

    def test_launcher_language_overrides_muos_settings_file(self) -> None:
        self.muos_language_file.write_text("Dutch", encoding="utf-8")
        with patch.dict(os.environ, {"ARTIE_MUOS_LANG": "English (American)"}, clear=True):
            i18n.configure(localedir=self.localedir)
        self.assertEqual(_("Back"), "Back")

    def test_artie_language_overrides_muos_settings_file(self) -> None:
        self.muos_language_file.write_text("Dutch", encoding="utf-8")
        with patch.dict(os.environ, {"ARTIE_LANG": "en"}, clear=True):
            i18n.configure(localedir=self.localedir)
        self.assertEqual(_("Back"), "Back")

    def test_invalid_muos_settings_file_falls_back(self) -> None:
        self.muos_language_file.write_bytes(b"\xff")
        with patch.dict(os.environ, {}, clear=True):
            i18n.configure(localedir=self.localedir)
        self.assertEqual(_("Back"), "Back")

    def test_artie_language_overrides_muos_language(self) -> None:
        with patch.dict(os.environ, {"ARTIE_LANG": "en", "ARTIE_MUOS_LANG": "Dutch"}, clear=True):
            i18n.configure(localedir=self.localedir)
        self.assertEqual(_("Back"), "Back")

    def test_empty_artie_language_uses_muos_language(self) -> None:
        with patch.dict(os.environ, {"ARTIE_LANG": "", "ARTIE_MUOS_LANG": "Dutch"}, clear=True):
            i18n.configure(localedir=self.localedir)
        self.assertEqual(_("Back"), "Terug")

    def test_explicit_language_overrides_environment(self) -> None:
        with patch.dict(os.environ, {"ARTIE_LANG": "nl"}):
            i18n.configure("en", self.localedir)
        self.assertEqual(_("Back"), "Back")

    def test_unsupported_language_and_message_fall_back(self) -> None:
        i18n.configure("fr", self.localedir)
        self.assertEqual(_("Back"), "Back")
        i18n.configure("nl", self.localedir)
        self.assertEqual(_("Unknown message"), "Unknown message")

    def test_invalid_language_falls_back(self) -> None:
        i18n.configure("../nl", self.localedir)
        self.assertEqual(_("Back"), "Back")

    def test_imported_function_uses_current_language(self) -> None:
        i18n.configure("en", self.localedir)
        self.assertEqual(_("Back"), "Back")
        i18n.configure("nl", self.localedir)
        self.assertEqual(_("Back"), "Terug")

    def test_plural_and_context(self) -> None:
        i18n.configure("nl", self.localedir)
        self.assertEqual(ngettext("{count} game", "{count} games", 1).format(count=1), "1 spel")
        self.assertEqual(ngettext("{count} game", "{count} games", 2).format(count=2), "2 spellen")
        self.assertEqual(pgettext("noun", "Back"), "Achterkant")
        self.assertEqual(N_("Back"), "Back")

    def test_ui_translation_alias_is_not_shadowed(self) -> None:
        """The conventional discard variable '_' must not shadow gettext."""
        source = Path(__file__).resolve().parents[1] / "src"
        for filename in ("app.py", "settings.py", "graphic.py"):
            path = source / filename
            tables = [symtable.symtable(path.read_text(encoding="utf-8"), str(path), "exec")]
            while tables:
                table = tables.pop()
                tables.extend(table.get_children())
                if table.get_type() == "function" and "_" in table.get_identifiers():
                    symbol = table.lookup("_")
                    self.assertFalse(
                        symbol.is_local() and symbol.is_referenced(),
                        f"Local '_' shadows the translation function in {filename}:{table.get_name()}",
                    )

    def test_source_catalog_path(self) -> None:
        src_file = self.localedir / "src" / "i18n.py"
        with patch.object(i18n, "__file__", str(src_file)):
            self.assertEqual(i18n._default_localedir(), (self.localedir / "locales").resolve())

    def test_frozen_catalog_path(self) -> None:
        executable = self.localedir / "app"
        expected = executable.parent / "locales"
        _write_catalog(expected / "nl" / "LC_MESSAGES" / "artie.mo")
        with patch.object(sys, "frozen", True, create=True):
            with patch.object(sys, "executable", str(executable)):
                i18n.configure("nl")
                self.assertEqual(_("Back"), "Terug")

    def test_corrupt_catalog_falls_back(self) -> None:
        (self.localedir / "nl" / "LC_MESSAGES" / "artie.mo").write_bytes(b"not a catalog")
        with self.assertLogs("i18n", level="WARNING"):
            i18n.configure("nl", self.localedir)
        self.assertEqual(_("Back"), "Back")


class CompiledCatalogTests(unittest.TestCase):
    @unittest.skipUnless(
        (Path(__file__).resolve().parents[1] / "locales/nl/LC_MESSAGES/artie.mo").is_file(),
        "Compile the catalogs with pybabel first",
    )
    def test_compiled_dutch_catalog(self) -> None:
        """Check the real catalog produced by the translation build step."""
        self.addCleanup(i18n.configure, "en")
        i18n.configure("nl")
        self.assertEqual(_("SETTINGS"), "INSTELLINGEN")
        self.assertEqual(ngettext("{count} ROM", "{count} ROMs", 2).format(count=2), "2 ROM's")
        self.assertEqual(pgettext("media badge", "B"), "O")
        self.assertEqual(
            ngettext(
                "API cache: {entries} entry, hit rate: {hit_rate:.1f}%",
                "API cache: {entries} entries, hit rate: {hit_rate:.1f}%",
                2,
            ).format(entries=2, hit_rate=97.5),
            "API-cache: 2 items, trefpercentage: 97.5%",
        )


if __name__ == "__main__":
    unittest.main()
