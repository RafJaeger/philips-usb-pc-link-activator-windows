from __future__ import annotations

import math
import unittest

import numpy as np

import home_theater as ht


def radios(count: int) -> list[ht.RadioConfig]:
    return [ht.RadioConfig(endpoint_id=f"id{i}", name=f"Radio {i + 1}") for i in range(count)]


def config_for(mode: str, count: int) -> ht.TheaterConfig:
    config = ht.TheaterConfig(radios=radios(count))
    ht.apply_mode(config, mode)
    return config


class ChannelNameTests(unittest.TestCase):
    def test_windows_51_back_bits_are_receiver_surrounds(self):
        self.assertEqual(ht.channel_names(0x3F, 6), ["FL", "FR", "C", "LFE", "SL", "SR"])

    def test_71(self):
        self.assertEqual(ht.channel_names(0x63F, 8), ["FL", "FR", "C", "LFE", "BL", "BR", "SL", "SR"])
        self.assertEqual(ht.describe_source(0x63F, 8), "7.1")

    def test_missing_mask_uses_the_count(self):
        self.assertEqual(ht.channel_names(0, 2), ["FL", "FR"])
        self.assertEqual(ht.describe_source(0, 2), "estereo")


class ModeTests(unittest.TestCase):
    def roles(self, config):
        return [(r.left.role, r.right.role) for r in config.radios]

    def test_51_with_three_radios(self):
        self.assertEqual(self.roles(config_for("5.1", 3)), [("FL", "FR"), ("SL", "SR"), ("C", "SUB")])

    def test_71_with_four_and_an_extra_sub_radio(self):
        self.assertEqual(
            self.roles(config_for("7.1", 5)),
            [("FL", "FR"), ("SL", "SR"), ("BL", "BR"), ("C", "SUB"), ("SUB", "SUB")],
        )

    def test_71_with_two_radios_keeps_fronts_and_centre_sub(self):
        self.assertEqual(self.roles(config_for("7.1", 2)), [("FL", "FR"), ("C", "SUB")])

    def test_stereo_mode_all_radios(self):
        config = config_for("stereo", 10)
        self.assertTrue(all(r.left.role == "STL" and r.right.role == "STR" for r in config.radios))

    def test_switched_off_radios_take_no_place(self):
        config = ht.TheaterConfig(radios=radios(4))
        config.radios[0].enabled = False
        config.radios[2].enabled = False
        ht.apply_mode(config, "5.1")
        self.assertEqual(self.roles(config)[1], ("FL", "FR"))
        self.assertEqual(self.roles(config)[3], ("C", "SUB"))
        self.assertEqual(self.roles(config)[0], ("OFF", "OFF"))  # untouched

    def test_stereo_mode_keeps_every_radio_at_the_same_distance(self):
        config = config_for("stereo", 5)
        distances = {round(b.distance(), 2) for b in config.boxes()}
        self.assertEqual(distances, {2.5})
        self.assertLessEqual(max(ht.distance_delays(config.boxes(), 48000)), 1)  # cm rounding only

    def test_json_round_trip(self):
        config = config_for("7.1.4", 6)
        config.radios[0].left.trim_db = -3.5
        again = ht.TheaterConfig.from_json(config.to_json())
        self.assertEqual(again.mode, "7.1.4")
        self.assertEqual(again.radios[0].left.trim_db, -3.5)
        self.assertEqual(again.radios[5].right.role, "TRR")

    def test_bad_json_is_empty_config(self):
        self.assertEqual(ht.TheaterConfig.from_json("not json").radios, [])

    def test_suggest_role_from_map_position(self):
        self.assertEqual(ht.suggest_role(ht.BoxConfig(x=-1.5, y=2.5)), "FL")
        self.assertEqual(ht.suggest_role(ht.BoxConfig(x=2.0, y=-0.3)), "SR")
        self.assertEqual(ht.suggest_role(ht.BoxConfig(x=-1.0, y=-2.0)), "BL")


class MatrixTests(unittest.TestCase):
    def test_51_to_51_is_one_to_one(self):
        m = ht.build_matrix(["FL", "FR", "C", "LFE", "SL", "SR"], {"FL", "FR", "C", "SL", "SR", "SUB"}, True)
        self.assertEqual(m["C"], {"C": 1.0})
        self.assertEqual(m["SL"], {"SL": 1.0})
        self.assertNotIn("LFE", m["FL"])  # the sub takes the LFE

    def test_missing_centre_is_a_phantom_centre(self):
        m = ht.build_matrix(["FL", "FR", "C"], {"FL", "FR"}, True)
        self.assertAlmostEqual(m["FL"]["C"], math.sqrt(0.5), places=3)
        self.assertAlmostEqual(m["FR"]["C"], math.sqrt(0.5), places=3)

    def test_71_backs_fold_into_their_own_side_only(self):
        m = ht.build_matrix(["FL", "FR", "C", "LFE", "BL", "BR", "SL", "SR"], {"FL", "FR", "C", "SL", "SR"}, True)
        self.assertIn("BL", m["SL"])
        self.assertNotIn("BL", m["SR"])
        self.assertNotIn("BR", m["SL"])

    def test_lfe_goes_to_fronts_without_sub(self):
        m = ht.build_matrix(["FL", "FR", "C", "LFE", "SL", "SR"], {"FL", "FR"}, True)
        self.assertIn("LFE", m["FL"])
        self.assertIn("LFE", m["FR"])

    def test_stereo_upmix_creates_centre_and_surrounds(self):
        m = ht.build_matrix(["FL", "FR"], {"FL", "FR", "C", "SL", "SR"}, True)
        self.assertEqual(m["C"], {"FL": 0.5, "FR": 0.5})
        self.assertIn("AMB", m["SL"])
        self.assertLess(m["SR"]["AMB"], 0)  # surrounds out of phase, like Pro Logic

    def test_stereo_without_upmix_stays_in_front(self):
        m = ht.build_matrix(["FL", "FR"], {"FL", "FR", "SL", "SR"}, False)
        self.assertEqual(m["SL"], {})
        self.assertEqual(m["FL"], {"FL": 1.0})

    def test_wides_and_heights_are_filled_from_neighbours(self):
        roles = {"FL", "FR", "SL", "SR", "FWL", "FWR", "TFL", "TFR"}
        m = ht.build_matrix(["FL", "FR", "C", "LFE", "SL", "SR"], roles, True)
        self.assertIn("FL", m["FWL"])
        self.assertIn("SL", m["FWL"])
        self.assertTrue(m["TFL"])

    def test_party_stereo_downmixes_51(self):
        m = ht.build_matrix(["FL", "FR", "C", "LFE", "SL", "SR"], {"STL", "STR"}, True)
        self.assertEqual(m["STL"]["FL"], 1.0)
        self.assertNotIn("FL", m["STR"])
        self.assertAlmostEqual(m["STR"]["C"], 0.7071)


class RendererTests(unittest.TestCase):
    def test_crossover_sums_back_to_the_input(self):
        config = config_for("5.1", 3)
        config.auto_distance = False
        r = ht.Renderer(config, ["FL", "FR", "C", "LFE", "SL", "SR"], 48000)
        rng = np.random.default_rng(1)
        x = np.zeros((48000, 6))
        x[:, 2] = rng.standard_normal(48000) * 0.1  # centre only
        out = np.concatenate([r.process(x[i : i + 480]) for i in range(0, 48000, 480)])
        centre_box = 4  # radio 3 left
        sub_box = 5
        total = out[:, centre_box] + out[:, sub_box]
        delayed = np.concatenate((np.zeros(r.latency), x[:, 2]))[: len(total)]
        err = np.max(np.abs(total[5000:] - delayed[5000:]))
        self.assertLess(err, 1e-4)
        # The centre box lost its lows, the sub got only lows.
        spec_sub = np.abs(np.fft.rfft(out[5000:, sub_box]))
        f = np.fft.rfftfreq(len(out) - 5000, 1 / 48000)
        self.assertLess(spec_sub[f > 400].mean(), spec_sub[f < 50].mean() * 0.01)

    def test_bass_in_every_box_keeps_the_lows_in_the_box(self):
        config = config_for("5.1", 3)
        config.auto_distance = False
        config.full_range = True
        r = ht.Renderer(config, ["FL", "FR", "C", "LFE", "SL", "SR"], 48000)
        x = np.zeros((48000, 6))
        x[:, 2] = np.sin(2 * np.pi * 50 * np.arange(48000) / 48000) * 0.1  # 50 Hz in the centre
        out = np.concatenate([r.process(x[i : i + 480]) for i in range(0, 48000, 480)])
        centre_box, sub_box = 4, 5
        self.assertGreater(np.max(np.abs(out[5000:, centre_box])), 0.09)  # the box still plays it
        self.assertGreater(np.max(np.abs(out[5000:, sub_box])), 0.05)  # and the sub adds to it
        self.assertFalse(ht.TheaterConfig().full_range)
        self.assertTrue(ht.TheaterConfig.from_json('{"full_range": true}').full_range)

    def test_old_default_crossover_moves_to_120(self):
        self.assertEqual(ht.TheaterConfig.from_json('{"crossover_hz": 80}').crossover_hz, 120)
        self.assertEqual(ht.TheaterConfig.from_json('{"crossover_hz": 100}').crossover_hz, 100)
        again = ht.TheaterConfig(crossover_hz=80)  # chosen after 0.7.3: stays
        self.assertEqual(ht.TheaterConfig.from_json(again.to_json()).crossover_hz, 80)

    def test_distance_delays_the_closer_boxes(self):
        boxes = [ht.BoxConfig("FL", 0, 3.43), ht.BoxConfig("FR", 0, 1.715)]
        self.assertEqual(ht.distance_delays(boxes, 48000), [0, 240])
        trims = ht.distance_trims(boxes)
        self.assertAlmostEqual(trims[1], -6.02, places=1)

    def test_test_tone_only_on_one_box(self):
        config = config_for("stereo", 2)
        r = ht.Renderer(config, ["FL", "FR"], 48000)
        r.test_box = 3
        out = r.process(np.ones((480, 2)) * 0.5)
        self.assertTrue(np.all(out[:, :3] == 0))
        self.assertGreater(np.abs(out[:, 3]).max(), 0)

    def test_test_tone_follows_the_volume(self):
        config = config_for("stereo", 1)
        r = ht.Renderer(config, ["FL", "FR"], 48000)
        r.test_box = 0
        loud = np.abs(r.process(np.zeros((4800, 2)))[:, 0]).max()
        r.test_gain = 0.1
        quiet = np.abs(r.process(np.zeros((4800, 2)))[:, 0]).max()
        self.assertLess(quiet, loud * 0.2)

    def test_two_boxes_on_one_role_share_it(self):
        config = config_for("7.1", 5)  # radio 5 = two extra subs
        r = ht.Renderer(config, ["FL", "FR"], 48000)
        sub_gains = [g for b, g in zip(r.boxes, r.gains) if b.role == "SUB"]
        self.assertEqual(len(sub_gains), 3)
        self.assertAlmostEqual(sub_gains[0], 1 / math.sqrt(3), places=5)

    def test_disabled_radio_is_silent(self):
        config = config_for("stereo", 2)
        config.radios[1].enabled = False
        r = ht.Renderer(config, ["FL", "FR"], 48000)
        out = r.process(np.ones((480, 2)) * 0.5)
        self.assertTrue(np.all(out[:, 2:] == 0))
        self.assertGreater(np.abs(out[:, 0]).max(), 0)


class FirBankTests(unittest.TestCase):
    def test_matches_a_plain_convolution_with_any_block_size(self):
        rng = np.random.default_rng(3)
        h = ht.lowpass_fir(80, 48000, 2049)
        x = rng.standard_normal((20000, 3))
        bank = ht.FirBank(h, 3)
        out, pos = [], 0
        for size in rng.integers(1, 1300, 200):
            out.append(bank.process(x[pos : pos + size]))
            pos += size
            if pos >= len(x):
                break
        y = np.concatenate(out)
        self.assertEqual(len(y), min(pos, len(x)))
        for ch in range(3):
            ref = np.convolve(x[:, ch], h)[: len(y) - bank.delay]
            self.assertLess(np.max(np.abs(y[bank.delay :, ch] - ref)), 1e-9)

    def test_empty_block(self):
        bank = ht.FirBank(ht.lowpass_fir(80, 48000, 2049), 2)
        self.assertEqual(bank.process(np.zeros((0, 2))).shape, (0, 2))


class KeepPlacesTests(unittest.TestCase):
    def test_a_box_that_keeps_its_job_keeps_its_place(self):
        config = config_for("5.1", 3)
        config.radios[0].left.x, config.radios[0].left.trim_db = -2.0, -3.0
        ht.apply_mode(config, "7.1")
        self.assertEqual(config.radios[0].left.x, -2.0)
        self.assertEqual(config.radios[0].left.trim_db, -3.0)

    def test_a_box_with_a_new_job_moves_to_its_place(self):
        config = config_for("5.1", 4)  # radio 3 = C/SUB, radio 4 = extra sub
        ht.apply_mode(config, "7.1")  # radio 3 = BL/BR now
        self.assertEqual(config.radios[2].left.role, "BL")
        self.assertEqual((config.radios[2].left.x, config.radios[2].left.y), ht.default_position("BL"))


class DriftTests(unittest.TestCase):
    def test_locks_to_a_faster_source(self):
        # Source runs 0.2 % fast against the stereo: the FIFO must not grow.
        for drift in (1.002, 0.998):
            rs = ht.DriftResampler(2, 48000, 48000, target_frames=1440)
            produced = 0.0
            for _ in range(6000):  # 60 s of 10 ms blocks
                produced += 480 * drift
                take = int(produced)
                produced -= take
                rs.push(np.zeros((take, 2), dtype=np.float32))
                rs.pull(480)
            # Measured after a pull: the FIFO sits one block under its target.
            self.assertLess(abs(rs.level() - 960), 250)
            self.assertAlmostEqual(1 / rs.ratio, drift, delta=0.0008)
            self.assertEqual(rs.underruns, 0)

    def test_rate_conversion_44k_to_48k(self):
        rs = ht.DriftResampler(1, 44100, 48000, target_frames=882)
        t = np.arange(44100 * 2) / 44100
        tone = np.sin(2 * np.pi * 1000 * t).astype(np.float32)[:, None]
        out = []
        for i in range(0, len(tone), 441):
            rs.push(tone[i : i + 441])
            out.append(rs.pull(480))
        y = np.concatenate(out)[48000:, 0]
        f = np.fft.rfftfreq(len(y), 1 / 48000)
        peak = f[np.argmax(np.abs(np.fft.rfft(y)))]
        self.assertAlmostEqual(peak, 1000, delta=10)


if __name__ == "__main__":
    unittest.main()
