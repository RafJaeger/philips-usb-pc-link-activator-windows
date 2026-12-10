"""App language: Portuguese (the source texts), English or Spanish.

Every text shown to the user is written in Portuguese and passed through
tr(). The English and Spanish tables use that Portuguese text as the key, so
a text missing from a table simply shows in Portuguese.

Texts with values use positional fields: tr("Radio {0}").format(number).

"auto" follows Windows: Portuguese or Spanish when Windows is in one of them,
English for any other language. The choice is read once at start; changing
it restarts the app.
"""

from __future__ import annotations

import locale
import os
import sys

LANGUAGES = ("auto", "pt", "en", "es")
SETTINGS_KEY = "language"

_language = "pt"
_table: dict[str, str] = {}


def system_language() -> str:
    """'pt', 'es' or 'en', from the Windows display language."""
    code = ""
    try:
        import ctypes

        lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        primary = lang_id & 0x3FF
        code = {0x16: "pt", 0x0A: "es"}.get(primary, "en")
    except Exception:  # noqa: BLE001 - not Windows, or no kernel32
        code = (locale.getlocale()[0] or "")[:2].lower()
    return code if code in ("pt", "es") else "en"


def resolve(choice: str | None) -> str:
    choice = str(choice or "auto").lower()
    return choice if choice in ("pt", "en", "es") else system_language()


def set_language(choice: str | None) -> str:
    """Load the table for a choice ('auto', 'pt', 'en' or 'es'). Returns the language used."""
    global _language, _table
    _language = resolve(choice)
    if _language == "en":
        from i18n_en import TEXTS
    elif _language == "es":
        from i18n_es import TEXTS
    else:
        TEXTS = {}
    _table = TEXTS
    return _language


def language() -> str:
    return _language


def tr(text: str) -> str:
    """The text in the app language (Portuguese when there is no translation)."""
    if not _table:
        return text
    return _table.get(text, text)


ENV_KEY = "PHILIPS_PC_LINK_LANG"  # forces a language (tests run in Portuguese)


def saved_choice() -> str:
    """The language picked in Configuracoes ('auto' when none)."""
    forced = os.environ.get(ENV_KEY)
    if forced:
        return forced
    if "unittest" in sys.modules:
        return "pt"  # the tests check the Portuguese texts
    try:
        from PySide6.QtCore import QSettings

        return str(QSettings("RafJaeger", "PhilipsUSBPCLinkActivator").value(SETTINGS_KEY, "auto"))
    except Exception:  # noqa: BLE001
        return "auto"


def choice_names() -> list[tuple[str, str]]:
    """(setting, name) for the language list. Each name is in its own language."""
    return [
        ("auto", tr("Automatico (do Windows)")),
        ("pt", "Português"),
        ("en", "English"),
        ("es", "Español"),
    ]


set_language(saved_choice())
