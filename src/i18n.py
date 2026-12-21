"""Internationalization for Artie using Python's standard gettext module."""

import gettext
import logging
import os
import re
import struct
import sys
from pathlib import Path
from typing import Optional


DOMAIN = "artie"
DEFAULT_LANGUAGE = "en"
MUOS_LANGUAGE_FILE = Path("/opt/muos/config/settings/general/language")
# muOS stores display names rather than gettext locale identifiers.
MUOS_LANGUAGE_CODES = {
    "english": "en",
    "english (american)": "en_US",
    "dutch": "nl",
}
_translation: gettext.NullTranslations = gettext.NullTranslations()


def _default_localedir() -> Path:
    """Find catalogs next to the packaged executable or repository assets."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "locales"
    return Path(__file__).resolve().parents[1] / "locales"


def _normalize_language(language: str) -> str:
    """Accept locale identifiers such as nl, nl-BE and nl_BE.UTF-8."""
    language = language.strip().split(".", 1)[0].split("@", 1)[0]
    language = language.replace("-", "_")
    if not re.fullmatch(r"[A-Za-z]{2,3}(?:_[A-Za-z0-9]{2,8})*", language):
        return DEFAULT_LANGUAGE
    parts = language.split("_")
    parts[0] = parts[0].lower()
    for i in range(1, len(parts)):
        if len(parts[i]) == 2:
            parts[i] = parts[i].upper()
        elif len(parts[i]) == 4 and parts[i].isalpha():
            parts[i] = parts[i].title()
    return "_".join(parts)


def configure(
    language: Optional[str] = None, localedir: Optional[Path] = None
) -> None:
    """Select a language, using English for missing or invalid catalogs.

    An explicit language takes precedence over ARTIE_LANG, followed by the
    language name supplied by the muOS launcher or read from its settings file.
    English is the fallback.
    """
    global _translation
    if language is None:
        language = os.environ.get("ARTIE_LANG", "").strip()
        if not language:
            muos_language = os.environ.get("ARTIE_MUOS_LANG", "").strip()
            if not muos_language:
                # An older launcher can restart a new binary after an OTA
                # update before it knows about ARTIE_MUOS_LANG.
                try:
                    muos_language = MUOS_LANGUAGE_FILE.read_text(encoding="utf-8").strip()
                except (OSError, UnicodeError):
                    muos_language = ""
            language = MUOS_LANGUAGE_CODES.get(muos_language.casefold(), DEFAULT_LANGUAGE)
    language = _normalize_language(language)
    directory = localedir if localedir is not None else _default_localedir()

    try:
        _translation = gettext.translation(
            DOMAIN, localedir=str(directory), languages=[language], fallback=True
        )
    except (OSError, EOFError, ValueError, struct.error) as error:
        logging.getLogger(__name__).warning("Invalid translation catalog: %s", error)
        _translation = gettext.NullTranslations()


def _(message: str) -> str:
    """Translate a message at the time it is displayed."""
    return _translation.gettext(message)


def ngettext(singular: str, plural: str, count: int) -> str:
    """Translate a message using the catalog's plural rules."""
    return _translation.ngettext(singular, plural, count)


def pgettext(context: str, message: str) -> str:
    """Translate a message with an explicit context."""
    return _translation.pgettext(context, message)


def N_(message: str) -> str:
    """Mark a static message for extraction without translating it yet."""
    return message
