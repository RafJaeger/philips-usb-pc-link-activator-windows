from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import home_theater as ht  # noqa: E402
import home_theater_engine  # noqa: E402
from home_theater_engine import EngineStatus, RadioStatus  # noqa: E402
import ui_surround_link  # noqa: E402
import wasapi  # noqa: E402


class FakeSettings:
    def __init__(self, values=None) -> None:
        self.values = dict(values or {})

    def value(self, key, default=None):
        return self.values.get(key, default)

    def setValue(self, key, value) -> None:  # noqa: N802 - Qt name
        self.values[key] = value

    def remove(self, key) -> None:
        self.values.pop(key, None)


def outputs(radios: int, cable: bool = True) -> list[wasapi.Endpoint]:
    out = [wasapi.Endpoint("spk", "Alto-falantes (Realtek)", 2, 48000, 0x3)]
    if cable:
        out.append(wasapi.Endpoint("cable", "CABLE Input (VB-Audio Virtual Cable)", 8, 48000, 0x63F))
    out += [wasapi.Endpoint(f"ph{i}", "Philips Audio Set", 2, 48000, 0x3) for i in range(radios)]
    return out


class FakeEngine:
    """Stands in for the audio engine: no sound, just state."""

    def __init__(self, on_log=None):
        self.running = False
        self.configs = []
        self.updates = []
        self.tests = []
        self.status_value = EngineStatus()

    def start(self, config):
        self.running = True
        self.configs.append(config)
        self.status_value = EngineStatus(running=True, source=config.source_id, playing=True,
                                         source_layout="7.1", latency_ms=95,
                                         radios=[RadioStatus(r.name, True) for r in config.radios])

    def stop(self):
        self.running = False

    def update(self, config):
        self.updates.append(config)

    def test_box(self, index):
        self.tests.append(index)

    def status(self):
        return self.status_value

    levels_value = ([], [])

    def levels(self):
        return self.levels_value


def ui_surround_link_engine():
    return home_theater_engine.HomeTheaterEngine


def set_engine(cls):
    home_theater_engine.HomeTheaterEngine = cls


class SurroundLinkPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qapp = QApplication.instance() or QApplication([])

    def setUp(self):
        self.saved = (wasapi.list_outputs, wasapi.default_output_id, wasapi.set_default_output,
                      wasapi.is_muted, wasapi.set_muted)
        self.saved_engine = ui_surround_link_engine()
        self.defaults: list[str] = []
        self.current_default = "spk"
        self.muted = {"ph1"}
        wasapi.default_output_id = lambda: self.current_default
        wasapi.set_default_output = self._set_default
        wasapi.is_muted = lambda endpoint: endpoint in self.muted
        wasapi.set_muted = lambda endpoint, on: (self.muted.add if on else self.muted.discard)(endpoint)
        set_engine(FakeEngine)

    def _set_default(self, endpoint):
        self.defaults.append(endpoint)
        self.current_default = endpoint

    def tearDown(self):
        (wasapi.list_outputs, wasapi.default_output_id, wasapi.set_default_output,
         wasapi.is_muted, wasapi.set_muted) = self.saved
        set_engine(self.saved_engine)

    def panel(self, radios: int, cable: bool = True, settings=None):
        wasapi.list_outputs = lambda: outputs(radios, cable)
        panel = ui_surround_link.SurroundLinkPanel(settings or FakeSettings())
        panel.refresh_devices()
        return panel

    def roles(self, panel):
        return [(r.left.role, r.right.role) for r in panel.config.radios]

    def test_finds_the_radios_and_picks_the_cable(self):
        panel = self.panel(3)
        self.assertEqual(panel.config.source_id, "cable")
        self.assertEqual(len(panel.config.radios), 3)
        self.assertEqual(len({r.name for r in panel.config.radios}), 3)  # "(2)", "(3)"

    def test_mode_card_fills_the_roles(self):
        panel = self.panel(3)
        panel._on_mode("5.1")
        self.assertEqual(self.roles(panel), [("FL", "FR"), ("SL", "SR"), ("C", "SUB")])
        self.assertEqual(panel._rows[2].combos[1].currentData(), "SUB")

    def test_switching_a_radio_off_shares_the_mode_again(self):
        panel = self.panel(3)
        panel._on_mode("5.1")
        panel._rows[0].enabled_box.setChecked(False)
        self.assertEqual(self.roles(panel)[1:], [("FL", "FR"), ("C", "SUB")])

    def test_changing_a_role_makes_it_custom(self):
        panel = self.panel(2)
        panel._on_mode("5.1")
        panel._rows[0].combos[0].setCurrentIndex(panel._rows[0].combos[0].findData("FWL"))
        self.assertEqual(panel.config.mode, "custom")
        self.assertEqual(panel.config.radios[0].left.role, "FWL")
        x, y = ht.default_position("FWL")
        self.assertEqual((panel.config.radios[0].left.x, panel.config.radios[0].left.y), (x, y))

    def test_source_is_never_a_radio(self):
        panel = self.panel(1)
        panel.add_other_output("spk", "Alto-falantes (Realtek)", None)
        self.assertIn("spk", [r.endpoint_id for r in panel.config.radios])
        panel.source_combo.setCurrentIndex(panel.source_combo.findData("spk"))
        self.assertNotIn("spk", [r.endpoint_id for r in panel.config.radios])

    def test_without_cable_it_does_not_start(self):
        panel = self.panel(2, cable=False)
        self.assertEqual(panel.config.source_id, "")
        panel.start()
        self.assertIsNone(panel._engine)
        self.assertEqual(self.defaults, [])

    def test_settings_survive_a_restart(self):
        settings = FakeSettings()
        panel = self.panel(4, settings=settings)
        panel._on_mode("7.1")
        panel.config.radios[0].left.trim_db = -4.5
        panel._apply()
        again = self.panel(4, settings=settings)
        self.assertEqual(again.config.mode, "7.1")
        self.assertEqual(again.config.radios[0].left.trim_db, -4.5)

    def test_leftover_default_output_is_given_back(self):
        # The app died while playing: CABLE is still the default output.
        wasapi.default_output_id = lambda: "cable"
        settings = FakeSettings({
            ui_surround_link.PREVIOUS_DEFAULT_KEY: "spk",
            ui_surround_link.SETTINGS_KEY: ht.TheaterConfig(source_id="cable").to_json(),
        })
        self.panel(1, settings=settings)
        self.assertEqual(self.defaults, ["spk"])
        self.assertNotIn(ui_surround_link.PREVIOUS_DEFAULT_KEY, settings.values)

    def test_suggest_roles_from_the_map(self):
        panel = self.panel(2)
        panel._on_mode("custom")
        boxes = panel.config.boxes()
        for box, (x, y) in zip(boxes, ((-1.4, 2.4), (1.4, 2.4), (-2.2, -0.4), (2.2, -0.4))):
            box.role, box.x, box.y = "STL", x, y
        panel._suggest_roles()
        self.assertEqual([b.role for b in boxes], ["FL", "FR", "SL", "SR"])

    # ---- playing ----

    def test_start_switches_the_output_and_stop_gives_it_back(self):
        panel = self.panel(3)
        panel._on_mode("5.1")
        seen = []
        panel.active_changed.connect(seen.append)
        panel.start()
        self.assertTrue(panel.active)
        self.assertEqual(self.defaults, ["cable"])
        self.assertNotIn("ph1", self.muted)  # a muted stereo would stay silent
        panel._poll_status()
        self.assertIn("7.1", panel.state_label.text())
        self.assertIn("3 de 3 radios", panel.detail_label.text())
        panel.stop()
        self.assertEqual(self.defaults, ["cable", "spk"])
        self.assertEqual(seen, [True, False])

    def test_output_changed_by_the_user_is_left_alone(self):
        panel = self.panel(1)
        panel.start()
        self.current_default = "spk2"  # the user picked headphones meanwhile
        panel.stop()
        self.assertEqual(self.defaults, ["cable"])

    def test_changes_go_to_the_engine_while_playing(self):
        panel = self.panel(2)
        panel.start()
        panel.config.radios[0].left.trim_db = -2.0
        panel._changed()
        panel._apply()
        self.assertEqual(panel._engine.updates[-1].radios[0].left.trim_db, -2.0)
        self.assertIsNot(panel._engine.updates[-1], panel.config)  # the engine gets a copy

    def test_changing_the_source_while_playing_restarts(self):
        settings = FakeSettings({"surround_other_outputs": "0"})
        wasapi.list_outputs = lambda: outputs(1) + [wasapi.Endpoint("cable2", "CABLE-A Input (VB-Audio)", 8, 48000, 0x63F)]
        panel = ui_surround_link.SurroundLinkPanel(settings)
        panel.refresh_devices()
        panel.start()
        panel.source_combo.setCurrentIndex(panel.source_combo.findData("cable2"))
        self.assertTrue(panel.active)
        self.assertEqual(panel._engine.configs[-1].source_id, "cable2")
        self.assertEqual(self.current_default, "cable2")
        panel.stop()
        self.assertEqual(self.current_default, "spk")

    def test_test_button_reaches_the_engine(self):
        panel = self.panel(2)
        panel.start()
        panel._rows[1].tests[1].setChecked(True)
        self.assertEqual(panel._engine.tests[-1], 3)
        self.assertEqual(panel.room.selected_box, 3)
        panel._rows[1].tests[1].setChecked(False)
        self.assertIsNone(panel._engine.tests[-1])

    def test_engine_waiting_for_the_source_is_shown(self):
        panel = self.panel(1)
        panel.start()
        panel._engine.status_value = EngineStatus(running=True, error="Esperando a placa de som virtual...")
        panel._poll_status()
        self.assertIn("Esperando", panel.state_label.text())
        self.assertTrue(panel.active)

    def test_warns_when_windows_plays_elsewhere(self):
        panel = self.panel(1)
        panel.start()
        panel._poll_status()
        self.assertIn("Tocando", panel.state_label.text())
        self.current_default = "spk"  # the user picked the speakers in Windows
        for _ in range(4):
            panel._poll_status()
        self.assertIn("outra saida", panel.state_label.text())

    def test_wheel_does_not_change_a_list_by_accident(self):
        from PySide6.QtCore import QPoint, QPointF
        from PySide6.QtGui import QWheelEvent

        panel = self.panel(1)
        combo = panel._rows[0].combos[0]
        before = combo.currentIndex()
        event = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, -120),
                            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        combo.wheelEvent(event)
        self.assertEqual(combo.currentIndex(), before)
        self.assertFalse(event.isAccepted())

    def test_engine_that_died_turns_the_tab_off(self):
        panel = self.panel(1)
        panel.start()
        panel._engine.running = False
        panel._engine.status_value = EngineStatus(error="falhou")
        panel._poll_status()
        self.assertFalse(panel.active)
        self.assertEqual(panel.state_label.text(), "Parou")
        self.assertEqual(self.current_default, "spk")

    # ---- radios coming and going ----

    def test_radio_on_another_usb_port_keeps_its_place(self):
        settings = FakeSettings()
        panel = self.panel(3, settings=settings)
        panel._on_mode("5.1")
        panel.config.radios[2].left.trim_db = -6.0
        panel._apply()
        # Radio 3 moved to another port: Windows gives it a new id.
        wasapi.list_outputs = lambda: outputs(2) + [wasapi.Endpoint("new", "Philips Audio Set", 2, 48000, 3)]
        panel.refresh_devices()
        self.assertEqual(len(panel.config.radios), 3)
        self.assertEqual(panel.config.radios[2].endpoint_id, "new")
        self.assertEqual(panel.config.radios[2].left.trim_db, -6.0)

    def test_unplugged_radio_can_be_removed(self):
        panel = self.panel(3)
        panel._on_mode("5.1")
        wasapi.list_outputs = lambda: outputs(2)
        panel.refresh_devices()
        self.assertEqual(len(panel.config.radios), 3)  # kept, it has settings
        self.assertFalse(panel._rows[2].remove_button.isHidden())
        self.assertTrue(panel._rows[0].remove_button.isHidden())
        panel._rows[2].remove_button.click()
        self.assertEqual(len(panel.config.radios), 2)
        self.assertEqual(self.roles(panel), [("FL", "FR"), ("C", "SUB")])

    def test_switching_modes_keeps_the_room_map(self):
        panel = self.panel(4)
        panel._on_mode("7.1")
        panel.config.radios[0].left.x = -1.9
        panel._on_mode("5.1")
        panel._on_mode("7.1")
        self.assertEqual(panel.config.radios[0].left.x, -1.9)

    def test_no_radio_marked(self):
        panel = self.panel(2)
        for row in panel._rows:
            row.enabled_box.setChecked(False)
        self.assertIn("Marque", panel.mode_hint.text())
        panel.start()
        self.assertFalse(panel.active)
        self.assertEqual(panel.state_label.text(), "Nenhum radio para tocar")

    def test_display_text_is_saved_without_touching_the_audio(self):
        settings = FakeSettings()
        panel = self.panel(3, settings=settings)
        panel._on_mode("5.1")
        panel.start()
        signals = []
        panel.displays_changed.connect(lambda: signals.append(1))
        updates = len(panel._engine.updates)
        panel._rows[2].display_edit.setText("Subwoofer")
        self.assertEqual(panel.config.radios[2].display, "Subwoofer")
        self.assertEqual(panel.display_texts(), {"ph2": "Subwoofer"})
        self.assertTrue(signals)
        self.assertIn('"display": "Subwoofer"', settings.values["surround_link"])
        self.assertEqual(len(panel._engine.updates), updates)  # no audio rebuild

    def test_fill_writes_what_each_radio_does(self):
        panel = self.panel(3)
        panel._on_mode("5.1")
        panel._rows[1].enabled_box.setChecked(False)
        panel.fill_display_button.click()
        texts = [r.display for r in panel.config.radios]
        self.assertEqual(texts[0], "FRENTE")
        self.assertEqual(texts[1], "")  # switched off: left alone
        self.assertNotIn("ph1", panel.display_texts())

    def test_other_outputs_are_offered_by_connector(self):
        panel = self.panel(1)
        wasapi.list_outputs = lambda: outputs(1) + [
            wasapi.Endpoint("g510", "Alto-falantes (G510s Gaming Keyboard)", 2, 48000, 0x3),
            wasapi.Endpoint("rtk", "Alto-falantes (Placa-mae)", 8, 48000, 0x63F),
        ]
        panel.refresh_devices()
        names = [text for text, *_ in panel.other_output_choices()]
        self.assertIn("Alto-falantes (G510s Gaming Keyboard)", names)
        self.assertIn("Alto-falantes (Placa-mae): frente (conector verde)", names)
        self.assertIn("Alto-falantes (Placa-mae): lateral (conector cinza)", names)
        self.assertEqual(len([n for n in names if "Placa-mae" in n]), 4)
        self.assertFalse(any("CABLE" in n or "Philips" in n for n in names))  # source and Philips stay out

        panel.add_other_output("g510", "Alto-falantes (G510s Gaming Keyboard)", None)
        panel.add_other_output("rtk", "Realtek - frente", 0)
        panel.add_other_output("rtk", "Realtek - traseira", 4)
        panel.add_other_output("rtk", "Realtek - traseira", 4)  # twice: ignored
        self.assertEqual([r.key for r in panel.config.radios],
                         [("ph0", None), ("g510", None), ("rtk", 0), ("rtk", 4)])
        self.assertTrue(all(b.role != "OFF" for r in panel.config.radios for b in r.boxes()))
        row = panel._rows[2]
        self.assertTrue(row.display_edit.isHidden())  # no display on a PC output
        panel.refresh_devices()  # still there after the next scan
        self.assertEqual(len(panel.config.radios), 4)
        panel._remove_radio(1)
        panel.refresh_devices()
        self.assertNotIn(("g510", None), [r.key for r in panel.config.radios])  # not added back

    def test_connector_needs_a_multichannel_output(self):
        panel = self.panel(1)
        panel.add_other_output("rtk", "Realtek - traseira", 4)
        panel.start()
        panel._engine.status_value.radios[1] = RadioStatus("Realtek - traseira", False,
            error="a saida esta com 2 canais no Windows. Para usar esse conector, deixe ela em 5.1 ou 7.1")
        panel._poll_status()
        self.assertIn("5.1 ou 7.1", panel._rows[1].state_label.text())

    # ----- the VB-CABLE card -----

    def test_no_cable_offers_to_install_it(self):
        panel = self.panel(2, cable=False)
        self.assertEqual(panel.config.source_id, "")
        self.assertIn("Falta instalar", panel.cable_title.text())
        self.assertEqual(panel.cable_button.text(), "Instalar VB-CABLE")
        self.assertFalse(panel.cable_button.isHidden())
        self.assertTrue(panel.source_combo.isHidden())  # nothing to pick by hand

    def test_cable_in_7_1_is_ready_and_used(self):
        panel = self.panel(2)
        self.assertEqual(panel.config.source_id, "cable")
        self.assertEqual(panel.cable_title.text(), "VB-CABLE pronto")
        self.assertTrue(panel.cable_button.isHidden())

    def stereo_cable(self, takes: bool):
        cable = {"channels": 2, "mask": 0x3}
        calls = []

        def listing():
            return outputs(1, cable=False) + [wasapi.Endpoint(
                "cable", "CABLE Input (VB-Audio Virtual Cable)", cable["channels"], 48000, cable["mask"])]

        def set_7_1(endpoint_id):
            calls.append(endpoint_id)
            if takes:
                cable.update(channels=8, mask=0x63F)

        saved = wasapi.set_surround_7_1
        wasapi.set_surround_7_1 = set_7_1
        self.addCleanup(setattr, wasapi, "set_surround_7_1", saved)
        wasapi.list_outputs = listing
        panel = ui_surround_link.SurroundLinkPanel(FakeSettings())
        panel.refresh_devices()
        panel._on_mode("5.1")
        return panel, calls

    def test_stereo_cable_goes_to_7_1_by_itself_on_start(self):
        panel, calls = self.stereo_cable(takes=True)
        self.assertEqual(panel.cable_title.text(), "VB-CABLE pronto")
        self.assertTrue(panel.cable_button.isHidden())  # nothing to click
        self.assertEqual(calls, [])  # not touched before the user turns it on
        panel.start()
        self.assertEqual(calls, ["cable"])
        self.assertEqual(panel._engine.configs[-1].source_id, "cable")
        self.assertEqual(panel.config.mode, "5.1")  # the mode is still the user's

    def test_7_1_that_did_not_take_shows_the_manual_way(self):
        panel, calls = self.stereo_cable(takes=False)
        panel.start()
        self.assertTrue(panel._surround_failed)
        self.assertFalse(panel.sound_button.isHidden())
        self.assertEqual(panel.cable_button.text(), "Tentar de novo")
        panel.stop()
        panel.start()
        self.assertEqual(calls, ["cable"])  # not tried again on every start
        panel._on_cable_button()
        self.assertEqual(calls, ["cable", "cable"])

    def test_other_source_by_hand(self):
        settings = FakeSettings()
        panel = self.panel(2, settings=settings)
        panel.other_source_box.setChecked(True)
        self.assertFalse(panel.source_combo.isHidden())
        self.assertEqual(settings.values[ui_surround_link.OTHER_SOURCE_KEY], "1")
        panel.source_combo.setCurrentIndex(panel.source_combo.findData("spk"))
        self.assertEqual(panel.config.source_id, "spk")
        panel.other_source_box.setChecked(False)
        self.assertEqual(panel.config.source_id, "cable")  # back to the cable
        self.assertTrue(panel.source_combo.isHidden())

    def test_source_picked_before_0_7_3_is_kept(self):
        old = ht.TheaterConfig(source_id="spk")
        settings = FakeSettings({"surround_link": old.to_json()})
        panel = self.panel(1, settings=settings)
        self.assertEqual(panel.config.source_id, "spk")
        self.assertTrue(panel.other_source_box.isChecked())
        fresh = self.panel(1)  # a new user goes straight to the cable
        self.assertEqual(fresh.config.source_id, "cable")
        self.assertFalse(fresh.other_source_box.isChecked())

    def test_bass_in_every_box_is_off_until_asked(self):
        panel = self.panel(2)
        self.assertFalse(panel.full_range_box.isChecked())
        self.assertEqual(panel.crossover_spin.value(), 120)
        panel.full_range_box.setChecked(True)
        self.assertTrue(panel.config.full_range)
        panel.bass_box.setChecked(False)
        self.assertFalse(panel.full_range_box.isEnabled())

    def test_meters_show_the_peak_and_hold_the_clip(self):
        panel = self.panel(2)
        panel.start()
        panel._engine.levels_value = ([0.5, 0.1, 0.0, 0.0], [0, 0, 0, 0])
        panel._poll_levels()
        left = panel._rows[0].meters[0]
        self.assertAlmostEqual(left.max_db, -6.02, places=1)
        self.assertFalse(left.clipped)
        self.assertEqual(panel.room.clipping, set())
        # The sub of radio 2 goes over full scale once.
        panel._engine.levels_value = ([0.2, 0.1, 0.0, 1.4], [0, 0, 0, 3])
        panel._poll_levels()
        sub = panel._rows[1].meters[1]
        self.assertTrue(sub.clipped)
        self.assertGreater(sub.max_db, 0)
        self.assertEqual(panel.room.clipping, {3})
        # Quiet again: the CLIP light stays until the user clears it.
        panel._engine.levels_value = ([0.2, 0.1, 0.0, 0.3], [0, 0, 0, 3])
        for _ in range(40):
            panel._poll_levels()
        self.assertTrue(sub.clipped)
        self.assertLess(sub.level_db, -9)
        panel.stop()
        self.assertTrue(sub.clipped)  # still there to read after stopping
        panel.clear_meters_button.click()
        self.assertFalse(sub.clipped)
        self.assertLess(sub.max_db, -100)
        self.assertEqual(panel.room.clipping, set())

    def test_old_clips_do_not_light_a_fresh_meter(self):
        panel = self.panel(1)
        panel.start()
        panel._engine.levels_value = ([0.3, 0.3], [5, 0])
        panel._poll_levels()  # counted before the screen started watching
        self.assertFalse(panel._rows[0].meters[0].clipped)
        panel._engine.levels_value = ([1.2, 0.3], [6, 0])
        panel._poll_levels()
        self.assertTrue(panel._rows[0].meters[0].clipped)
        panel._rows[0].meters[0].clear()
        panel._poll_levels()
        self.assertFalse(panel._rows[0].meters[0].clipped)


if __name__ == "__main__":
    unittest.main()
