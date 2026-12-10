import ast
import string
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import i18n  # noqa: E402
from i18n_en import TEXTS as EN  # noqa: E402
from i18n_es import TEXTS as ES  # noqa: E402

APP = Path(__file__).resolve().parents[1]
# Same in every language: names, units and words that are not translated.
SAME_EVERYWHERE = {
    "Log", "Volume", "Reset", "Normal", "Rock", "Pop", "Jazz", "Vocal", "Mono", "mono", "Subwoofer",
    "SUBWOOFER", "SURROUND", "MCM (Sound Agent 2)", "◈   Surround Link", "☰   Log", "Abrir",
    "Inicio", "Modo", "Capturar", "Ajustes", "Personalizado", "Graves", "Agudos", "Centro", "Controle",
    "Volume +", "Volume -", "Play / Pause", "Parar", "Instalar Driver WinUSB", "Instalar VB-CABLE",
    "2. Modo", "PAUSA", "MUSICA", "TEXTO", "FRENTE", "CENTRO", "ALTO F", "ALTO T", "ESTEREO",
}


def code_keys() -> set[str]:
    keys: set[str] = set()
    for path in APP.glob("*.py"):
        if path.name in ("i18n_en.py", "i18n_es.py"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "tr"
                    and node.args and isinstance(node.args[0], ast.Constant)):
                keys.add(node.args[0].value)
    from equalizer import FACTORY_PRESETS
    from philips_pc_link_core import LEARNABLE_ACTIONS
    from theme import LcdPanel
    keys.update(FACTORY_PRESETS)
    keys.update(label for _id, label, _bit, _vk in LEARNABLE_ACTIONS)
    keys.update(LcdPanel.INDICATORS)
    keys.update(["Idioma", "Idioma do app", "O app reinicia para trocar o idioma."])
    return keys


def fields(text: str) -> list[str]:
    return sorted(f"{name}:{spec}" for _lit, name, spec, _conv in string.Formatter().parse(text) if name is not None)


class TranslationTests(unittest.TestCase):
    def test_every_text_has_english_and_spanish(self):
        keys = code_keys()
        for name, table in (("en", EN), ("es", ES)):
            missing = sorted(k for k in keys if k not in table and k not in SAME_EVERYWHERE
                             and not k.isupper() and any(c.isalpha() for c in k))
            self.assertEqual(missing, [], f"faltam em {name}")

    def test_no_translation_for_a_text_that_is_gone(self):
        keys = code_keys()
        for name, table in (("en", EN), ("es", ES)):
            self.assertEqual(sorted(k for k in table if k not in keys), [], f"sobrando em {name}")

    def test_placeholders_match(self):
        for name, table in (("en", EN), ("es", ES)):
            for key, value in table.items():
                self.assertEqual(fields(key), fields(value), f"{name}: {key!r}")

    def test_display_texts_stay_plain_capitals(self):
        # The stereo display has no accents or lowercase letters.
        for table in (EN, ES):
            for key, value in table.items():
                if key.isupper() and len(key) <= 14:
                    self.assertTrue(value.isascii() and value == value.upper(), value)

    def test_missing_text_falls_back_to_portuguese(self):
        try:
            i18n.set_language("es")
            self.assertEqual(i18n.tr("Sair"), "Salir")
            self.assertEqual(i18n.tr("texto que nao existe"), "texto que nao existe")
            i18n.set_language("en")
            self.assertEqual(i18n.tr("Sair"), "Exit")
        finally:
            i18n.set_language("pt")
        self.assertEqual(i18n.tr("Sair"), "Sair")

    def test_resolve(self):
        self.assertEqual(i18n.resolve("es"), "es")
        self.assertEqual(i18n.resolve("EN"), "en")
        self.assertIn(i18n.resolve("auto"), ("pt", "en", "es"))
        self.assertIn(i18n.resolve("xx"), ("pt", "en", "es"))


if __name__ == "__main__":
    unittest.main()
