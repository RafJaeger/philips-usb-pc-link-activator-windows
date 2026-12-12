from __future__ import annotations

import time
import unittest

import numpy as np

import home_theater as ht
import home_theater_engine as engine_mod
import wasapi


class FakeFormat:
    def __init__(self, channels=2, rate=48000, mask=0x3):
        self.channels, self.rate, self.channel_mask = channels, rate, mask
        self.bits, self.is_float = 32, True


class FakeCapture:
    """A 440 Hz tone arriving in real time, 10 ms packets."""

    available = True
    fail_next_read = False
    opened = 0

    def __init__(self, endpoint_id, buffer_ms=200):
        if not FakeCapture.available:
            raise OSError("CABLE Input nao existe")
        FakeCapture.opened += 1
        self.format = FakeFormat()
        self.t0 = time.monotonic()
        self.sent = 0

    def read(self):
        if FakeCapture.fail_next_read:
            FakeCapture.fail_next_read = False
            raise OSError("AUDCLNT_E_DEVICE_INVALIDATED")
        due = int((time.monotonic() - self.t0) * 48000) // 480 * 480
        n = due - self.sent
        if n <= 0:
            return np.zeros((0, 2), dtype=np.float32)
        t = (self.sent + np.arange(n)) / 48000
        self.sent = due
        tone = 0.5 * np.sin(2 * np.pi * 440 * t)
        return np.stack((tone, tone), axis=1).astype(np.float32)

    def close(self):
        pass


class FakeRender:
    streams: dict[str, "FakeRender"] = {}

    def __init__(self, endpoint_id, buffer_ms=120, channel_offset=None):
        self.rate = 48000
        self.written = []
        self.total = 0
        self.t0 = None
        self.channel_offset = channel_offset
        FakeRender.streams[endpoint_id if channel_offset is None else (endpoint_id, channel_offset)] = self

    def queued(self):
        if self.t0 is None:
            return 0
        played = int((time.monotonic() - self.t0) * self.rate)
        return max(0, self.total - played)

    def write(self, frames):
        if self.t0 is None:
            self.t0 = time.monotonic()
        self.written.append(np.array(frames))
        self.total += len(frames)

    def close(self):
        pass

    def audio(self):
        return np.concatenate(self.written) if self.written else np.zeros((0, 2))


def config(radios=2):
    c = ht.TheaterConfig(radios=[ht.RadioConfig(f"r{i}", f"Radio {i}") for i in range(radios)], source_id="cable")
    ht.apply_mode(c, "stereo")
    return c


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.saved = (wasapi.LoopbackCapture, wasapi.RenderStream, wasapi.output_level_db)
        wasapi.LoopbackCapture = FakeCapture
        wasapi.RenderStream = FakeRender
        wasapi.output_level_db = lambda _id: -6.0
        FakeCapture.available, FakeCapture.fail_next_read, FakeCapture.opened = True, False, 0
        FakeRender.streams = {}
        self.logs = []
        self.engine = engine_mod.HomeTheaterEngine(on_log=self.logs.append)

    def tearDown(self):
        self.engine.stop()
        wasapi.LoopbackCapture, wasapi.RenderStream, wasapi.output_level_db = self.saved

    def wait(self, check, timeout=3.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if check():
                return True
            time.sleep(0.02)
        return False

    def test_plays_on_every_radio(self):
        self.engine.start(config(2))
        self.assertTrue(self.wait(lambda: self.engine.status().playing))
        time.sleep(0.6)
        status = self.engine.status()
        self.assertEqual([r.connected for r in status.radios], [True, True])
        for stream in FakeRender.streams.values():
            self.assertGreater(np.abs(stream.audio()).max(), 0.3)

    def test_waits_for_the_source_and_starts_by_itself(self):
        FakeCapture.available = False
        self.engine.start(config(1))
        self.assertTrue(self.wait(lambda: "Esperando" in self.engine.status().error))
        self.assertTrue(self.engine.running)
        FakeCapture.available = True
        self.assertTrue(self.wait(lambda: self.engine.status().playing))

    def test_reconnects_when_the_source_changes(self):
        self.engine.start(config(1))
        self.assertTrue(self.wait(lambda: self.engine.status().playing))
        FakeCapture.fail_next_read = True
        self.assertTrue(self.wait(lambda: FakeCapture.opened >= 2))
        self.assertTrue(self.wait(lambda: self.engine.status().playing))
        self.assertTrue(any("Reconectando" in line for line in self.logs))

    def test_live_update_and_unplugged_radio(self):
        self.engine.start(config(2))
        self.assertTrue(self.wait(lambda: self.engine.status().playing))
        c = config(3)  # one more stereo, never plugged in
        original = wasapi.RenderStream

        def flaky(endpoint_id, buffer_ms=120):
            if endpoint_id == "r2":
                raise OSError("nao conectado")
            return original(endpoint_id, buffer_ms)

        wasapi.RenderStream = flaky
        self.engine.update(c)
        self.assertTrue(self.wait(lambda: len(self.engine.status().radios) == 3))
        time.sleep(0.3)
        status = self.engine.status()
        self.assertEqual([r.connected for r in status.radios], [True, True, False])
        self.assertTrue(self.engine.status().playing)

    def test_connectors_of_one_output_are_separate_stereos(self):
        c = config(1)
        c.radios += [ht.RadioConfig("pc", "PC - frente", channel_offset=0),
                     ht.RadioConfig("pc", "PC - traseira", channel_offset=4)]
        ht.apply_mode(c, "stereo")
        self.engine.start(c)
        self.assertTrue(self.wait(lambda: self.engine.status().playing))
        time.sleep(0.4)
        self.assertEqual(set(FakeRender.streams), {"r0", ("pc", 0), ("pc", 4)})
        self.assertEqual([r.connected for r in self.engine.status().radios], [True, True, True])
        for stream in FakeRender.streams.values():
            self.assertGreater(np.abs(stream.audio()).max(), 0.1)

    def test_meters_measure_every_box_and_count_clips(self):
        c = config(2)
        c.auto_distance = False
        c.radios[1].left.trim_db = 10.0  # 0.5 tone + 10 dB: over full scale
        c.radios[1].right.mute = True
        self.engine.start(c)
        self.assertTrue(self.wait(lambda: self.engine.status().playing))
        time.sleep(0.4)
        peaks, clips = self.engine.levels()
        self.assertEqual(len(peaks), 4)
        self.assertTrue(0.2 < peaks[0] < 1.0)
        self.assertGreater(peaks[2], 1.0)
        self.assertEqual(peaks[3], 0.0)
        self.assertEqual(clips[0], 0)
        self.assertGreater(clips[2], 0)
        self.assertEqual(clips[3], 0)
        # The peak is "since the last call"; the clip count keeps going.
        again, later = self.engine.levels()
        self.assertLess(again[0], 1.0)
        self.assertGreaterEqual(later[2], clips[2])

    def test_without_source_it_stops_with_a_message(self):
        c = config(1)
        c.source_id = ""
        self.engine.start(c)
        self.assertTrue(self.wait(lambda: not self.engine.running))
        self.assertIn("VB-CABLE", self.engine.status().error or self.logs[-1])


class SeamlessSwitchTests(unittest.TestCase):
    def test_new_settings_switch_without_a_click(self):
        """A warmed-up renderer with the same settings carries on exactly."""
        c = config(2)
        ht.apply_mode(c, "5.1")
        c.radios.append(ht.RadioConfig("r2", "Radio 2"))
        ht.apply_mode(c, "5.1")  # FL/FR, SL/SR, C/SUB: crossover and delays in use
        c.radios[1].left.x = -3.5  # unequal distances: real delays
        source = ["FL", "FR"]
        old = ht.Renderer(c, source, 48000)
        t = np.arange(48000) / 48000
        x = np.stack((np.sin(2 * np.pi * 220 * t), np.sin(2 * np.pi * 330 * t)), axis=1) * 0.5
        history = np.zeros((0, 2))
        for i in range(0, 24000, 480):
            old.process(x[i : i + 480])
            history = np.concatenate((history, x[i : i + 480]))[-engine_mod.HISTORY_FRAMES :]
        fresh = ht.Renderer(c, source, 48000)
        fresh.process(history[-fresh.memory_frames :])  # exactly what the engine feeds it
        block = x[24000:24480]
        a = old.process(block)
        b = fresh.process(block)
        self.assertLess(np.max(np.abs(a - b)), 1e-5)
        mixed = engine_mod.crossfade(a, b)
        self.assertLess(np.max(np.abs(mixed - a)), 1e-5)

    def test_crossfade_with_different_box_count_just_switches(self):
        a = np.ones((10, 4), dtype=np.float32)
        b = np.zeros((10, 6), dtype=np.float32)
        self.assertIs(engine_mod.crossfade(a, b), b)


if __name__ == "__main__":
    unittest.main()
