"""Real-time home theater: capture -> receiver (home_theater) -> stereos.

One worker thread:
1. reads what Windows plays on the source (VB-CABLE "CABLE Input", set
   as the default output, in stereo, 5.1 or 7.1);
2. runs the receiver (decode, upmix, bass management, distance, level);
3. hands two boxes to each stereo through its drift resampler;
4. keeps every stereo's Windows queue topped up.

A stereo that is unplugged is retried every few seconds; the others keep
playing. If the source goes away or changes format (the user switches the
cable from stereo to 7.1, say), the capture is opened again by itself.
"""

from __future__ import annotations

from i18n import tr

import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np

import home_theater as ht

FIFO_MS = 25  # per-stereo resampler queue (absorbs capture jitter)
DEVICE_MS = 30  # what we keep queued in each stereo's Windows buffer
SILENCE_FILL_MS = 40  # no capture packets for this long: feed silence (test tone only)
RETRY_S = 3.0  # unplugged stereo
SOURCE_RETRY_S = 1.0  # source gone / changed format
HISTORY_FRAMES = 8192  # recent input, to warm up a new renderer before switching
TEST_FLOOR_DB = -30.0  # the test tone never goes quieter than this
CLIP_LEVEL = 1.0  # above full scale Windows cuts the wave: the box distorts


@dataclass
class RadioStatus:
    name: str
    connected: bool = False
    ratio_ppm: float = 0.0
    underruns: int = 0
    error: str = ""


@dataclass
class EngineStatus:
    running: bool = False
    source: str = ""
    source_layout: str = ""
    latency_ms: float = 0.0
    radios: list[RadioStatus] = field(default_factory=list)
    error: str = ""
    playing: bool = False  # the source is open and audio flows to the stereos


class _Output:
    def __init__(self, radio: ht.RadioConfig, index: int) -> None:
        self.radio = radio
        self.index = index
        self.stream = None
        self.resampler: ht.DriftResampler | None = None
        self.status = RadioStatus(radio.name)
        self.next_retry = 0.0


def _audio_thread_priority():
    """Ask Windows to schedule this thread like a player's audio thread
    (MMCSS "Pro Audio") with a 1 ms timer, so it is never late by tens of ms."""
    import ctypes

    handle = None
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
        avrt = ctypes.windll.avrt
        avrt.AvSetMmThreadCharacteristicsW.restype = ctypes.c_void_p
        task = ctypes.c_ulong(0)
        handle = avrt.AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(task))
    except Exception:  # noqa: BLE001 - priority is a bonus, not a requirement
        pass
    if not handle:
        try:
            ctypes.windll.kernel32.SetThreadPriority(ctypes.windll.kernel32.GetCurrentThread(), 15)
        except Exception:  # noqa: BLE001
            pass
    return handle


def _release_audio_priority(handle) -> None:
    import ctypes

    try:
        if handle:
            ctypes.windll.avrt.AvRevertMmThreadCharacteristics(ctypes.c_void_p(handle))
        ctypes.windll.winmm.timeEndPeriod(1)
    except Exception:  # noqa: BLE001
        pass


def crossfade(old: np.ndarray, new: np.ndarray) -> np.ndarray:
    """Old settings fade out while the new ones fade in, over one block."""
    n = old.shape[0]
    if n == 0 or old.shape != new.shape:
        return new
    ramp = (np.arange(n, dtype=np.float32) / n)[:, None]
    return old * (1.0 - ramp) + new * ramp


class HomeTheaterEngine:
    def __init__(self, on_log: Callable[[str], None] | None = None) -> None:
        self._log = on_log or (lambda _m: None)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._config: ht.TheaterConfig | None = None
        self._version = 0
        self._applied_version = 0
        # (version, source info, renderer, input frame count it has seen)
        self._prebuilt: tuple[int, tuple, ht.Renderer, int] | None = None
        self._source_info: tuple | None = None  # (channel names, rate) once open
        self._history: tuple[np.ndarray, int] | None = None  # recent input, frames seen
        self._test_box: int | None = None
        self._test_level = 1.0
        self._status = EngineStatus()
        # Box meters: highest peak since the screen last asked, and how many
        # blocks went over full scale (per box, radio * 2 + side).
        self._peaks = np.zeros(0, dtype=np.float32)
        self._clips = np.zeros(0, dtype=np.int64)

    # ----- public API (any thread) -----

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, config: ht.TheaterConfig) -> None:
        self.stop()
        with self._lock:
            self._config = config
            self._version += 1
            self._applied_version = self._version
            self._prebuilt = None
            self._source_info = None
            self._history = None
            self._test_box = None
            self._status = EngineStatus(running=True, source=config.source_id)
            self._peaks = np.zeros(0, dtype=np.float32)
            self._clips = np.zeros(0, dtype=np.int64)
        # Hand the GIL around more often, so the audio thread never waits long
        # for it while the window is busy.
        sys.setswitchinterval(0.001)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="home-theater", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=3)
        with self._lock:
            self._status = EngineStatus()

    def update(self, config: ht.TheaterConfig) -> None:
        """Apply new settings while playing (roles, distances, levels...).

        The new receiver is built and warmed up here, in the caller's thread,
        with the recent input; the audio thread only feeds it the few blocks
        that arrived meanwhile and crossfades to it."""
        with self._lock:
            self._config = config
            self._version += 1
            version, info, history = self._version, self._source_info, self._history
        if info is None or history is None:
            return
        renderer = ht.Renderer(config, info[0], info[1])
        frames, seen = history
        if frames.shape[0]:
            renderer.process(frames[-renderer.memory_frames :])
        with self._lock:
            if self._version == version:
                self._prebuilt = (version, info, renderer, seen)

    def test_box(self, box_index: int | None) -> None:
        """Pink noise on one box (radio index * 2 + 0/1), or None to stop."""
        with self._lock:
            config = self._config
        # Read here, not in the audio thread: asking Windows can take a while.
        gain = self._test_gain(config) if box_index is not None and config is not None else 1.0
        with self._lock:
            self._test_box = box_index
            self._test_level = gain

    def levels(self) -> tuple[list[float], list[int]]:
        """Peak of every box since the last call (1.0 = full scale) and how
        many blocks of each box went over full scale since it started."""
        with self._lock:
            peaks, clips = self._peaks.tolist(), self._clips.tolist()
            self._peaks = np.zeros_like(self._peaks)
        return peaks, clips

    def status(self) -> EngineStatus:
        with self._lock:
            s = self._status
            return EngineStatus(
                s.running, s.source, s.source_layout, s.latency_ms,
                [RadioStatus(r.name, r.connected, r.ratio_ppm, r.underruns, r.error) for r in s.radios],
                s.error, s.playing,
            )

    # ----- worker -----

    def _set_status(self, **values) -> None:
        with self._lock:
            for key, value in values.items():
                setattr(self._status, key, value)

    def _run(self) -> None:
        import comtypes

        comtypes.CoInitialize()
        mmcss = _audio_thread_priority()
        state = _WorkerState()
        try:
            with self._lock:
                config = self._config
            if config is None or not config.source_id:
                raise RuntimeError(tr("Escolha a placa de som virtual (VB-CABLE) como fonte do som."))
            while not self._stop.is_set():
                if state.capture is None:
                    if not self._open_source(state):
                        time.sleep(0.05)
                        continue
                self._step(state)
                time.sleep(0.003)
        except Exception as exc:  # noqa: BLE001
            self._set_status(error=str(exc), running=False, playing=False)
            self._log(tr("Surround Link parou: {0}").format(exc))
        finally:
            for out in state.outputs:
                if out.stream is not None:
                    out.stream.close()
            if state.capture is not None:
                state.capture.close()
            _release_audio_priority(mmcss)
            with self._lock:
                self._source_info = None
                self._history = None
            self._set_status(running=False, playing=False)

    def _open_source(self, state: "_WorkerState") -> bool:
        """Open (or reopen) the capture. False while the source is missing."""
        import wasapi

        now = time.monotonic()
        if now < state.next_source_try:
            return False
        with self._lock:
            config, version = self._config, self._version
        try:
            capture = wasapi.LoopbackCapture(config.source_id)
        except Exception as exc:  # noqa: BLE001 - not installed yet, unplugged...
            state.next_source_try = now + SOURCE_RETRY_S
            if not state.waiting_logged:
                self._log(tr("Surround Link: esperando a placa de som virtual ({0}).").format(exc))
                state.waiting_logged = True
            self._set_status(error=tr("Esperando a placa de som virtual..."), playing=False)
            return False
        fmt = capture.format
        source = ht.channel_names(fmt.channel_mask, fmt.channels)
        if state.rate is not None and state.rate != fmt.rate:
            # Every stereo's resampler depends on the source rate.
            for out in state.outputs:
                if out.stream is not None:
                    out.stream.close()
            state.outputs = []
        state.capture, state.rate, state.source = capture, fmt.rate, source
        state.fmt = fmt
        state.history = np.zeros((0, fmt.channels), dtype=np.float32)
        state.seen = 0
        state.renderer = ht.Renderer(config, source, fmt.rate)
        state.pending = None
        state.last_data = time.monotonic()
        state.waiting_logged = False
        with self._lock:
            self._applied_version = version
            self._prebuilt = None
            self._source_info = (source, fmt.rate)
            self._history = (state.history, 0)
        state.outputs = self._sync_outputs(state.outputs, config, fmt.rate)
        layout = ht.describe_source(fmt.channel_mask, fmt.channels)
        self._set_status(
            running=True,
            source=config.source_id,
            source_layout=layout,
            latency_ms=self._latency(state.renderer),
            radios=[o.status for o in state.outputs],
            error="",
            playing=True,
        )
        live = len([r for r in config.radios if r.enabled])
        self._log(
            tr("Surround Link ligado: fonte {0}, {1} Hz, {2} {3}, atraso de {4:.0f} ms.").format(layout, fmt.rate, live, tr('radio') if live == 1 else tr('radios'), self._latency(state.renderer))
        )
        return True

    def _step(self, state: "_WorkerState") -> None:
        with self._lock:
            config, version = self._config, self._version
            prebuilt = self._prebuilt
            test, test_level = self._test_box, self._test_level
            outdated = version != self._applied_version
            if outdated:
                self._applied_version = version
                self._prebuilt = None
        if outdated and config is not None:
            info = (state.source, state.rate)
            missed = None
            if prebuilt is not None and prebuilt[0] == version and prebuilt[1] == info:
                fresh = prebuilt[2]
                missed = state.seen - prebuilt[3]
            else:
                fresh = ht.Renderer(config, state.source, state.rate)
            # Its filters and delays must hold the recent past before it
            # plays: feed what it has not seen yet (usually a block or two).
            if missed is None or missed > state.history.shape[0]:
                missed = min(state.history.shape[0], fresh.memory_frames)
            if missed > 0:
                fresh.process(state.history[-missed:])
            state.pending = fresh
            state.outputs = self._sync_outputs(state.outputs, config, state.rate)
            self._set_status(latency_ms=self._latency(fresh), radios=[o.status for o in state.outputs])

        state.test, state.test_gain = test, test_level
        for renderer in (state.renderer, state.pending):
            if renderer is not None:
                renderer.test_box = test
                renderer.test_gain = state.test_gain

        try:
            block = state.capture.read()
        except Exception as exc:  # noqa: BLE001 - source removed or format changed
            state.capture.close()
            state.capture = None
            state.next_source_try = time.monotonic() + SOURCE_RETRY_S
            self._log(tr("Surround Link: a placa virtual mudou ou saiu ({0}). Reconectando...").format(exc))
            self._set_status(error=tr("Reconectando a placa de som virtual..."), playing=False)
            return
        now = time.monotonic()
        if block.shape[0]:
            state.last_data = now
        elif test is not None and now - state.last_data > SILENCE_FILL_MS / 1000:
            # Windows sends nothing while nothing plays. The stereos play
            # silence by themselves then (their queue runs dry), but the
            # test tone needs blocks to ride on.
            frames = int((now - state.last_data) * state.rate)
            block = np.zeros((frames, state.fmt.channels), dtype=np.float32)
            state.last_data = now
        if block.shape[0]:
            state.history = np.concatenate((state.history, block), axis=0)[-HISTORY_FRAMES:]
            state.seen += block.shape[0]
            with self._lock:
                self._history = (state.history, state.seen)
            boxes = state.renderer.process(block)
            if state.pending is not None:
                boxes = crossfade(boxes, state.pending.process(block))
                state.renderer, state.pending = state.pending, None
            self._measure(boxes)
            for out in state.outputs:
                if out.resampler is not None and 2 * out.index + 2 <= boxes.shape[1]:
                    out.resampler.push(boxes[:, 2 * out.index : 2 * out.index + 2])
        elif state.pending is not None and now - state.last_data > 0.1:
            # Nothing has played for a while: nothing to fade, just switch.
            # (Between two blocks of a playing stream it waits for the next
            # block, or the level would jump.)
            state.renderer, state.pending = state.pending, None
        self._feed(state.outputs, state.rate)

    def _measure(self, boxes: np.ndarray) -> None:
        if not boxes.shape[0]:
            return
        level = np.abs(boxes)
        peak = level.max(axis=0)
        over = (level > CLIP_LEVEL).any(axis=0)
        with self._lock:
            if self._peaks.shape != peak.shape:
                self._peaks = np.zeros(peak.shape, dtype=np.float32)
                self._clips = np.zeros(peak.shape, dtype=np.int64)
            np.maximum(self._peaks, peak, out=self._peaks)
            self._clips += over

    def _test_gain(self, config: ht.TheaterConfig | None) -> float:
        """The test tone follows the Windows volume, like the music does."""
        import wasapi

        try:
            level = min(0.0, wasapi.output_level_db(config.source_id))
        except Exception:  # noqa: BLE001
            return 1.0
        return 10 ** (max(TEST_FLOOR_DB, level) / 20)

    @staticmethod
    def _latency(renderer: ht.Renderer) -> float:
        return 10 + FIFO_MS + DEVICE_MS + renderer.total_latency_ms()

    def _open_outputs(self, outputs: list[_Output], rate: int) -> None:
        import wasapi

        now = time.monotonic()
        for out in outputs:
            if out.stream is not None or not out.radio.enabled or now < out.next_retry:
                continue
            try:
                if out.radio.channel_offset is None:
                    out.stream = wasapi.RenderStream(out.radio.endpoint_id)
                else:
                    out.stream = wasapi.RenderStream(
                        out.radio.endpoint_id, channel_offset=out.radio.channel_offset
                    )
                out.resampler = ht.DriftResampler(
                    2, rate, out.stream.rate, int(rate * FIFO_MS / 1000), int(rate * DEVICE_MS / 1000)
                )
                out.status.connected = True
                out.status.error = ""
            except Exception as exc:  # noqa: BLE001 - unplugged or busy
                out.stream = None
                out.resampler = None
                out.status.connected = False
                out.status.error = str(exc)
                out.next_retry = now + RETRY_S

    def _sync_outputs(self, outputs: list[_Output], config: ht.TheaterConfig, rate: int) -> list[_Output]:
        """Keep streams of stereos that stay, open new ones, close removed ones."""
        old = {o.radio.key: o for o in outputs}
        fresh: list[_Output] = []
        for i, radio in enumerate(config.radios):
            out = old.pop(radio.key, None)
            if out is None:
                out = _Output(radio, i)
            out.radio, out.index = radio, i
            out.status.name = radio.name
            if not radio.enabled:
                if out.stream is not None:
                    out.stream.close()
                out.stream, out.resampler = None, None
                out.status.connected = False
                out.status.error = ""
            fresh.append(out)
        for out in old.values():
            if out.stream is not None:
                out.stream.close()
        self._open_outputs(fresh, rate)
        return fresh

    def _feed(self, outputs: list[_Output], rate: int) -> None:
        reopen = False
        for out in outputs:
            if out.stream is None or out.resampler is None:
                reopen = reopen or out.radio.enabled
                continue
            try:
                want = int(out.stream.rate * DEVICE_MS / 1000) - out.stream.queued()
                if want > 0:
                    out.stream.write(out.resampler.pull(want))
                out.status.ratio_ppm = (out.resampler.ratio / out.resampler.nominal - 1.0) * 1e6
                out.status.underruns = out.resampler.underruns
            except Exception as exc:  # noqa: BLE001 - stereo unplugged
                out.stream.close()
                out.stream, out.resampler = None, None
                out.status.connected = False
                out.status.error = str(exc)
                out.next_retry = time.monotonic() + RETRY_S
                self._log(tr("Surround Link: {0} saiu ({1}). Tentando de novo.").format(out.radio.name, exc))
        if reopen:
            self._open_outputs(outputs, rate)


class _WorkerState:
    """Everything the audio thread keeps between blocks."""

    def __init__(self) -> None:
        self.capture = None
        self.fmt = None
        self.rate: int | None = None
        self.source: list[str] = []
        self.renderer: ht.Renderer | None = None
        self.pending: ht.Renderer | None = None
        self.outputs: list[_Output] = []
        self.history = np.zeros((0, 2), dtype=np.float32)
        self.seen = 0  # input frames received since the source opened
        self.last_data = 0.0
        self.next_source_try = 0.0
        self.waiting_logged = False
        self.test: int | None = None
        self.test_gain = 1.0
