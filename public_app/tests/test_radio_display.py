"""Surround Link: a text of its own on each stereo's display."""

from __future__ import annotations

import threading
import time
import unittest

import usb1

import home_theater as ht
import philips_pc_link_core as core
import wasapi
from display_modes import DisplayComposer
from pc_link_protocol import MediaInfo, PcLinkSession
from tests.test_pc_link_protocol import Clock, FakeHandle, FakeHost, session


def frame_text(frame: bytes) -> str:
    return frame[3:].decode("ascii")


class LabelSessionTests(unittest.TestCase):
    def test_label_replaces_the_music_and_is_centred(self):
        label = {"text": "SUB"}
        item = session(FakeHost(), composer=DisplayComposer(), label=lambda: label["text"])
        handle = FakeHandle()
        item.handle_request(handle, bytes.fromhex("80 40"))
        self.assertEqual(frame_text(handle.frames()[-1]), "  SUB ")  # centred in 8, + end marker

    def test_long_label_scrolls(self):
        clock = Clock()
        item = session(FakeHost(), label=lambda: "SURROUND TRASEIRO", monotonic=clock)
        first = item.current_display()
        self.assertEqual(first, "SURROUND")
        clock.now += 5.0
        item.state.unit_active = True
        item.poll_events(FakeHandle())
        self.assertNotEqual(item.current_display(), first)

    def test_setting_and_clearing_the_label_tells_the_unit(self):
        clock = Clock()
        host = FakeHost(MediaInfo(title="One", artist="A", status="playing"))
        label = {"text": ""}
        item = session(host, composer=DisplayComposer(), label=lambda: label["text"], monotonic=clock)
        handle = FakeHandle()
        item.handle_request(handle, bytes.fromhex("80 4a"))
        item.poll_events(handle)
        clock.now += 1.0
        item.poll_events(handle)
        handle.writes.clear()

        label["text"] = "L R"
        clock.now += 1.0
        item.poll_events(handle)
        self.assertEqual(handle.frames(), [bytes.fromhex("02 A1 02")])
        self.assertEqual(item.current_display().strip(), "L R")

        handle.writes.clear()
        label["text"] = ""
        clock.now += 1.0
        item.poll_events(handle)
        self.assertEqual(handle.frames(), [bytes.fromhex("02 A1 02")])
        self.assertNotIn("L R", item.current_display())

    def test_accents_are_removed(self):
        item = session(FakeHost(), label=lambda: "Fundão")
        self.assertEqual(item.current_display().strip(), "Fundao")


class SuggestionTests(unittest.TestCase):
    def radio(self, left, right):
        r = ht.RadioConfig("x", "Radio")
        r.left.role, r.right.role = left, right
        return r

    def test_names_for_the_usual_pairs(self):
        self.assertEqual(ht.suggested_display(self.radio("FL", "FR")), "FRENTE")
        self.assertEqual(ht.suggested_display(self.radio("SR", "SL")), "SURROUND")
        self.assertEqual(ht.suggested_display(self.radio("SUB", "SUB")), "SUBWOOFER")
        self.assertEqual(ht.suggested_display(self.radio("SUB", "OFF")), "SUBWOOFER")
        self.assertEqual(ht.suggested_display(self.radio("C", "SUB")), "CENTRO SUB")
        self.assertEqual(ht.suggested_display(self.radio("OFF", "OFF")), "")

    def test_text_is_saved(self):
        config = ht.TheaterConfig(radios=[ht.RadioConfig("a", "Radio", display="L R")])
        again = ht.TheaterConfig.from_json(config.to_json())
        self.assertEqual(again.radios[0].display, "L R")
        self.assertEqual(ht.TheaterConfig.from_json('{"radios":[{"endpoint_id":"a"}]}').radios[0].display, "")


class LocationTests(unittest.TestCase):
    def test_windows_location_matches_libusb_format(self):
        device_id = "USB\\VID_0471&PID_0111\\5&18D671F8&0&3"
        path = "PCIROOT(0)#PCI(1400)#USBROOT(0)#USB(3)#USB(2)"
        self.assertEqual(wasapi.usb_location_from(device_id, path), "0471:0111@3.2")
        self.assertIsNone(wasapi.usb_location_from("HDAUDIO\\FUNC_01", path))
        self.assertIsNone(wasapi.usb_location_from(device_id, "PCIROOT(0)#USBROOT(0)"))

    def test_libusb_location(self):
        self.assertEqual(core.usb_location(FakeDevice(ports=(3, 2))), "0471:0111@3.2")


# ----- one more stereo served by the listener -----


class FakeUsbHandle(FakeHandle):
    """A stereo that asks for its display text once, then stays quiet."""

    def __init__(self, reports: list[bytes]):
        super().__init__()
        self.reports = list(reports)
        self.closed = False

    def claimInterface(self, _number):  # noqa: N802
        pass

    def releaseInterface(self, _number):  # noqa: N802
        pass

    def interruptRead(self, _endpoint, _size, timeout):  # noqa: N802
        if self.reports:
            return self.reports.pop(0)
        time.sleep(min(timeout, 20) / 1000)
        raise usb1.USBErrorTimeout(usb1.libusb1.LIBUSB_ERROR_TIMEOUT)

    def getDevice(self):  # noqa: N802
        return FakeDevice()

    def close(self):
        self.closed = True


class FakeDevice:
    def __init__(self, ports=(1,), handle=None):
        self.ports = ports
        self.handle = handle

    def getVendorID(self):  # noqa: N802
        return 0x0471

    def getProductID(self):  # noqa: N802
        return 0x0111

    def getPortNumberList(self):  # noqa: N802
        return list(self.ports)

    def open(self):
        return self.handle


class FakeContext:
    def __init__(self, devices):
        self.devices = devices

    def getDeviceIterator(self, skip_on_error=True):  # noqa: N802
        return iter(self.devices)


class ExtraRadioTests(unittest.TestCase):
    def test_other_stereo_gets_its_own_text_and_commands(self):
        host = FakeHost()
        events: list[str] = []
        listener = core.RadioButtonListener(lambda name, _raw: events.append(name), lambda _m: None,
                                            pc_link=session(host))
        extra = FakeUsbHandle([bytes.fromhex("80 40"), bytes.fromhex("80 06")])
        sessions: dict[str, PcLinkSession] = {}

        def factory(location):
            sessions[location] = session(host, label=lambda: "SUBWOOFER")
            return sessions[location]

        listener._extra_session = factory
        ctx = FakeContext([FakeDevice((1,)), FakeDevice((2,), extra)])
        threads = listener._open_extras(ctx, "0471:0111@1")
        self.assertEqual(listener.extra_locations, ["0471:0111@2"])
        deadline = time.monotonic() + 2
        while ("step", 1) not in host.calls and time.monotonic() < deadline:
            time.sleep(0.01)
        listener._stop.set()
        for thread in threads:
            thread.join(2)
        self.assertTrue(extra.closed)
        texts = [frame_text(f) for f in extra.frames() if f[1] == 0x40]
        self.assertTrue(texts and texts[0].startswith("SUBWOOFER"[:8]))
        self.assertIn(("step", 1), host.calls)  # its volume button still works

    def test_without_surround_nothing_else_is_opened(self):
        listener = core.RadioButtonListener(lambda *_a: None, lambda _m: None, pc_link=session())
        ctx = FakeContext([FakeDevice((1,)), FakeDevice((2,), FakeUsbHandle([]))])
        self.assertEqual(listener._open_extras(ctx, "0471:0111@1"), [])
        self.assertEqual(listener.extra_locations, [])

    def test_changing_the_factory_restarts_a_running_listener(self):
        listener = core.RadioButtonListener(lambda *_a: None, lambda _m: None, pc_link=session())
        calls = []
        listener.stop = lambda: calls.append("stop")
        listener.start = lambda: calls.append("start")
        listener._thread = threading.Thread(target=time.sleep, args=(0.2,))
        listener._thread.start()
        factory = lambda _loc: None  # noqa: E731
        listener.set_extra_sessions(factory)
        listener.set_extra_sessions(factory)  # same one: nothing to do
        self.assertEqual(calls, ["stop", "start"])
        listener._thread.join()


class ConnectorTests(unittest.TestCase):
    def test_connectors_of_7_1_and_5_1(self):
        self.assertEqual([label for _o, label in ht.output_jacks(0x63F, 8)], [
            "frente (conector verde)", "centro e sub (conector laranja)",
            "traseira (conector preto)", "lateral (conector cinza)"])
        self.assertEqual(ht.output_jacks(0x3F, 6)[2], (4, "traseira (conector preto)"))
        self.assertEqual(ht.output_jacks(0x3, 2), [])

    def test_connector_is_saved(self):
        config = ht.TheaterConfig(radios=[ht.RadioConfig("a", "PC", channel_offset=4)])
        self.assertEqual(ht.TheaterConfig.from_json(config.to_json()).radios[0].channel_offset, 4)
        bad = '{"radios":[{"endpoint_id":"a","channel_offset":"x"}]}'
        self.assertIsNone(ht.TheaterConfig.from_json(bad).radios[0].channel_offset)

    def test_connector_stream_writes_only_its_channels(self):
        import ctypes
        import numpy as np

        stream = wasapi.RenderStream.__new__(wasapi.RenderStream)
        stream.channels, stream.offset, stream._started = 8, 4, True
        buffer = (ctypes.c_float * (3 * 8))()

        class Render:
            def GetBuffer(self, _count):  # noqa: N802
                return ctypes.addressof(buffer)

            def ReleaseBuffer(self, _count, _flags):  # noqa: N802
                pass

        stream.render = Render()
        stream.write(np.array([[0.5, -0.5]] * 3, dtype=np.float32))
        frames = np.ctypeslib.as_array(buffer).reshape(3, 8)
        self.assertTrue(np.all(frames[:, 4] == 0.5) and np.all(frames[:, 5] == -0.5))
        self.assertEqual(np.count_nonzero(frames[:, [0, 1, 2, 3, 6, 7]]), 0)


if __name__ == "__main__":
    unittest.main()
