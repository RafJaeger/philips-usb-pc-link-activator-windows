"""Home theater with several Philips stereos (up to MAX_RADIOS).

Each stereo is a stereo USB sound card, so every stereo gives two boxes.
This module is the "AV receiver" part, free of any Windows API:

* speaker setup: every box gets a role (front, centre, surround, surround
  back, front wide, height, subwoofer, or plain stereo for "all together");
* decoding: 5.1/7.1 sources pass straight through; stereo sources can be
  upmixed Pro Logic style (centre, surrounds, backs);
* missing speakers: a channel without its speaker is panned between the
  nearest boxes around the listener (a missing centre becomes a phantom
  centre, missing backs go to the surrounds, and so on);
* extra speakers (wides, heights, rear centre) are filled from their
  neighbours, like the receivers' upmixers do;
* bass management: complementary linear-phase crossover, the low end of
  every box plus the LFE goes to the subwoofer(s);
* distance (delay) and level per box, polarity, mute;
* test signal (pink noise) per box;
* drift correction: each stereo has its own clock, so each output is
  resampled a tiny bit faster or slower to stay locked to the source.

All processing is block based with numpy (float32, frames x channels).
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field

import numpy as np
from i18n import tr

SPEED_OF_SOUND = 343.0  # m/s
MAX_RADIOS = 10
MAX_DISTANCE_M = 15.0


# --------------------------------------------------------------- roles


@dataclass(frozen=True)
class Role:
    key: str
    label: str
    short: str  # up to 8 characters, fits the stereo display
    azimuth: float | None  # degrees, 0 = front, negative = left
    height: bool = False


ROLES: tuple[Role, ...] = (
    Role("FL", tr("Frente esquerda"), tr("FRENTE E"), -30),
    Role("FR", tr("Frente direita"), tr("FRENTE D"), 30),
    Role("C", tr("Centro"), "CENTRO", 0),
    Role("SUB", tr("Subwoofer"), "SUB", None),
    Role("SL", tr("Surround esquerdo"), tr("SURR E"), -100),
    Role("SR", tr("Surround direito"), tr("SURR D"), 100),
    Role("BL", tr("Surround traseiro esquerdo"), tr("TRAS E"), -150),
    Role("BR", tr("Surround traseiro direito"), tr("TRAS D"), 150),
    Role("BC", tr("Surround traseiro central"), tr("TRAS C"), 180),
    Role("FWL", tr("Frente larga esquerda"), tr("LARGA E"), -60),
    Role("FWR", tr("Frente larga direita"), tr("LARGA D"), 60),
    Role("TFL", tr("Altura frontal esquerda"), tr("ALTO F E"), -45, True),
    Role("TFR", tr("Altura frontal direita"), tr("ALTO F D"), 45, True),
    Role("TRL", tr("Altura traseira esquerda"), tr("ALTO T E"), -135, True),
    Role("TRR", tr("Altura traseira direita"), tr("ALTO T D"), 135, True),
    Role("STL", tr("Estereo esquerdo"), tr("ESTER E"), None),
    Role("STR", tr("Estereo direito"), tr("ESTER D"), None),
    Role("MONO", tr("Mono"), "MONO", None),
    Role("OFF", tr("Desligada"), "DESLIG", None),
)
ROLE_BY_KEY = {role.key: role for role in ROLES}
# Roles with a place around the listener (the "bed" a receiver renders).
SURROUND_ROLES = tuple(r.key for r in ROLES if r.azimuth is not None)
STEREO_ROLES = ("STL", "STR", "MONO")

# Source channel order follows the WAVEFORMATEXTENSIBLE channel mask bits.
SPEAKER_BITS: tuple[tuple[int, str], ...] = (
    (0x1, "FL"),
    (0x2, "FR"),
    (0x4, "C"),
    (0x8, "LFE"),
    (0x10, "BL"),
    (0x20, "BR"),
    (0x40, "FLC"),
    (0x80, "FRC"),
    (0x100, "BC"),
    (0x200, "SL"),
    (0x400, "SR"),
    (0x800, "TC"),
    (0x1000, "TFL"),
    (0x2000, "TFC"),
    (0x4000, "TFR"),
    (0x8000, "TRL"),
    (0x10000, "TBC"),
    (0x20000, "TRR"),
)
DEFAULT_MASKS = {1: 0x4, 2: 0x3, 4: 0x33, 6: 0x3F, 8: 0x63F}


def channel_names(mask: int, count: int) -> list[str]:
    """Names of the interleaved source channels (receiver naming).

    Windows "5.1" uses the back bits for its surrounds; a receiver calls
    those surrounds, so BL/BR become SL/SR when there are no side bits.
    """
    if not mask:
        mask = DEFAULT_MASKS.get(count, 0)
    names = [name for bit, name in SPEAKER_BITS if mask & bit]
    if "SL" not in names and "BL" in names:
        names = ["SL" if n == "BL" else "SR" if n == "BR" else n for n in names]
    names = names[:count]
    while len(names) < count:
        names.append(f"X{len(names)}")
    return names


_JACKS = {
    ("FL", "FR"): tr("frente (conector verde)"),
    ("C", "LFE"): tr("centro e sub (conector laranja)"),
    ("BL", "BR"): tr("traseira (conector preto)"),
    ("SL", "SR"): tr("lateral (conector cinza)"),
}


def output_jacks(mask: int, count: int) -> list[tuple[int, str]]:
    """Connectors of a 5.1/7.1 output: (first channel, name) per stereo pair."""
    if count <= 2:
        return []
    names = channel_names(mask, count)
    has_back = "BL" in names
    jacks = []
    for offset in range(0, count - 1, 2):
        pair = (names[offset], names[offset + 1])
        if pair == ("SL", "SR") and not has_back:
            label = tr("traseira (conector preto)")
        else:
            label = _JACKS.get(pair, tr("canais {0} e {1}").format(offset + 1, offset + 2))
        jacks.append((offset, label))
    return jacks


def _offset_from(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value < 16 else None


def describe_source(mask: int, count: int) -> str:
    names = set(channel_names(mask, count))
    if count == 1:
        return tr("mono")
    if count == 2:
        return tr("estereo")
    full = len([n for n in names if n != "LFE"])
    return f"{full}.{1 if 'LFE' in names else 0}"


# ------------------------------------------------------------- config


@dataclass
class BoxConfig:
    role: str = "OFF"
    x: float = 0.0  # metres, listener at (0, 0); +x right
    y: float = 2.0  # metres, +y towards the screen
    trim_db: float = 0.0
    mute: bool = False
    invert: bool = False

    def distance(self) -> float:
        return max(0.3, math.hypot(self.x, self.y))

    def azimuth(self) -> float:
        return math.degrees(math.atan2(self.x, self.y))


@dataclass
class RadioConfig:
    endpoint_id: str
    name: str
    left: BoxConfig = field(default_factory=BoxConfig)
    right: BoxConfig = field(default_factory=BoxConfig)
    enabled: bool = True
    display: str = ""  # fixed text on this stereo's display; empty = the music
    # Not a Philips: one connector of a 5.1/7.1 output (first of its two
    # channels). None = the whole output, as a plain stereo.
    channel_offset: int | None = None

    @property
    def key(self) -> tuple[str, int | None]:
        """What the stereo plays on: output plus connector."""
        return (self.endpoint_id, self.channel_offset)

    def boxes(self) -> tuple[BoxConfig, BoxConfig]:
        return (self.left, self.right)


DISPLAY_MAX_CHARS = 24
_PAIR_DISPLAY = {
    ("FL", "FR"): tr("FRENTE"),
    ("SL", "SR"): tr("SURROUND"),
    ("BL", "BR"): tr("TRASEIRA"),
    ("FWL", "FWR"): tr("LARGA"),
    ("TFL", "TFR"): tr("ALTO F"),
    ("TRL", "TRR"): tr("ALTO T"),
    ("STL", "STR"): tr("ESTEREO"),
}
_SINGLE_DISPLAY = {"SUB": tr("SUBWOOFER"), "C": tr("CENTRO")}


def suggested_display(radio: RadioConfig) -> str:
    """What the stereo does, for its display: FRENTE, SUBWOOFER, CENTRO SUB..."""
    roles = [box.role for box in radio.boxes() if box.role != "OFF"]
    if not roles:
        return ""
    pair = tuple(roles)
    for known, text in _PAIR_DISPLAY.items():
        if pair in (known, known[::-1]):
            return text
    if len(set(roles)) == 1:
        return _SINGLE_DISPLAY.get(roles[0], ROLE_BY_KEY[roles[0]].short)
    return " ".join(ROLE_BY_KEY[role].short for role in roles)


MODES = (
    ("stereo", tr("Estereo juntos"), tr("Todos tocam a mesma musica.")),
    ("5.1", "5.1", tr("Frente, surround, centro e sub.")),
    ("7.1", "7.1", tr("Frente, surround, traseiras, centro e sub.")),
    ("9.1", tr("9.1 (frente larga)"), tr("O 7.1 com mais duas caixas na frente, abertas.")),
    ("7.1.4", tr("7.1.4 (alturas)"), tr("O 7.1 com quatro caixas no alto.")),
    ("custom", tr("Personalizado"), tr("Voce escolhe o que cada caixa faz.")),
)
MODE_LABELS = {key: label for key, label, _ in MODES}


@dataclass
class TheaterConfig:
    mode: str = "stereo"
    radios: list[RadioConfig] = field(default_factory=list)
    upmix: bool = True  # stereo sources -> Pro Logic style surround
    bass_management: bool = True
    crossover_hz: int = 120  # mini system speakers hold up to about 120 Hz
    # The boxes keep their own bass and the sub adds to it (a receiver's
    # "large" speakers). Off: below the crossover only the sub plays.
    full_range: bool = False
    lfe_gain_db: float = 0.0
    auto_distance: bool = True  # delay and level from the room map
    source_id: str = ""

    # ---- persistence ----

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @staticmethod
    def from_json(text: str) -> "TheaterConfig":
        try:
            data = json.loads(text or "{}")
        except ValueError:
            data = {}
        radios = []
        for item in data.get("radios", [])[:MAX_RADIOS]:
            try:
                radios.append(
                    RadioConfig(
                        endpoint_id=str(item["endpoint_id"]),
                        name=str(item.get("name") or "Radio"),
                        left=_box_from(item.get("left")),
                        right=_box_from(item.get("right")),
                        enabled=bool(item.get("enabled", True)),
                        display=str(item.get("display") or "")[:DISPLAY_MAX_CHARS],
                        channel_offset=_offset_from(item.get("channel_offset")),
                    )
                )
            except (KeyError, TypeError):
                continue
        config = TheaterConfig(radios=radios)
        for key in ("mode", "source_id"):
            if isinstance(data.get(key), str):
                setattr(config, key, data[key])
        for key in ("upmix", "bass_management", "auto_distance", "full_range"):
            if key in data:
                setattr(config, key, bool(data[key]))
        if "full_range" not in data and data.get("crossover_hz") == 80:
            data["crossover_hz"] = 120  # saved before 0.7.3 with the old default
        try:
            config.crossover_hz = int(min(250, max(40, int(data.get("crossover_hz", 120)))))
            config.lfe_gain_db = float(min(10.0, max(-20.0, float(data.get("lfe_gain_db", 0.0)))))
        except (TypeError, ValueError):
            pass
        if config.mode not in MODE_LABELS:
            config.mode = "custom"
        return config

    def boxes(self) -> list[BoxConfig]:
        """All boxes, two per radio, in output order."""
        out: list[BoxConfig] = []
        for radio in self.radios:
            out.extend(radio.boxes())
        return out

    def active_roles(self) -> set[str]:
        roles = set()
        for radio in self.radios:
            if not radio.enabled:
                continue
            for box in radio.boxes():
                if box.role != "OFF" and not box.mute:
                    roles.add(box.role)
        return roles


def _box_from(data) -> BoxConfig:
    box = BoxConfig()
    if not isinstance(data, dict):
        return box
    role = data.get("role")
    if role in ROLE_BY_KEY:
        box.role = role
    for key in ("x", "y", "trim_db"):
        try:
            setattr(box, key, float(data.get(key, getattr(box, key))))
        except (TypeError, ValueError):
            pass
    box.x = min(MAX_DISTANCE_M, max(-MAX_DISTANCE_M, box.x))
    box.y = min(MAX_DISTANCE_M, max(-MAX_DISTANCE_M, box.y))
    box.trim_db = min(12.0, max(-30.0, box.trim_db))
    box.mute = bool(data.get("mute", False))
    box.invert = bool(data.get("invert", False))
    return box


# Where a role sits on the room map by default (metres; listener at 0,0).
def default_position(role: str, distance: float = 2.5) -> tuple[float, float]:
    info = ROLE_BY_KEY.get(role)
    if role == "SUB":
        return (2.4, 2.4)  # front corner, clear of the front boxes on the map
    if info is None or info.azimuth is None:
        return (0.0, distance)
    rad = math.radians(info.azimuth)
    d = distance * (0.85 if info.height else 1.0)
    return (round(distance * math.sin(rad), 2), round(d * math.cos(rad), 2))


def _on_circle(azimuth: float, distance: float = 2.5) -> tuple[float, float]:
    rad = math.radians(azimuth)
    return (round(distance * math.sin(rad), 2), round(distance * math.cos(rad), 2))


# Two roles per radio: (left box, right box), in the order radios are used.
PRESETS: dict[str, tuple[tuple[str, str], ...]] = {
    "5.1": (("FL", "FR"), ("SL", "SR"), ("C", "SUB")),
    "7.1": (("FL", "FR"), ("SL", "SR"), ("BL", "BR"), ("C", "SUB")),
    "9.1": (("FL", "FR"), ("SL", "SR"), ("BL", "BR"), ("C", "SUB"), ("FWL", "FWR")),
    "7.1.4": (("FL", "FR"), ("SL", "SR"), ("BL", "BR"), ("C", "SUB"), ("TFL", "TFR"), ("TRL", "TRR")),
}


def apply_mode(config: TheaterConfig, mode: str) -> None:
    """Fill roles and map positions for a mode; extra radios join in stereo."""
    config.mode = mode if mode in MODE_LABELS else "custom"
    if config.mode == "custom":
        return
    # Only the stereos switched on take a place; the others keep theirs.
    radios = [radio for radio in config.radios if radio.enabled]
    if config.mode == "stereo":
        # Around the listener, all at the same distance: nothing is delayed
        # or turned down, every stereo plays the same left/right music.
        count = max(1, len(radios))
        arc = min(300.0, 120.0 * count)
        segment = arc / count
        for index, radio in enumerate(radios):
            start = -arc / 2 + index * segment
            radio.left = _place(radio.left, "STL", _on_circle(start + segment * 0.25))
            radio.right = _place(radio.right, "STR", _on_circle(start + segment * 0.75))
        return
    layout = list(PRESETS[config.mode])
    # With fewer stereos than the layout needs, keep the most important pairs:
    # fronts first, then centre/sub, then surrounds.
    if len(radios) < len(layout):
        priority = [("FL", "FR"), ("C", "SUB"), ("SL", "SR"), ("BL", "BR"), ("FWL", "FWR"), ("TFL", "TFR"), ("TRL", "TRR")]
        layout = [pair for pair in priority if pair in layout][: len(radios)]
        layout.sort(key=lambda pair: PRESETS[config.mode].index(pair))
    for index, radio in enumerate(radios):
        if index < len(layout):
            left, right = layout[index]
        else:
            # Beyond the layout: extra subwoofers, the way receivers add subs.
            left, right = ("SUB", "SUB") if index == len(layout) else ("OFF", "OFF")
        if left == right == "SUB":
            # Extra subs in opposite corners: smoother bass around the room.
            places = ((-2.4, 2.4), (2.4, -2.4))
        else:
            places = (default_position(left), default_position(right))
        radio.left = _place(radio.left, left, places[0])
        radio.right = _place(radio.right, right, places[1])


def _place(old: BoxConfig, role: str, where: tuple[float, float]) -> BoxConfig:
    """A box that keeps its job keeps its place on the map and its level."""
    if old.role == role:
        return old
    return BoxConfig(role, *where)


def suggest_role(box: BoxConfig, available: tuple[str, ...] = SURROUND_ROLES) -> str:
    """Nearest surround role to where the box sits on the map."""
    azimuth = box.azimuth()
    best, best_gap = "FL", 999.0
    for key in available:
        info = ROLE_BY_KEY[key]
        if info.azimuth is None or info.height:
            continue
        gap = abs((azimuth - info.azimuth + 180) % 360 - 180)
        if gap < best_gap:
            best, best_gap = key, gap
    return best


def distance_delays(boxes: list[BoxConfig], rate: int) -> list[int]:
    """Delay in samples so every box's sound arrives with the farthest one."""
    live = [b.distance() for b in boxes if b.role != "OFF"]
    far = max(live) if live else 0.0
    return [int(round((far - b.distance()) / SPEED_OF_SOUND * rate)) if b.role != "OFF" else 0 for b in boxes]


def distance_trims(boxes: list[BoxConfig]) -> list[float]:
    """Level trim (dB) so closer boxes do not sound louder (inverse distance)."""
    live = [b.distance() for b in boxes if b.role not in ("OFF", "SUB")]
    far = max(live) if live else 1.0
    out = []
    for b in boxes:
        if b.role in ("OFF", "SUB"):
            out.append(0.0)
        else:
            out.append(20.0 * math.log10(b.distance() / far))
    return out


# ------------------------------------------------------------ panning


def _pan_pair(azimuth: float, available: dict[str, float]) -> list[tuple[str, float]]:
    """Constant-power pan of a direction between the two nearest boxes around it."""
    if not available:
        return []
    for key, az in available.items():
        if abs((azimuth - az + 180) % 360 - 180) < 1.0:
            return [(key, 1.0)]
    ordered = sorted(available.items(), key=lambda item: item[1])
    if len(ordered) == 1:
        return [(ordered[0][0], 1.0)]
    # Find the neighbours on each side going around the circle.
    left_key, left_gap = None, 999.0
    right_key, right_gap = None, 999.0
    for key, az in ordered:
        diff = (az - azimuth + 180) % 360 - 180  # >0: speaker clockwise (to the right)
        if diff > 0 and diff < right_gap:
            right_key, right_gap = key, diff
        if diff < 0 and -diff < left_gap:
            left_key, left_gap = key, -diff
    # Receivers never spread a channel across a wide hole (e.g. a back
    # channel between the two side surrounds): beyond 130 degrees, nearest.
    if left_key is None or right_key is None or left_gap + right_gap > 130.0:
        # Nothing on one side (or the pair is too far apart): nearest box only.
        nearest = min(ordered, key=lambda item: abs((item[1] - azimuth + 180) % 360 - 180))
        return [(nearest[0], 1.0)]
    t = left_gap / (left_gap + right_gap)
    return [(left_key, math.cos(t * math.pi / 2)), (right_key, math.sin(t * math.pi / 2))]


def build_matrix(source: list[str], roles: set[str], upmix: bool) -> dict[str, dict[str, float]]:
    """Static part of the receiver: role -> {source channel: gain}.

    The dynamic parts (upmix delay, crossover) are applied by Renderer.
    Keys "AMB" and "AMB_D" stand for the Pro Logic surround signal (L-R) and
    its delayed copy, produced by the renderer for stereo sources.
    """
    surround = {r for r in roles if r in SURROUND_ROLES}
    party = {r for r in roles if r in STEREO_ROLES}
    out: dict[str, dict[str, float]] = {r: {} for r in roles if r != "OFF"}

    def add(role: str, channel: str, gain: float) -> None:
        if role in out and gain:
            out[role][channel] = out[role].get(channel, 0.0) + gain

    # "All together" boxes: standard downmix of anything to stereo.
    if party:
        down = _stereo_downmix(source)
        for role in party:
            for channel, (gl, gr) in down.items():
                if role == "STL":
                    add(role, channel, gl)
                elif role == "STR":
                    add(role, channel, gr)
                else:
                    add(role, channel, 0.5 * (gl + gr))

    if not surround:
        return out

    # 1) The "bed": every channel the source carries, or the upmix of stereo.
    bed: dict[str, dict[str, float]] = {}
    for channel in source:
        if channel == "LFE":
            continue
        if channel in ("FLC", "FRC"):
            target = "FL" if channel == "FLC" else "FR"
            bed.setdefault(target, {})[channel] = 0.7071
            bed.setdefault("C", {})[channel] = 0.7071
            continue
        if channel in ("TC", "TFC", "TBC"):
            pair = ("TFL", "TFR") if channel != "TBC" else ("TRL", "TRR")
            for target in pair:
                bed.setdefault(target, {})[channel] = 0.7071
            continue
        bed.setdefault(channel, {})[channel] = 1.0
    stereo_source = set(source) <= {"FL", "FR"}
    if stereo_source and upmix and len(surround - {"FL", "FR"}) > 0:
        # Pro Logic style: centre from L+R, surround from L-R (delayed).
        if "C" in surround:
            bed["C"] = {"FL": 0.5, "FR": 0.5}
            bed["FL"] = {"FL": 0.82, "FR": -0.18}
            bed["FR"] = {"FR": 0.82, "FL": -0.18}
        bed["SL"] = {"AMB": 0.7}
        bed["SR"] = {"AMB": -0.7}
        if {"BL", "BR", "BC"} & surround:
            bed["BL"] = {"AMB_D": 0.6}
            bed["BR"] = {"AMB_D": -0.6}

    # 2) Fill extra boxes from their neighbours (receiver upmixers).
    def mix(*parts: tuple[str, float]) -> dict[str, float]:
        result: dict[str, float] = {}
        for role, gain in parts:
            for channel, g in bed.get(role, {}).items():
                result[channel] = result.get(channel, 0.0) + g * gain
        return result

    if {"BL", "BR"} & surround and "BL" not in bed and "SL" in bed:
        # 5.1 on a 7.1 setup: backs from the surrounds (Pro Logic IIx idea).
        bed["BL"], bed["BR"] = mix(("SL", 0.7071)), mix(("SR", 0.7071))
        bed["SL"], bed["SR"] = mix(("SL", 0.7071)), mix(("SR", 0.7071))
    if "BC" in surround and "BC" not in bed:
        if "BL" in bed:
            bed["BC"] = mix(("BL", 0.5), ("BR", 0.5))
        elif "SL" in bed:
            bed["BC"] = mix(("SL", 0.5), ("SR", 0.5))
    if "FWL" in surround and "FWL" not in bed and "FL" in bed:
        bed["FWL"] = mix(("FL", 0.45), ("SL", 0.35))
        bed["FWR"] = mix(("FR", 0.45), ("SR", 0.35))
    if "TFL" in surround and "TFL" not in bed and "FL" in bed:
        bed["TFL"] = mix(("FL", 0.35), ("FR", -0.15), ("SL", 0.2))
        bed["TFR"] = mix(("FR", 0.35), ("FL", -0.15), ("SR", 0.2))
    if "TRL" in surround and "TRL" not in bed and "SL" in bed:
        bed["TRL"] = mix(("SL", 0.45), ("BL", 0.25))
        bed["TRR"] = mix(("SR", 0.45), ("BR", 0.25))

    # 3) Render every bed channel: its own box, or panned between neighbours.
    horizontal = {r: ROLE_BY_KEY[r].azimuth for r in surround if not ROLE_BY_KEY[r].height}
    heights = {r: ROLE_BY_KEY[r].azimuth for r in surround if ROLE_BY_KEY[r].height}
    for channel_role, contributions in bed.items():
        info = ROLE_BY_KEY.get(channel_role)
        if info is None or info.azimuth is None:
            continue
        if channel_role in surround:
            targets = [(channel_role, 1.0)]
        elif info.height and heights:
            targets = _pan_pair(info.azimuth, heights)
        else:
            # Heights without height boxes go to the floor boxes, a bit softer.
            targets = _pan_pair(info.azimuth, horizontal or heights)
            if info.height:
                targets = [(k, g * 0.7071) for k, g in targets]
        for role, gain in targets:
            for channel, g in contributions.items():
                add(role, channel, g * gain)

    # 4) LFE: to the sub, or folded into the fronts when there is no sub.
    if "LFE" in source:
        if "SUB" not in roles:
            fronts = [r for r in ("FL", "FR") if r in surround] or [r for r in ("C",) if r in surround]
            fronts = fronts or list(horizontal)[:2]
            for role in fronts:
                add(role, "LFE", 0.7071 if len(fronts) > 1 else 1.0)
    return out


def _stereo_downmix(source: list[str]) -> dict[str, tuple[float, float]]:
    """ITU style downmix gains (left, right) for each source channel."""
    gains = {
        "FL": (1.0, 0.0),
        "FR": (0.0, 1.0),
        "C": (0.7071, 0.7071),
        "LFE": (0.5, 0.5),
        "SL": (0.7071, 0.0),
        "SR": (0.0, 0.7071),
        "BL": (0.7071, 0.0),
        "BR": (0.0, 0.7071),
        "BC": (0.5, 0.5),
        "FLC": (0.85, 0.15),
        "FRC": (0.15, 0.85),
        "TFL": (0.5, 0.0),
        "TFR": (0.0, 0.5),
        "TRL": (0.5, 0.0),
        "TRR": (0.0, 0.5),
        "TC": (0.35, 0.35),
        "TFC": (0.35, 0.35),
        "TBC": (0.35, 0.35),
    }
    out = {ch: gains[ch] for ch in source if ch in gains}
    if source == ["FC"] or source == ["C"]:
        out = {source[0]: (1.0, 1.0)}
    return out


# ------------------------------------------------------- DSP blocks


def lowpass_fir(cutoff_hz: float, rate: int, taps: int) -> np.ndarray:
    """Windowed-sinc low-pass, unity DC gain, odd length (linear phase)."""
    taps = taps | 1
    m = (taps - 1) / 2
    n = np.arange(taps) - m
    fc = cutoff_hz / rate
    h = 2 * fc * np.sinc(2 * fc * n) * np.blackman(taps)
    return (h / h.sum()).astype(np.float64)


class FirBank:
    """Same long FIR on many channels: uniformly partitioned overlap-save.

    The filter is cut into pieces of `block` samples, so every FFT is only
    2 * block long whatever the filter length. Input of any size is queued
    and run in fixed blocks; the output comes out `delay` samples later
    (one block), always as many frames as went in.
    """

    def __init__(self, h: np.ndarray, channels: int, block: int = 256) -> None:
        h = np.asarray(h, dtype=np.float64)
        self.block = block
        parts = -(-len(h) // block)
        padded = np.zeros(parts * block)
        padded[: len(h)] = h
        self._spectra = np.fft.rfft(padded.reshape(parts, block), 2 * block, axis=1)
        self._fdl = np.zeros((parts, block + 1, channels), dtype=np.complex128)
        self._slot = 0  # where the newest input spectrum goes (circular)
        self._parts = np.arange(parts)
        self._prev = np.zeros((block, channels))
        self._in = np.zeros((0, channels))
        self._out = np.zeros((block, channels))
        self.delay = block

    def process(self, block: np.ndarray) -> np.ndarray:
        n = block.shape[0]
        b = self.block
        self._in = np.concatenate((self._in, block), axis=0)
        outs = [self._out]
        while self._in.shape[0] >= b:
            x = self._in[:b]
            self._in = self._in[b:]
            self._slot = (self._slot + 1) % len(self._parts)
            self._fdl[self._slot] = np.fft.rfft(np.concatenate((self._prev, x), axis=0), axis=0)
            # Slot q holds the input from (slot - q) blocks ago: pair it with
            # that piece of the filter.
            pieces = self._spectra[(self._slot - self._parts) % len(self._parts)]
            y = np.fft.irfft(np.einsum("pf,pfc->fc", pieces, self._fdl), 2 * b, axis=0)
            outs.append(y[b:])
            self._prev = x
        out = np.concatenate(outs, axis=0)
        self._out = out[n:]
        return out[:n]


class DelayBank:
    """Per-channel integer delays (samples) with a shared history."""

    def __init__(self, channels: int, max_delay: int) -> None:
        self.max_delay = max(0, int(max_delay))
        self.history = np.zeros((self.max_delay, channels), dtype=np.float64)

    def process(self, block: np.ndarray, delays) -> np.ndarray:
        n = block.shape[0]
        seg = np.concatenate((self.history, block), axis=0)
        out = np.empty_like(block)
        for ch, d in enumerate(delays):
            d = min(self.max_delay, max(0, int(d)))
            start = self.max_delay - d
            out[:, ch] = seg[start : start + n, ch]
        if self.max_delay:
            self.history = seg[-self.max_delay :]
        return out


def pink_noise(rate: int, seconds: float = 2.0, rms_db: float = -20.0, seed: int = 7) -> np.ndarray:
    """Band-limited pink noise loop, like the receivers' calibration tone."""
    n = int(rate * seconds)
    rng = np.random.default_rng(seed)
    spec = np.fft.rfft(rng.standard_normal(n))
    f = np.fft.rfftfreq(n, 1 / rate)
    shape = np.zeros_like(f)
    band = (f >= 40) & (f <= 16000)
    shape[band] = 1 / np.sqrt(f[band])
    noise = np.fft.irfft(spec * shape, n)
    noise *= 10 ** (rms_db / 20) / (np.sqrt(np.mean(noise**2)) or 1.0)
    return noise.astype(np.float64)


_NOISE: dict[int, np.ndarray] = {}


def _cached_noise(rate: int) -> np.ndarray:
    if rate not in _NOISE:
        _NOISE[rate] = pink_noise(rate)
    return _NOISE[rate]


# ------------------------------------------------------------ renderer


class Renderer:
    """Source block (frames x source channels) -> box block (frames x boxes)."""

    def __init__(self, config: TheaterConfig, source: list[str], rate: int) -> None:
        self.rate = int(rate)
        self.source = list(source)
        self.boxes = config.boxes()
        self.box_enabled = []
        for radio in config.radios:
            self.box_enabled.extend([radio.enabled, radio.enabled])
        roles = {b.role for b, on in zip(self.boxes, self.box_enabled) if on and not b.mute and b.role != "OFF"}
        self.roles = roles
        self.matrix = build_matrix(self.source, roles, config.upmix)
        self.has_sub = "SUB" in roles
        self.crossover = bool(config.bass_management and self.has_sub)
        self.full_range = config.full_range
        self.lfe_gain = 10 ** (config.lfe_gain_db / 20)

        # Pro Logic surround delay (~10 ms) and extra delay for the backs.
        self.amb_delay = int(0.010 * self.rate)
        self.back_delay = int(0.015 * self.rate)
        self._amb = DelayBank(2, self.amb_delay + self.back_delay)

        # Role order used internally, then mapped to boxes.
        self.role_list = sorted(r for r in self.matrix if r != "SUB")
        if self.crossover:
            taps = int(self.rate * 0.043) | 1  # ~2049 taps at 48 kHz (21 ms latency)
            self.fir = FirBank(lowpass_fir(config.crossover_hz, self.rate, taps), len(self.role_list) + 1)
            self.latency = (taps - 1) // 2 + self.fir.delay
        else:
            self.fir = None
            self.latency = 0
        self._align = DelayBank(len(self.role_list) + 1, self.latency)

        if config.auto_distance:
            delays = distance_delays(self.boxes, self.rate)
            trims = distance_trims(self.boxes)
        else:
            delays = [0] * len(self.boxes)
            trims = [0.0] * len(self.boxes)
        self.delays = delays
        counts: dict[str, int] = {}
        for b, on in zip(self.boxes, self.box_enabled):
            if on and not b.mute:
                counts[b.role] = counts.get(b.role, 0) + 1
        self.gains = []
        for b, on, trim in zip(self.boxes, self.box_enabled, trims):
            if not on or b.mute or b.role == "OFF":
                self.gains.append(0.0)
                continue
            g = 10 ** ((b.trim_db + trim) / 20)
            # Two boxes on one role share it (-3 dB each), like dual subs.
            g /= math.sqrt(counts.get(b.role, 1))
            self.gains.append(-g if b.invert else g)
        self._box_delay = DelayBank(len(self.boxes), max(delays + [0]))
        self.test_box: int | None = None
        self.test_gain = 1.0  # the test tone follows the Windows volume
        self._noise = _cached_noise(self.rate)
        self._noise_pos = 0

    @property
    def memory_frames(self) -> int:
        """How much past input fills every filter and delay line."""
        return self.latency + max(self.delays + [0]) + self.amb_delay + self.back_delay + 512

    def total_latency_ms(self) -> float:
        return 1000.0 * (self.latency + max(self.delays + [0])) / self.rate

    def _role_signals(self, x: np.ndarray) -> np.ndarray:
        """frames x (roles + sub) before bass management."""
        n = x.shape[0]
        chans = {name: x[:, i] for i, name in enumerate(self.source)}
        if "FL" in chans and "FR" in chans and any("AMB" in m for g in self.matrix.values() for m in g):
            amb = 0.7071 * (chans["FL"] - chans["FR"])
            stacked = np.stack((amb, amb), axis=1)
            delayed = self._amb.process(stacked, (self.amb_delay, self.amb_delay + self.back_delay))
            chans["AMB"] = delayed[:, 0]
            chans["AMB_D"] = delayed[:, 1]
        out = np.zeros((n, len(self.role_list) + 1))
        for i, role in enumerate(self.role_list):
            for channel, gain in self.matrix[role].items():
                if channel in chans:
                    out[:, i] += gain * chans[channel]
        if self.has_sub and "LFE" in chans:
            out[:, -1] = self.lfe_gain * chans["LFE"]
        return out

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float64)
        n = x.shape[0]
        roles = self._role_signals(x)
        if self.fir is not None:
            low = self.fir.process(roles)
            aligned = self._align.process(roles, [self.latency] * roles.shape[1])
            # The sub gets the low end of every box plus the LFE. Small
            # boxes lose it; full range boxes keep theirs too.
            high = aligned if self.full_range else aligned - low
            sub = low[:, :-1].sum(axis=1) + low[:, -1]
            high[:, -1] = 0.0
            roles = high
        else:
            sub = roles[:, -1]
        by_role = {role: roles[:, i] for i, role in enumerate(self.role_list)}
        by_role["SUB"] = sub
        boxes = np.zeros((n, len(self.boxes)))
        for i, (b, g) in enumerate(zip(self.boxes, self.gains)):
            if g and b.role in by_role:
                boxes[:, i] = g * by_role[b.role]
        if self.test_box is not None:
            boxes[:] = 0.0
            if 0 <= self.test_box < len(self.boxes):
                boxes[:, self.test_box] = self._noise_block(n) * self.test_gain
        boxes = self._box_delay.process(boxes, self.delays if self.test_box is None else [0] * len(self.boxes))
        return boxes.astype(np.float32)

    def _noise_block(self, n: int) -> np.ndarray:
        idx = (self._noise_pos + np.arange(n)) % len(self._noise)
        self._noise_pos = (self._noise_pos + n) % len(self._noise)
        return self._noise[idx]


# ------------------------------------------------------ drift control


class DriftResampler:
    """FIFO + linear-interpolation resampler for one output (one stereo).

    The source clock writes frames in; the stereo's own clock takes frames
    out. A PI controller nudges the ratio so the FIFO stays at its target,
    which keeps every stereo locked to the source without audible pitch
    change (corrections are limited to +-0.5 %).
    """

    def __init__(self, channels: int, in_rate: int, out_rate: int, target_frames: int,
                 prefill_frames: int = 0) -> None:
        self.channels = channels
        self.nominal = out_rate / in_rate  # output frames per input frame
        self.target = max(64, int(target_frames))
        # Extra frames gathered before (re)starting: the first pull fills the
        # stereo's own buffer and must still leave the FIFO at its target.
        self.prefill = max(0, int(prefill_frames))
        self.buffer = np.zeros((0, channels), dtype=np.float32)
        self.pos = 0.0  # fractional read position in buffer
        self.integral = 0.0
        self.smoothed = 0.0
        self.ratio = self.nominal
        self.underruns = 0
        self.filled = False

    def level(self) -> float:
        return self.buffer.shape[0] - self.pos

    def push(self, frames: np.ndarray) -> None:
        if frames.size:
            self.buffer = np.concatenate((self.buffer, frames.astype(np.float32)), axis=0)
        # Way too much queued (stall): drop back to the target.
        if self.level() > self.target * 4:
            drop = int(self.level() - self.target)
            self.buffer = self.buffer[int(self.pos) + drop :]
            self.pos = self.pos % 1.0
            self.integral = 0.0

    def pull(self, count: int) -> np.ndarray:
        if not self.filled:
            start = self.target + self.prefill
            if self.level() < start:
                return np.zeros((count, self.channels), dtype=np.float32)
            # Start exactly there: no backlog to drain later.
            extra = int(self.level() - start)
            if extra > 0:
                self.buffer = self.buffer[int(self.pos) + extra :]
                self.pos = self.pos % 1.0
            self.filled = True
            self.smoothed = 0.0
        # The level jumps by a whole block at every push/pull, so the error is
        # smoothed (~1 s) before it steers the ratio: no audible wobble.
        error = (self.level() - self.target) / self.target
        self.smoothed += 0.01 * (error - self.smoothed)
        self.integral = min(0.004, max(-0.004, self.integral + 0.00004 * self.smoothed))
        correction = min(0.005, max(-0.005, 0.008 * self.smoothed + self.integral))
        # More queued than wanted: read faster (fewer output frames per input).
        self.ratio = self.nominal * (1.0 - correction)
        step = 1.0 / self.ratio
        positions = self.pos + step * np.arange(count)
        last_needed = positions[-1] + 1 if count else self.pos
        if last_needed >= self.buffer.shape[0]:
            self.underruns += 1
            self.filled = False
            return np.zeros((count, self.channels), dtype=np.float32)
        base = positions.astype(np.int64)
        frac = (positions - base)[:, None].astype(np.float32)
        out = self.buffer[base] * (1 - frac) + self.buffer[base + 1] * frac
        self.pos = positions[-1] + step if count else self.pos
        cut = int(self.pos)
        if cut:
            self.buffer = self.buffer[cut:]
            self.pos -= cut
        return out
