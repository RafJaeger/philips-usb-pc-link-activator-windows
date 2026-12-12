"""Surround Link tab: several stereos playing together as one home theater.

Windows plays into a virtual sound card (VB-CABLE, set to 5.1 or 7.1).
The engine captures it, does what an A/V receiver does (decode, upmix,
bass management, distance and level) and sends two boxes to each stereo.
This tab is where the user picks the mode, says what each box does and
drags the boxes to where they really are in the room.
"""

from __future__ import annotations

import math
import subprocess

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

import home_theater as ht
from i18n import tr
from theme import ACCENT, LED_OFF, LED_ON, LED_WAIT, MUTED, PANEL, PANEL_EDGE, TEXT

OTHER_SOURCE_KEY = "surround_other_source"
SETTINGS_KEY = "surround_link"
PREVIOUS_DEFAULT_KEY = "surround_previous_default"  # output to give back on stop
OUR_DEFAULT_KEY = "surround_our_default"  # the output we switched Windows to
AUTOSTART_KEY = "surround_autostart"

# Colour of each kind of box on the room map.
ROLE_COLORS = {
    "FL": "#2f8be6", "FR": "#2f8be6", "FWL": "#2fb3c9", "FWR": "#2fb3c9",
    "C": "#62d8ff", "SUB": "#f0903a",
    "SL": "#43c97a", "SR": "#43c97a", "BL": "#a77bf0", "BR": "#a77bf0", "BC": "#a77bf0",
    "TFL": "#e66fb0", "TFR": "#e66fb0", "TRL": "#e66fb0", "TRR": "#e66fb0",
    "STL": "#2f8be6", "STR": "#2f8be6", "MONO": "#2f8be6", "OFF": "#4a525e",
}
# How many stereos each mode really wants (shown on the mode cards).
MODE_RADIOS = {"stereo": tr("1 a 10 radios"), "5.1": tr("3 radios"), "7.1": tr("4 radios"), "9.1": tr("5 radios"),
               "7.1.4": tr("6 radios"), "custom": tr("Do seu jeito")}

LOCAL_STYLE = f"""
QFrame#modeCard {{ background: {PANEL}; border: 1px solid {PANEL_EDGE}; border-radius: 12px; }}
QFrame#modeCard:hover {{ border-color: {ACCENT}; }}
QFrame#modeCard[selected="true"] {{ background: #172a40; border: 2px solid {ACCENT}; }}
QLabel#modeTitle {{ font-size: 16px; font-weight: 800; color: {TEXT}; }}
QLabel#modeText {{ font-size: 12px; color: {MUTED}; }}
QLabel#modeBadge {{ font-size: 11px; font-weight: 700; color: #9fd3ff; }}
QFrame#radioRow {{ background: {PANEL}; border: 1px solid {PANEL_EDGE}; border-radius: 10px; }}
QFrame#radioRow[selected="true"] {{ border-color: {ACCENT}; }}
QLabel#radioName {{ font-size: 15px; font-weight: 800; color: {TEXT}; }}
QLabel#sideLabel {{ font-size: 12px; font-weight: 700; color: {MUTED}; }}
QPushButton#testButton {{
    padding: 4px 10px; font-size: 13px; color: {TEXT}; border: 1px solid {PANEL_EDGE};
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #3a414b, stop:1 #262b33);
}}
QPushButton#testButton:hover {{ border-color: {ACCENT}; }}
QPushButton#testButton:disabled {{ color: #5d6570; background: #22272e; }}
QPushButton#testButton:checked {{ background: {LED_WAIT}; color: #1b1f25; border-color: #ffd27a; }}
QLabel#bigState {{ font-size: 17px; font-weight: 800; color: {TEXT}; }}
"""


def _hint(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("fieldHelp")
    label.setWordWrap(True)
    return label


def _card(title: str) -> tuple[QGroupBox, QVBoxLayout]:
    box = QGroupBox(title)
    box.setObjectName("panel")
    layout = QVBoxLayout()
    layout.setSpacing(10)
    box.setLayout(layout)
    return box, layout


def _restyle(widget: QWidget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def _side_name(side: int) -> str:
    return "esquerda" if side == 0 else "direita"


def _where(box: ht.BoxConfig) -> str:
    """'2,5 m de voce, 30 graus a esquerda': where a box is on the map."""
    distance = f"{box.distance():.1f}".replace(".", ",")
    angle = box.azimuth()
    if abs(angle) < 4:
        side = tr("bem na frente")
    elif abs(angle) > 176:
        side = tr("bem atras")
    else:
        side = tr("{0:.0f} graus a {1}").format(abs(angle), 'esquerda' if angle < 0 else 'direita')
    return tr("{0} m de voce, {1}").format(distance, side)


# ======================================================== wheel-safe inputs


def _wheel_only_when_focused(cls):
    """Scrolling the page over a list or a slider must not change it: the
    wheel only works after the user clicks the control."""

    class Guarded(cls):
        def __init__(self, *args) -> None:
            super().__init__(*args)
            self.setFocusPolicy(Qt.StrongFocus)

        def wheelEvent(self, event) -> None:  # noqa: N802 - Qt name
            if self.hasFocus():
                super().wheelEvent(event)
            else:
                event.ignore()  # goes up to the page, which scrolls

    Guarded.__name__ = f"Guarded{cls.__name__}"
    return Guarded


ComboBox = _wheel_only_when_focused(QComboBox)
SpinBox = _wheel_only_when_focused(QSpinBox)
DoubleSpinBox = _wheel_only_when_focused(QDoubleSpinBox)
Slider = _wheel_only_when_focused(QSlider)


# ===================================================================== map


class RoomMap(QWidget):
    """Top view of the room. The listener sits in the middle, the screen is
    at the top, every box is a chip the user can drag to its real place."""

    selected = Signal(int)  # box index (radio * 2 + side)
    moved = Signal(int)  # while dragging
    released = Signal(int)  # drag finished

    def __init__(self) -> None:
        super().__init__()
        self.config: ht.TheaterConfig | None = None
        self.selected_box = -1
        self.testing_box: int | None = None
        self.clipping: set[int] = set()  # boxes whose CLIP light is on
        self._drag = -1
        self._span = 4.0  # metres from the centre to the edge of the view
        self.setMinimumSize(320, 340)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)
        self.setCursor(Qt.ArrowCursor)

    def set_config(self, config: ht.TheaterConfig) -> None:
        self.config = config
        self.fit()
        self.update()

    def fit(self) -> None:
        """Zoom so every box is visible (at least 3 m around the listener)."""
        far = 3.0
        if self.config:
            for box in self.config.boxes():
                if box.role != "OFF":
                    far = max(far, abs(box.x) + 1.0, abs(box.y) + 1.0)
        self._span = min(ht.MAX_DISTANCE_M, far)

    # ---- geometry ----

    def _scale(self) -> float:
        return (min(self.width(), self.height()) - 30) / (2 * self._span)

    def _to_screen(self, x: float, y: float) -> QPointF:
        s = self._scale()
        return QPointF(self.width() / 2 + x * s, self.height() / 2 - y * s)

    def _to_room(self, point: QPointF) -> tuple[float, float]:
        s = self._scale()
        return ((point.x() - self.width() / 2) / s, (self.height() / 2 - point.y()) / s)

    def _visible_boxes(self) -> list[tuple[int, ht.BoxConfig]]:
        if not self.config:
            return []
        out = []
        for index, box in enumerate(self.config.boxes()):
            radio = self.config.radios[index // 2]
            if radio.enabled and box.role != "OFF":
                out.append((index, box))
        return out

    def _hit(self, point: QPointF) -> int:
        best, best_d = -1, 30.0
        for index, box in self._visible_boxes():
            p = self._to_screen(box.x, box.y)
            d = math.hypot(p.x() - point.x(), p.y() - point.y())
            if d < best_d:
                best, best_d = index, d
        return best

    # ---- drawing ----

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt name
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(0, 0, self.width(), self.height())
        painter.setPen(QPen(QColor(PANEL_EDGE), 1))
        painter.setBrush(QColor("#0d1116"))
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 12, 12)

        centre = self._to_screen(0, 0)
        s = self._scale()
        # Distance rings every metre, labelled.
        small = QFont(self.font())
        small.setPointSizeF(8)
        painter.setFont(small)
        for metres in range(1, int(self._span) + 1):
            painter.setPen(QPen(QColor("#1f2731"), 1, Qt.DashLine))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(centre, metres * s, metres * s)
            painter.setPen(QColor("#3d4855"))
            painter.drawText(QPointF(centre.x() + 4, centre.y() - metres * s + 12), f"{metres} m")

        # The screen / TV at the front.
        tv_w = min(self.width() * 0.4, 3.2 * s)
        tv = QRectF(centre.x() - tv_w / 2, 8, tv_w, 10)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#2a3442"))
        painter.drawRoundedRect(tv, 4, 4)
        painter.setPen(QColor(MUTED))
        painter.drawText(QRectF(tv.left(), tv.bottom() + 1, tv.width(), 16), Qt.AlignCenter, "TV")

        # Thin lines from every box to the listener.
        boxes = self._visible_boxes()
        for index, box in boxes:
            p = self._to_screen(box.x, box.y)
            color = QColor(ROLE_COLORS.get(box.role, ACCENT))
            color.setAlpha(70 if index != self.selected_box else 160)
            painter.setPen(QPen(color, 1.4))
            painter.drawLine(centre, p)

        # The listener.
        painter.setPen(QPen(QColor("#c7ccd3"), 2))
        painter.setBrush(QColor("#2a3039"))
        painter.drawEllipse(centre, 13, 13)
        painter.setBrush(QColor("#c7ccd3"))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPointF(centre.x(), centre.y() - 3), 4.5, 4.5)
        path = QPainterPath()
        path.moveTo(centre.x() - 7, centre.y() + 8)
        path.quadTo(centre.x(), centre.y() - 1, centre.x() + 7, centre.y() + 8)
        painter.drawPath(path)
        painter.setPen(QColor(MUTED))
        painter.drawText(QRectF(centre.x() - 40, centre.y() + 15, 80, 16), Qt.AlignCenter, tr("VOCE"))

        # The boxes.
        label_font = QFont(self.font())
        label_font.setPointSizeF(8.5)
        label_font.setBold(True)
        painter.setFont(label_font)
        for index, box in sorted(boxes, key=lambda item: item[0] == self.selected_box):
            self._draw_box(painter, index, box)
        painter.end()

    def _draw_box(self, painter: QPainter, index: int, box: ht.BoxConfig) -> None:
        p = self._to_screen(box.x, box.y)
        role = ht.ROLE_BY_KEY[box.role]
        color = QColor(ROLE_COLORS.get(box.role, ACCENT))
        if box.mute:
            color = QColor(LED_OFF)
        w, h = 64, 32
        rect = QRectF(p.x() - w / 2, p.y() - h / 2, w, h)
        if self.testing_box == index:
            glow = QColor(LED_WAIT)
            glow.setAlpha(90)
            painter.setPen(Qt.NoPen)
            painter.setBrush(glow)
            painter.drawRoundedRect(rect.adjusted(-7, -7, 7, 7), 12, 12)
        if index in self.clipping:
            painter.setPen(QPen(QColor("#ff4d4d"), 3))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(rect.adjusted(-4, -4, 4, 4), 10, 10)
        fill = QColor(color)
        fill.setAlpha(60)
        selected = index == self.selected_box
        painter.setPen(QPen(QColor("white") if selected else color, 2.4 if selected else 1.6))
        painter.setBrush(QBrush(fill))
        painter.drawRoundedRect(rect, 8, 8)
        painter.setPen(QColor(TEXT))
        painter.drawText(QRectF(rect.left(), rect.top() + 2, w, 16), Qt.AlignCenter, role.short)
        painter.setPen(QColor("#c7ccd3"))
        side = "E" if index % 2 == 0 else "D"
        tag = f"R{index // 2 + 1} {side}" + ("  MUDO" if box.mute else "")
        painter.drawText(QRectF(rect.left(), rect.top() + 16, w, 15), Qt.AlignCenter, tag)

    # ---- mouse ----

    def mousePressEvent(self, event) -> None:  # noqa: N802
        index = self._hit(event.position())
        if index >= 0:
            self._drag = index
            self.selected_box = index
            self.setCursor(Qt.ClosedHandCursor)
            self.selected.emit(index)
            self.update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag < 0 or not self.config:
            self.setCursor(Qt.OpenHandCursor if self._hit(event.position()) >= 0 else Qt.ArrowCursor)
            return
        x, y = self._to_room(event.position())
        limit = self._span - 0.2
        box = self.config.boxes()[self._drag]
        box.x = round(min(limit, max(-limit, x)) * 20) / 20  # 5 cm steps
        box.y = round(min(limit, max(-limit, y)) * 20) / 20
        self.moved.emit(self._drag)
        self.update()

    def mouseReleaseEvent(self, _event) -> None:  # noqa: N802
        if self._drag >= 0:
            index, self._drag = self._drag, -1
            self.setCursor(Qt.OpenHandCursor)
            self.fit()
            self.update()
            self.released.emit(index)


# ============================================================ level meter

METER_FLOOR_DB = -48.0
METER_TOP_DB = 3.0
METER_FALL_DB = 1.5  # per tick (50 ms): about 30 dB per second
METER_HOLD_TICKS = 30  # the peak mark stays 1.5 s


def _to_db(peak: float) -> float:
    return 20 * math.log10(peak) if peak > 1e-6 else -120.0


class LevelMeter(QWidget):
    """Peak meter of one box: the bar, the highest peak since the last reset
    and a CLIP light that stays on until the user clicks the meter."""

    reset = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.level_db = -120.0
        self.hold_db = -120.0
        self.max_db = -120.0
        self.clipped = False
        self._hold_ticks = 0
        self._clip_base: int | None = None  # engine clip count at the last reset
        self.setFixedHeight(18)
        self.setMinimumWidth(120)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(
            tr("Pico desta caixa. Se acender CLIP, o som passou do maximo e distorce: "
               "abaixe o Volume da caixa no passo 4. Clique para zerar.")
        )

    def feed(self, peak: float, clips: int) -> None:
        """One tick of the screen timer with the engine's numbers."""
        db = _to_db(peak)
        self.level_db = max(db, self.level_db - METER_FALL_DB)
        if db >= self.hold_db:
            self.hold_db, self._hold_ticks = db, METER_HOLD_TICKS
        elif self._hold_ticks > 0:
            self._hold_ticks -= 1
        else:
            self.hold_db -= METER_FALL_DB
        self.max_db = max(self.max_db, db)
        if self._clip_base is None or clips < self._clip_base:
            self._clip_base = clips  # first tick, or the engine started again
        if clips > self._clip_base:
            self.clipped = True
        self.update()

    def idle(self) -> None:
        """The engine stopped: the bar drops, the max and CLIP stay to read."""
        self.level_db = self.hold_db = -120.0
        self._clip_base = None
        self.update()

    def clear(self) -> None:
        self.max_db = -120.0
        self.clipped = False
        self._clip_base = None
        self.update()

    def mousePressEvent(self, _event) -> None:  # noqa: N802
        self.clear()
        self.reset.emit()

    def _x(self, db: float, left: float, width: float) -> float:
        span = METER_TOP_DB - METER_FLOOR_DB
        return left + width * (min(METER_TOP_DB, max(METER_FLOOR_DB, db)) - METER_FLOOR_DB) / span

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        h = self.height()
        lamp_w, text_w = 38, 54
        bar = QRectF(0.5, 3.5, max(10.0, self.width() - lamp_w - text_w - 8), h - 7)
        painter.setPen(QPen(QColor(PANEL_EDGE), 1))
        painter.setBrush(QColor("#0d1116"))
        painter.drawRoundedRect(bar, 3, 3)
        inner = bar.adjusted(1.5, 1.5, -1.5, -1.5)
        level = self._x(self.level_db, inner.left(), inner.width())
        if level > inner.left():
            zones = ((-12.0, "#43c97a"), (0.0, LED_WAIT), (METER_TOP_DB, "#ff4d4d"))
            start = METER_FLOOR_DB
            painter.setPen(Qt.NoPen)
            for end, color in zones:
                x0 = self._x(start, inner.left(), inner.width())
                x1 = min(level, self._x(end, inner.left(), inner.width()))
                if x1 > x0:
                    painter.setBrush(QColor(color))
                    painter.drawRect(QRectF(x0, inner.top(), x1 - x0, inner.height()))
                start = end
        # 0 dB line: past it the box clips.
        zero = self._x(0.0, inner.left(), inner.width())
        painter.setPen(QPen(QColor("#c7ccd3"), 1))
        painter.drawLine(QPointF(zero, bar.top()), QPointF(zero, bar.bottom()))
        if self.hold_db > METER_FLOOR_DB:
            mark = self._x(self.hold_db, inner.left(), inner.width())
            painter.setPen(QPen(QColor("#ff4d4d" if self.hold_db > 0 else TEXT), 2))
            painter.drawLine(QPointF(mark, inner.top()), QPointF(mark, inner.bottom()))

        small = QFont(self.font())
        small.setPointSizeF(8)
        painter.setFont(small)
        text = QRectF(bar.right() + 4, 0, text_w, h)
        if self.max_db > -100:
            value = f"{self.max_db:+.1f} dB".replace(".", ",")
            painter.setPen(QColor("#ff4d4d" if self.max_db > 0 else MUTED))
        else:
            value = "-- dB"
            painter.setPen(QColor(MUTED))
        painter.drawText(text, Qt.AlignVCenter | Qt.AlignRight, value)

        lamp = QRectF(self.width() - lamp_w + 0.5, 1.5, lamp_w - 1, h - 3)
        painter.setPen(QPen(QColor("#ff8080" if self.clipped else PANEL_EDGE), 1))
        painter.setBrush(QColor("#d92b2b" if self.clipped else "#22272e"))
        painter.drawRoundedRect(lamp, 4, 4)
        bold = QFont(small)
        bold.setBold(True)
        painter.setFont(bold)
        painter.setPen(QColor("white" if self.clipped else "#5d6570"))
        painter.drawText(lamp, Qt.AlignCenter, "CLIP")
        painter.end()


# ============================================================= mode cards


class ModeCard(QFrame):
    clicked = Signal(str)

    def __init__(self, key: str, title: str, text: str) -> None:
        super().__init__()
        self.key = key
        self.setObjectName("modeCard")
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumWidth(150)
        layout = QVBoxLayout()
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(3)
        heading = QLabel(title)
        heading.setObjectName("modeTitle")
        badge = QLabel(MODE_RADIOS.get(key, ""))
        badge.setObjectName("modeBadge")
        body = QLabel(text)
        body.setObjectName("modeText")
        body.setWordWrap(True)
        layout.addWidget(heading)
        layout.addWidget(badge)
        layout.addWidget(body, 1)
        self.setLayout(layout)

    def set_selected(self, on: bool) -> None:
        self.setProperty("selected", "true" if on else "false")
        _restyle(self)

    def mousePressEvent(self, _event) -> None:  # noqa: N802
        self.clicked.emit(self.key)


# ============================================================ radio rows


class RadioRow(QFrame):
    """One stereo: on/off, what its left and right boxes do, test buttons."""

    changed = Signal()
    role_changed = Signal(int)  # box index
    test_clicked = Signal(int, bool)  # box index, on
    focus_box = Signal(int)
    remove_clicked = Signal(int)  # radio index
    display_changed = Signal()

    def __init__(self, index: int, radio: ht.RadioConfig) -> None:
        super().__init__()
        self.index = index
        self.radio = radio
        self.is_philips = _is_philips_name(radio.name)
        self.setObjectName("radioRow")
        self.enabled_box = QCheckBox()
        self.enabled_box.setChecked(radio.enabled)
        self.enabled_box.setToolTip(tr("Usar este radio"))
        self.name_label = QLabel(tr("Radio {0}  ·  {1}").format(index + 1, radio.name))
        self.name_label.setObjectName("radioName")
        self.name_label.setToolTip(radio.name)
        # Long names (a PC output plus its connector) are cut, never wrapped:
        # wrapping breaks the row height in the scrolling page.
        self.name_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.name_label.setMinimumWidth(80)
        self.state_label = QLabel()
        self.state_label.setObjectName("fieldHelp")
        self.remove_button = QPushButton(tr("Remover"))
        self.remove_button.setObjectName("testButton")
        self.remove_button.setToolTip(tr("Tira este radio da lista"))
        self.remove_button.clicked.connect(lambda: self.remove_clicked.emit(self.index))
        self.remove_button.hide()
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(self.enabled_box)
        top.addWidget(self.name_label, 1)
        top.addWidget(self.state_label)
        top.addWidget(self.remove_button)

        self.combos: list[QComboBox] = []
        self.tests: list[QPushButton] = []
        self.meters: list[LevelMeter] = []
        sides = QHBoxLayout()
        sides.setSpacing(14)
        for side, box in enumerate(radio.boxes()):
            column = QVBoxLayout()
            column.setSpacing(3)
            caption = QLabel(tr("Caixa {0}").format(_side_name(side)))
            caption.setObjectName("sideLabel")
            combo = ComboBox()
            for role in ht.ROLES:
                combo.addItem(role.label, role.key)
            combo.setCurrentIndex(max(0, combo.findData(box.role)))
            combo.currentIndexChanged.connect(lambda _i, s=side: self._on_role(s))
            test = QPushButton(tr("Testar"))
            test.setObjectName("testButton")
            test.setCheckable(True)
            test.setToolTip(tr("Toca um chiado so nessa caixa"))
            test.toggled.connect(lambda on, s=side: self.test_clicked.emit(self.index * 2 + s, on))
            line = QHBoxLayout()
            line.setSpacing(6)
            line.addWidget(combo, 1)
            line.addWidget(test)
            meter = LevelMeter()
            column.addWidget(caption)
            column.addLayout(line)
            column.addWidget(meter)
            sides.addLayout(column, 1)
            self.combos.append(combo)
            self.tests.append(test)
            self.meters.append(meter)

        display_caption = QLabel(tr("Visor"))
        display_caption.setObjectName("sideLabel")
        self.display_edit = QLineEdit(radio.display)
        self.display_edit.setMaxLength(ht.DISPLAY_MAX_CHARS)
        self.display_edit.setPlaceholderText(tr("Em branco mostra a musica"))
        self.display_edit.setToolTip(
            tr("Texto que aparece na tela deste radio com o Surround Link ligado. "
            "Se nao couber, ele vai rolando.")
        )
        self.display_edit.textChanged.connect(self._on_display)
        display_line = QHBoxLayout()
        display_line.setSpacing(8)
        display_line.addWidget(display_caption)
        display_line.addWidget(self.display_edit, 1)

        layout = QVBoxLayout()
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        layout.addLayout(top)
        layout.addLayout(sides)
        if self.is_philips:  # only a Philips has a display the app can write to
            layout.addLayout(display_line)
        else:
            display_caption.hide()
            self.display_edit.hide()
        self.setLayout(layout)
        self.enabled_box.toggled.connect(self._on_enabled)
        self._sync_enabled()

    def mousePressEvent(self, _event) -> None:  # noqa: N802
        self.focus_box.emit(self.index * 2)

    def _on_role(self, side: int) -> None:
        box = self.radio.boxes()[side]
        box.role = self.combos[side].currentData()
        if box.role != "OFF":
            box.x, box.y = ht.default_position(box.role)
        self.role_changed.emit(self.index * 2 + side)

    def _on_display(self, text: str) -> None:
        self.radio.display = text.strip()
        self.display_changed.emit()

    def set_display(self, text: str) -> None:
        self.display_edit.setText(text)  # emits display_changed

    def _on_enabled(self, on: bool) -> None:
        self.radio.enabled = on
        self._sync_enabled()
        self.changed.emit()

    def _sync_enabled(self) -> None:
        for widget in (*self.combos, *self.tests):
            widget.setEnabled(self.radio.enabled)

    def refresh_roles(self) -> None:
        for side, box in enumerate(self.radio.boxes()):
            combo = self.combos[side]
            combo.blockSignals(True)
            combo.setCurrentIndex(max(0, combo.findData(box.role)))
            combo.blockSignals(False)

    def set_selected(self, on: bool) -> None:
        self.setProperty("selected", "true" if on else "false")
        _restyle(self)

    def set_state(self, text: str, color: str, present: bool = True) -> None:
        self.state_label.setText(f"<span style='color:{color}'>●</span> {text}")
        # Other outputs were added by hand: they can always be taken out.
        self.remove_button.setVisible(not present or not self.is_philips)

    def set_testable(self, on: bool) -> None:
        for test in self.tests:
            test.setEnabled(on and self.radio.enabled)
            if not on:
                test.blockSignals(True)
                test.setChecked(False)
                test.blockSignals(False)


# ================================================================== panel


class SurroundLinkPanel(QWidget):
    """The whole Surround Link tab."""

    message = Signal(str)
    active_changed = Signal(bool)  # playing or not (the app moves the volume keys)
    displays_changed = Signal()  # text for the stereos' displays
    _install_step = Signal(str)
    _install_done = Signal(bool, str)
    _engine_log = Signal(str)

    def __init__(self, settings) -> None:
        super().__init__()
        self.settings = settings
        self.config = ht.TheaterConfig.from_json(str(settings.value(SETTINGS_KEY, "") or ""))
        self._engine = None
        self._outputs: list = []
        self._rows: list[RadioRow] = []
        self._loading = False
        self._testing: int | None = None
        self._active = False
        self._listed = False  # outputs are listed when the tab shows
        self._output_check = 0
        self._output_moved = False
        self._installing = False
        self._surround_failed = False  # setting the cable to 7.1 by itself did not work
        self.setStyleSheet(LOCAL_STYLE)
        self._engine_log.connect(self._on_engine_log)
        self._install_step.connect(self._on_install_step)
        self._install_done.connect(self._on_install_done)

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(200)
        self._save_timer.timeout.connect(self._apply)
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(500)
        self._status_timer.timeout.connect(self._poll_status)
        self._meter_timer = QTimer(self)
        self._meter_timer.setInterval(50)
        self._meter_timer.timeout.connect(self._poll_levels)

        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(self._build_power())
        layout.addWidget(self._build_source())
        layout.addWidget(self._build_modes())
        layout.addWidget(self._build_radios())
        layout.addWidget(self._build_room())
        layout.addWidget(self._build_bass())
        self.setLayout(layout)

        self._restore_leftover_default()
        self._rebuild_rows()
        self._sync_modes()
        self.room.set_config(self.config)
        self._load_options()
        self._select_box(self._first_visible_box())
        self._sync_power()
        if str(settings.value(AUTOSTART_KEY, "0")) == "1" and self._can_start():
            QTimer.singleShot(2500, self.start)

    @property
    def active(self) -> bool:
        return self._engine is not None and self._engine.running

    # ------------------------------------------------------------ building

    def _build_power(self) -> QWidget:
        box, layout = _card(tr("Ligar"))
        self.power_button = QPushButton(tr("Ligar Surround Link"))
        self.power_button.setObjectName("bigButton")
        self.power_button.setMinimumHeight(48)
        self.power_button.clicked.connect(self.toggle)
        self.state_label = QLabel(tr("Desligado"))
        self.state_label.setObjectName("bigState")
        self.detail_label = _hint("")
        text = QVBoxLayout()
        text.setSpacing(2)
        text.addWidget(self.state_label)
        text.addWidget(self.detail_label)
        row = QHBoxLayout()
        row.setSpacing(16)
        row.addWidget(self.power_button)
        row.addLayout(text, 1)
        layout.addLayout(row)
        self.autostart_box = QCheckBox(tr("Ligar junto com o app"))
        self.autostart_box.setChecked(str(self.settings.value(AUTOSTART_KEY, "0")) == "1")
        self.autostart_box.toggled.connect(
            lambda on: self.settings.setValue(AUTOSTART_KEY, "1" if on else "0")
        )
        layout.addWidget(self.autostart_box)
        return box

    def _build_source(self) -> QWidget:
        box, layout = _card(tr("1. Placa de som virtual"))
        layout.addWidget(_hint(
            tr("O som do PC vai para uma placa de som virtual, o VB-CABLE, e dela o app manda "
            "cada canal para o radio certo.")
        ))
        self.cable_title = QLabel()
        self.cable_title.setObjectName("bigState")
        self.cable_state = _hint("")
        self.cable_button = QPushButton()
        self.cable_button.setObjectName("secondaryButton")
        self.cable_button.clicked.connect(self._on_cable_button)
        self.sound_button = QPushButton(tr("Abrir configuracao de som"))
        self.sound_button.setObjectName("secondaryButton")
        self.sound_button.clicked.connect(self._open_sound_settings)
        rescan = QPushButton(tr("Procurar de novo"))
        rescan.setObjectName("secondaryButton")
        rescan.clicked.connect(self.refresh_devices)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addWidget(self.cable_button)
        buttons.addWidget(self.sound_button)
        buttons.addWidget(rescan)
        buttons.addStretch(1)
        layout.addWidget(self.cable_title)
        layout.addWidget(self.cable_state)
        layout.addLayout(buttons)

        self.other_source_box = QCheckBox(tr("Usar outra fonte de som"))
        self.other_source_box.setChecked(str(self.settings.value(OTHER_SOURCE_KEY, "0")) == "1")
        self.other_source_box.toggled.connect(self._on_other_source)
        self.source_combo = ComboBox()
        self.source_combo.currentIndexChanged.connect(self._on_source)
        self.source_state = QLabel()
        self.source_state.setObjectName("fieldHelp")
        self.source_state.setWordWrap(True)
        layout.addWidget(self.other_source_box)
        layout.addWidget(self.source_combo)
        layout.addWidget(self.source_state)
        layout.addWidget(_hint(
            tr("O VB-CABLE e da VB-Audio (www.vb-cable.com). E donationware: e de graca, "
            "e quem quiser pode doar para eles.")
        ))
        return box

    def _build_modes(self) -> QWidget:
        box, layout = _card(tr("2. Modo"))
        grid = QGridLayout()
        grid.setSpacing(10)
        self.mode_cards: dict[str, ModeCard] = {}
        for i, (key, title, text) in enumerate(ht.MODES):
            card = ModeCard(key, title, text)
            card.clicked.connect(self._on_mode)
            grid.addWidget(card, i // 3, i % 3)
            self.mode_cards[key] = card
        layout.addLayout(grid)
        self.mode_hint = _hint("")
        layout.addWidget(self.mode_hint)
        return box

    def _build_radios(self) -> QWidget:
        box, layout = _card(tr("3. Radios"))
        layout.addWidget(_hint(
            tr("Cada radio tem duas caixas. Escolha o que cada uma faz. Se mudar alguma, "
            "o modo passa para Personalizado. No campo Visor vai o que aparece na tela "
            "do radio, tipo L R ou SUBWOOFER.")
        ))
        layout.addWidget(_hint(
            tr("A barra embaixo de cada caixa mostra o pico do som dela. O numero e o maior pico "
            "desde que zerou. Se acender CLIP, a caixa passou do maximo e distorce: abaixe o "
            "Volume da caixa no passo 4. Clique na barra para zerar.")
        ))
        clear_line = QHBoxLayout()
        self.clear_meters_button = QPushButton(tr("Zerar picos"))
        self.clear_meters_button.setObjectName("secondaryButton")
        self.clear_meters_button.setToolTip(tr("Apaga o maior pico e o CLIP de todas as caixas"))
        self.clear_meters_button.clicked.connect(self._clear_meters)
        clear_line.addWidget(self.clear_meters_button)
        clear_line.addStretch(1)
        layout.addLayout(clear_line)
        self.radio_list = QVBoxLayout()
        self.radio_list.setSpacing(8)
        layout.addLayout(self.radio_list)
        self.no_radio_label = _hint(
            tr("Nenhum radio encontrado. Ligue os radios no USB, coloque em PC LINK "
            "e clique em Procurar de novo.")
        )
        layout.addWidget(self.no_radio_label)
        self.fill_display_button = QPushButton(tr("Escrever a funcao no visor de cada um"))
        self.fill_display_button.setObjectName("secondaryButton")
        self.fill_display_button.setToolTip(
            tr("Escreve no Visor de cada radio o que ele esta tocando, tipo FRENTE ou SUBWOOFER")
        )
        self.fill_display_button.clicked.connect(self._fill_displays)
        fill_line = QHBoxLayout()
        fill_line.addWidget(self.fill_display_button)
        fill_line.addStretch(1)
        layout.addLayout(fill_line)
        self.add_other_button = QPushButton(tr("Adicionar radio nao Philips"))
        self.add_other_button.setObjectName("secondaryButton")
        self.add_other_button.setToolTip(
            tr("Som ligado no P2 do PC, no teclado ou numa placa de som USB")
        )
        self.add_other_button.clicked.connect(self._show_other_outputs)
        other_line = QHBoxLayout()
        other_line.addWidget(self.add_other_button)
        other_line.addStretch(1)
        layout.addLayout(other_line)
        layout.addWidget(_hint(
            tr("Serve para som ligado no P2 da frente ou de tras do PC, no teclado ou numa placa USB. "
            "Se a saida estiver em 5.1 ou 7.1, cada conector vira um radio. "
            "Bluetooth fica atrasado e nao da certo.")
        ))
        return box

    def _build_room(self) -> QWidget:
        box, layout = _card(tr("4. Posicao das caixas"))
        layout.addWidget(_hint(
            tr("Arraste as caixas para onde elas estao na sala. Voce fica no meio e a TV em cima. "
            "Com isso o app acerta o atraso e o volume de cada uma.")
        ))
        self.room = RoomMap()
        self.room.selected.connect(self._select_box)
        self.room.moved.connect(self._on_box_moving)
        self.room.released.connect(self._on_box_released)

        editor = QVBoxLayout()
        editor.setSpacing(8)
        self.box_title = QLabel(tr("Nenhuma caixa"))
        self.box_title.setObjectName("fieldLabel")
        self.box_title.setWordWrap(True)
        self.box_where = _hint("")
        trim_label = QLabel(tr("Volume da caixa"))
        trim_label.setObjectName("fieldLabel")
        self.trim_slider = Slider(Qt.Horizontal)
        self.trim_slider.setRange(-40, 20)  # 0.5 dB steps: -20..+10 dB
        self.trim_value = QLabel("0,0 dB")
        self.trim_value.setObjectName("fieldHelp")
        self.trim_value.setMinimumWidth(56)
        trim_row = QHBoxLayout()
        trim_row.addWidget(self.trim_slider, 1)
        trim_row.addWidget(self.trim_value)
        self.mute_box = QCheckBox(tr("Mudo"))
        self.invert_box = QCheckBox(tr("Inverter fase"))
        self.invert_box.setToolTip(tr("Experimente se o grave ficar fraco com essa caixa tocando junto das outras"))
        self.box_test = QPushButton(tr("Testar essa caixa"))
        self.box_test.setObjectName("testButton")
        self.box_test.setCheckable(True)
        suggest = QPushButton(tr("Escolher pela posicao"))
        suggest.setObjectName("secondaryButton")
        suggest.setToolTip(tr("Escolhe o que cada caixa faz pelo lugar dela no mapa"))
        suggest.clicked.connect(self._suggest_roles)
        editor.addWidget(self.box_title)
        editor.addWidget(self.box_where)
        editor.addWidget(trim_label)
        editor.addLayout(trim_row)
        editor.addWidget(self.mute_box)
        editor.addWidget(self.invert_box)
        editor.addWidget(self.box_test)
        editor.addStretch(1)
        editor.addWidget(suggest)
        editor_holder = QWidget()
        editor_holder.setLayout(editor)
        editor_holder.setFixedWidth(250)

        self.trim_slider.valueChanged.connect(self._on_trim)
        self.mute_box.toggled.connect(self._on_mute)
        self.invert_box.toggled.connect(self._on_invert)
        self.box_test.toggled.connect(lambda on: self._test(self.room.selected_box, on))

        row = QHBoxLayout()
        row.setSpacing(14)
        row.addWidget(self.room, 1)
        row.addWidget(editor_holder)
        layout.addLayout(row)
        self.room.setMinimumHeight(440)
        return box

    def _build_bass(self) -> QWidget:
        box, layout = _card(tr("5. Graves e ajustes"))
        self.bass_box = QCheckBox(tr("Mandar os graves para o subwoofer"))
        self.full_range_box = QCheckBox(tr("Grave em todas as caixas"))
        self.crossover_spin = SpinBox()
        self.crossover_spin.setRange(40, 250)
        self.crossover_spin.setSingleStep(10)
        self.crossover_spin.setSuffix(" Hz")
        self.lfe_spin = DoubleSpinBox()
        self.lfe_spin.setRange(-20.0, 10.0)
        self.lfe_spin.setSingleStep(1.0)
        self.lfe_spin.setDecimals(1)
        self.lfe_spin.setSuffix(" dB")
        self.upmix_box = QCheckBox(tr("Espalhar o som estereo pelas caixas"))
        self.distance_box = QCheckBox(tr("Acertar atraso e volume pela distancia"))

        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(6)
        a = QLabel(tr("Corte do subwoofer"))
        a.setObjectName("fieldLabel")
        b = QLabel(tr("Volume do LFE"))
        b.setObjectName("fieldLabel")
        grid.addWidget(a, 0, 0)
        grid.addWidget(b, 0, 1)
        grid.addWidget(self.crossover_spin, 1, 0)
        grid.addWidget(self.lfe_spin, 1, 1)
        grid.addWidget(_hint(tr("O sub toca ate essa frequencia. 120 Hz e o padrao.")), 2, 0)
        grid.addWidget(_hint(tr("O canal das explosoes nos filmes. 0 dB e o normal.")), 2, 1)
        layout.addWidget(self.bass_box)
        layout.addLayout(grid)
        layout.addWidget(self.full_range_box)
        layout.addWidget(_hint(
            tr("Ligado, as caixas tocam o grave delas e o sub reforca. "
            "Desligado, o grave abaixo do corte fica so no sub.")
        ))
        layout.addWidget(self.upmix_box)
        layout.addWidget(_hint(
            tr("Musica e video em estereo tocam tambem no centro e no surround. "
            "Desligado, ficam so na frente.")
        ))
        layout.addWidget(self.distance_box)

        for widget in (self.bass_box, self.full_range_box, self.upmix_box, self.distance_box):
            widget.toggled.connect(self._on_options)
        self.crossover_spin.valueChanged.connect(self._on_options)
        self.lfe_spin.valueChanged.connect(self._on_options)
        return box

    # ------------------------------------------------------------ devices

    def showEvent(self, event) -> None:  # noqa: N802 - Qt name
        # Every time the tab opens: a stereo plugged in meanwhile shows up.
        super().showEvent(event)
        self.refresh_devices()

    def refresh_devices(self) -> None:
        self._listed = True
        try:
            import wasapi

            self._outputs = wasapi.list_outputs()
        except Exception as exc:  # noqa: BLE001
            self._outputs = []
            self.message.emit(tr("Surround Link: nao consegui ler as saidas de som ({0}).").format(exc))
        self._fill_sources()
        self._merge_radios()
        self._rebuild_rows()
        self._sync_modes()
        self.room.set_config(self.config)
        self._select_box(self._first_visible_box())

    def _cable(self):
        """The VB-CABLE output, if it is installed."""
        cables = [e for e in self._outputs if e.is_virtual_cable]
        cables.sort(key=lambda e: e.name.lower() != "cable input (vb-audio virtual cable)")
        return cables[0] if cables else None

    def _fill_sources(self) -> None:
        self._loading = True
        if self.settings.value(OTHER_SOURCE_KEY) is None:
            # Up to 0.7.2 any output could be the source: keep that choice.
            chosen = self._source_endpoint()
            if chosen is not None and not chosen.is_virtual_cable:
                self.other_source_box.blockSignals(True)
                self.other_source_box.setChecked(True)
                self.other_source_box.blockSignals(False)
                self.settings.setValue(OTHER_SOURCE_KEY, "1")
        manual = self.other_source_box.isChecked()
        cable = self._cable()
        if not manual:
            # The cable is the source, always: nothing to choose.
            wanted = cable.id if cable is not None else ""
            if wanted != self.config.source_id:
                self.config.source_id = wanted
                self._changed()
        self.source_combo.clear()
        choices = [e for e in self._outputs if not e.is_philips]
        choices.sort(key=lambda e: (not e.is_virtual_cable, e.name.lower()))
        for endpoint in choices:
            layout = ht.describe_source(endpoint.channel_mask, endpoint.channels)
            self.source_combo.addItem(f"{endpoint.name}  ({layout})", endpoint.id)
        self.source_combo.setCurrentIndex(self.source_combo.findData(self.config.source_id))
        self.source_combo.setVisible(manual)
        self.source_state.setVisible(manual)
        self._loading = False
        self._sync_source_state()

    def _on_other_source(self, on: bool) -> None:
        self.settings.setValue(OTHER_SOURCE_KEY, "1" if on else "0")
        was_on = self.active
        if was_on:
            self.stop()
        self._fill_sources()
        if was_on and self.config.source_id:
            self.start()

    def _source_endpoint(self):
        for endpoint in self._outputs:
            if endpoint.id == self.config.source_id:
                return endpoint
        return None

    def _sync_source_state(self) -> None:
        self._sync_cable_card()
        endpoint = self._source_endpoint()
        if endpoint is None:
            self.source_state.setText(tr("Escolha de onde vem o som.") if self._listed else "")
            return
        layout = ht.describe_source(endpoint.channel_mask, endpoint.channels)
        parts = [tr("Recebendo em <b>{0}</b>, {1} Hz.").format(layout, endpoint.rate)]
        if not endpoint.is_virtual_cable:
            parts.append(tr("O som tambem continua tocando nessa saida."))
        self.source_state.setText(" ".join(parts))

    def _sync_cable_card(self) -> None:
        cable = self._cable()
        self.sound_button.hide()
        if self._installing:
            self.cable_title.setText(tr("Instalando o VB-CABLE..."))
            self.cable_button.setText(tr("Instalando..."))
            self.cable_button.setEnabled(False)
            self.cable_button.show()
            return
        self.cable_button.setEnabled(True)
        if cable is None:
            if not self._listed:
                self.cable_title.setText("")
                self.cable_state.setText("")
                self.cable_button.hide()
                return
            self.cable_title.setText(tr("Falta instalar o VB-CABLE"))
            self.cable_state.setText(
                tr("O app baixa do site da VB-Audio e instala. O Windows vai pedir sua "
                "permissao. Se depois ele nao aparecer aqui, reinicie o PC.")
            )
            self.cable_button.setText(tr("Instalar VB-CABLE"))
            self.cable_button.show()
            return
        # The cable is only the way in. In 7.1 it carries stereo, 5.1 and 7.1;
        # how the stereos play is the mode in step 2.
        if cable.channels >= 8 or not self._surround_failed:
            self.cable_title.setText(tr("VB-CABLE pronto"))
            self.cable_state.setText(
                tr("Ele recebe o som do PC, seja estereo, 5.1 ou 7.1. Como os radios tocam "
                "e voce que escolhe no passo 2.")
            )
            self.cable_button.hide()
            return
        layout = ht.describe_source(cable.channel_mask, cable.channels)
        self.cable_title.setText(tr("VB-CABLE em {0}").format(layout))
        self.cable_state.setText(
            tr("Musica funciona assim, mas filme e jogo chegam sem surround. Nao consegui ajustar "
            "sozinho: abra a configuracao de som, clique em CABLE Input, depois em Configurar, "
            "e escolha 7.1 Surround.")
        )
        self.sound_button.show()
        self.cable_button.setText(tr("Tentar de novo"))
        self.cable_button.show()

    def _on_cable_button(self) -> None:
        if self._installing:
            return
        cable = self._cable()
        if cable is None:
            self._install_cable()
        else:
            self._set_cable_7_1(cable.id)

    def _set_cable_7_1(self, endpoint_id: str) -> None:
        was_on = self.active
        if was_on:
            self.stop()
        self._make_cable_7_1(endpoint_id)
        if was_on:
            self.start()

    def _make_cable_7_1(self, endpoint_id: str) -> None:
        """Put the cable in 7.1, the widest it takes, so nothing is lost on the way in."""
        import wasapi

        import time

        try:
            wasapi.set_surround_7_1(endpoint_id)
        except Exception as exc:  # noqa: BLE001
            self.message.emit(tr("Surround Link: nao consegui deixar o VB-CABLE em 7.1 ({0}).").format(exc))
        for attempt in range(4):  # Windows may take a moment to show the new format
            if attempt:
                time.sleep(0.15)
            self.refresh_devices()
            cable = self._cable()
            if cable is not None and cable.channels >= 8:
                break
        self._surround_failed = cable is None or cable.channels < 8
        if not self._surround_failed:
            self.message.emit(tr("Surround Link: VB-CABLE em 7.1."))
        self._sync_cable_card()

    def _install_cable(self) -> None:
        import threading

        import vbcable
        import wasapi

        self._installing = True
        self._sync_cable_card()
        self.cable_state.setText(tr("Baixando do site da VB-Audio..."))

        def present() -> bool:
            try:
                return any(e.is_virtual_cable for e in wasapi.list_outputs())
            except Exception:  # noqa: BLE001
                return False

        def work() -> None:
            try:
                text = vbcable.install(self._install_step.emit, present)
            except Exception as exc:  # noqa: BLE001
                self._install_done.emit(False, str(exc))
            else:
                self._install_done.emit(True, text)

        threading.Thread(target=work, name="VB-CABLE setup", daemon=True).start()

    def _on_install_step(self, text: str) -> None:
        self.cable_state.setText(text)

    def _on_install_done(self, ok: bool, text: str) -> None:
        self._installing = False
        self.message.emit(tr("Surround Link: {0}").format(text))
        self.refresh_devices()
        cable = self._cable()
        if cable is not None and cable.channels < 8:
            self._set_cable_7_1(cable.id)  # ready for films straight away
        if not ok or cable is None:
            self._sync_cable_card()
            self.cable_state.setText(text)

    def _merge_radios(self) -> None:
        """Keep known stereos (even unplugged), add new ones up to 10."""
        targets = [e for e in self._outputs if e.is_philips]
        present = {e.id for e in self._outputs}
        known = {radio.endpoint_id for radio in self.config.radios}
        # A stereo plugged into another USB port shows up as a new output:
        # it takes over the place of a Philips that is not here any more.
        missing = [r for r in self.config.radios if r.endpoint_id not in present and _is_philips_name(r.name)]
        added = False
        for endpoint in targets:
            if endpoint.id in known:
                continue
            if endpoint.is_philips and missing:
                radio = missing.pop(0)
                radio.endpoint_id = endpoint.id
                radio.name = self._unique_name(endpoint.name, radio)
                self._changed()
                continue
            if len(self.config.radios) >= ht.MAX_RADIOS:
                continue
            self.config.radios.append(ht.RadioConfig(endpoint.id, self._unique_name(endpoint.name)))
            added = True
        # Forget stereos that are gone AND were never set up.
        before = len(self.config.radios)
        self.config.radios = [
            r for r in self.config.radios
            if r.endpoint_id in present or any(b.role != "OFF" for b in r.boxes())
        ]
        if added or len(self.config.radios) != before:
            self._reapply_mode()
            self._changed()

    def _reapply_mode(self) -> None:
        if self.config.mode != "custom":
            ht.apply_mode(self.config, self.config.mode)
            return
        for radio in self.config.radios:
            if radio.left.role == radio.right.role == "OFF":
                radio.left = ht.BoxConfig("STL", *ht.default_position("FL"))
                radio.right = ht.BoxConfig("STR", *ht.default_position("FR"))

    def _unique_name(self, name: str, own: ht.RadioConfig | None = None) -> str:
        names = {r.name for r in self.config.radios if r is not own}
        if name not in names:
            return name
        n = 2
        while f"{name} ({n})" in names:
            n += 1
        return f"{name} ({n})"

    def _rebuild_rows(self) -> None:
        while self.radio_list.count():
            item = self.radio_list.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._rows = []
        for index, radio in enumerate(self.config.radios):
            row = RadioRow(index, radio)
            row.changed.connect(self._on_radio_enabled)
            row.role_changed.connect(self._on_role_changed)
            row.test_clicked.connect(self._test)
            row.focus_box.connect(self._select_box)
            row.remove_clicked.connect(self._remove_radio)
            row.display_changed.connect(self._on_display_text)
            for meter in row.meters:
                meter.reset.connect(self._sync_clipping)
            self.radio_list.addWidget(row)
            self._rows.append(row)
        self.no_radio_label.setVisible(not self._rows)
        self._sync_clipping()
        self._sync_testable()
        self._update_row_states()

    # ------------------------------------------------------------ events

    def _on_source(self, _index: int) -> None:
        if self._loading:
            return
        was_on = self.active
        if was_on:
            self.stop()  # still with the old source: gives Windows its output back
        self.config.source_id = self.source_combo.currentData() or ""
        # The source can never also be a stereo: it would play into itself.
        if any(r.endpoint_id == self.config.source_id for r in self.config.radios):
            self.config.radios = [r for r in self.config.radios if r.endpoint_id != self.config.source_id]
            self._rebuild_rows()
            self._sync_modes()
            self.room.set_config(self.config)
            self._select_box(self._first_visible_box())
        self._sync_source_state()
        self._changed()
        if was_on:
            self.start()

    # ----- other (not Philips) outputs -----

    def other_output_choices(self) -> list[tuple[str, object, int | None, str]]:
        """(menu text, output, connector, radio name) for every output that can be added."""
        choices = []
        for endpoint in self._outputs:
            if endpoint.is_philips or endpoint.is_virtual_cable or endpoint.id == self.config.source_id:
                continue
            jacks = ht.output_jacks(endpoint.channel_mask, endpoint.channels)
            if not jacks:
                choices.append((endpoint.name, endpoint, None, endpoint.name))
                continue
            for offset, label in jacks:
                choices.append((f"{endpoint.name}: {label}", endpoint, offset, f"{endpoint.name} - {label}"))
        return choices

    def _show_other_outputs(self) -> None:
        self.refresh_devices()  # a cable may have just been plugged in
        menu = QMenu(self)
        taken = {radio.key for radio in self.config.radios}
        choices = self.other_output_choices()
        for text, endpoint, offset, name in choices:
            action = menu.addAction(text)
            if (endpoint.id, offset) in taken:
                action.setText(text + tr("  (ja adicionado)"))
                action.setEnabled(False)
            else:
                action.triggered.connect(
                    lambda _checked=False, e=endpoint, o=offset, n=name: self.add_other_output(e.id, n, o)
                )
        if not choices:
            menu.addAction(tr("Nao achei outra saida de som ligada")).setEnabled(False)
        menu.exec(self.add_other_button.mapToGlobal(self.add_other_button.rect().bottomLeft()))

    def add_other_output(self, endpoint_id: str, name: str, offset: int | None) -> None:
        if len(self.config.radios) >= ht.MAX_RADIOS:
            self.message.emit(tr("Surround Link: cabem no maximo {0} radios.").format(ht.MAX_RADIOS))
            return
        if any(r.key == (endpoint_id, offset) for r in self.config.radios):
            return
        self.config.radios.append(
            ht.RadioConfig(endpoint_id, self._unique_name(name), channel_offset=offset)
        )
        self._reapply_mode()
        self._rebuild_rows()
        self._sync_modes()
        self.room.set_config(self.config)
        self._select_box(2 * (len(self.config.radios) - 1))
        self._changed()
        self.message.emit(tr("Surround Link: {0} adicionado.").format(name))

    def _remove_radio(self, index: int) -> None:
        if not 0 <= index < len(self.config.radios):
            return
        self._test(None, False)
        name = self.config.radios[index].name
        del self.config.radios[index]
        self._reapply_mode()
        self._rebuild_rows()
        self._sync_modes()
        self.room.set_config(self.config)
        self._select_box(self._first_visible_box())
        self._changed()
        self.message.emit(tr("Surround Link: {0} removido da lista.").format(name))

    def _on_mode(self, mode: str) -> None:
        ht.apply_mode(self.config, mode)
        for row in self._rows:
            row.refresh_roles()
        self._sync_modes()
        self.room.set_config(self.config)
        self._select_box(self._first_visible_box())
        self._sync_source_state()
        self._changed()

    def _sync_modes(self) -> None:
        for key, card in self.mode_cards.items():
            card.set_selected(key == self.config.mode)
        count = len([r for r in self.config.radios if r.enabled])
        need = len(ht.PRESETS.get(self.config.mode, ()))
        if not self.config.radios:
            text = tr("Conecte os radios no USB para comecar.")
        elif count == 0:
            text = tr("Marque pelo menos um radio na lista.")
        elif need and count < need:
            text = (tr("Esse modo usa {0} radios e voce tem {1}. O som das caixas que faltam vai para as outras.").format(need, count))
        elif need and count == need + 1:
            text = tr("O radio que sobrou virou subwoofer.")
        elif need and count > need + 1:
            text = (tr("Um radio que sobrou virou subwoofer e o resto ficou desligado. "
                    "No Personalizado voce escolhe o que eles fazem."))
        elif self.config.mode == "custom":
            text = tr("Escolha o que cada caixa faz na lista de radios.")
        else:
            text = ""
        self.mode_hint.setText(text)
        self.mode_hint.setVisible(bool(text))

    def _on_role_changed(self, index: int) -> None:
        self.config.mode = "custom"
        self._sync_modes()
        self.room.fit()
        self.room.update()
        self._select_box(index)
        self._changed()

    def _on_radio_enabled(self) -> None:
        if self.config.mode != "custom":
            # The mode is shared out again among the stereos switched on.
            ht.apply_mode(self.config, self.config.mode)
            for row in self._rows:
                row.refresh_roles()
            self.room.fit()
        self._select_box(self._first_visible_box())
        self._sync_modes()
        self.room.update()
        self._sync_testable()
        self._update_row_states()
        self._changed()

    def _first_visible_box(self) -> int:
        for index, box in enumerate(self.config.boxes()):
            if self.config.radios[index // 2].enabled and box.role != "OFF":
                return index
        return -1

    def _box(self, index: int) -> ht.BoxConfig | None:
        boxes = self.config.boxes()
        return boxes[index] if 0 <= index < len(boxes) else None

    def _select_box(self, index: int) -> None:
        self.room.selected_box = index
        self.room.update()
        for row in self._rows:
            row.set_selected(index >= 0 and row.index == index // 2)
        box = self._box(index)
        for widget in (self.trim_slider, self.mute_box, self.invert_box):
            widget.setEnabled(box is not None)
        self._loading = True
        if box is None:
            self.box_title.setText(tr("Nenhuma caixa"))
            self.box_where.setText(tr("Clique numa caixa do mapa."))
            self.trim_slider.setValue(0)
            self.trim_value.setText(self._db(0))
            self.mute_box.setChecked(False)
            self.invert_box.setChecked(False)
        else:
            self.box_title.setText(
                tr("{0}\nRadio {1}, caixa {2}").format(ht.ROLE_BY_KEY[box.role].label, index // 2 + 1, _side_name(index % 2))
            )
            self.box_where.setText(self._where_text(index))
            self.trim_slider.setValue(int(round(box.trim_db * 2)))
            self.trim_value.setText(self._db(box.trim_db))
            self.mute_box.setChecked(box.mute)
            self.invert_box.setChecked(box.invert)
        self._loading = False
        self._sync_testable()

    def _where_text(self, index: int) -> str:
        box = self._box(index)
        if box is None:
            return ""
        if box.role == "SUB":
            # A sub can go anywhere; only its distance matters.
            return tr("{0} m de voce").format(f'{box.distance():.1f}'.replace('.', ','))
        return _where(box)

    def _on_box_moving(self, index: int) -> None:
        if index == self.room.selected_box:
            self.box_where.setText(self._where_text(index))

    def _on_box_released(self, index: int) -> None:
        self._on_box_moving(index)
        self._changed()

    @staticmethod
    def _db(value: float) -> str:
        return f"{value:+.1f} dB".replace("+0.0", "0.0").replace(".", ",")

    def _on_trim(self, value: int) -> None:
        box = self._box(self.room.selected_box)
        self.trim_value.setText(self._db(value / 2))
        if self._loading or box is None:
            return
        box.trim_db = value / 2
        self._changed()

    def _on_mute(self, on: bool) -> None:
        box = self._box(self.room.selected_box)
        if self._loading or box is None:
            return
        box.mute = on
        self.room.update()
        self._changed()

    def _on_invert(self, on: bool) -> None:
        box = self._box(self.room.selected_box)
        if self._loading or box is None:
            return
        box.invert = on
        self._changed()

    def _suggest_roles(self) -> None:
        """Pick each box's role from where it sits on the map."""
        taken: set[str] = set()
        boxes = [(i, b) for i, b in enumerate(self.config.boxes())
                 if self.config.radios[i // 2].enabled and b.role not in ("OFF", "SUB")]
        if not boxes:
            return
        # Closest-to-the-front first, so two boxes do not fight for one place.
        for _index, box in sorted(boxes, key=lambda item: abs(item[1].azimuth())):
            if abs(box.azimuth()) < 12 and "C" not in taken:
                role = "C"
            else:
                free = tuple(k for k in ht.SURROUND_ROLES if k not in taken and k != "C") or ht.SURROUND_ROLES
                role = ht.suggest_role(box, free)
            box.role = role
            taken.add(role)
        self.config.mode = "custom"
        for row in self._rows:
            row.refresh_roles()
        self._sync_modes()
        self.room.update()
        self._select_box(self.room.selected_box)
        self._changed()

    def _load_options(self) -> None:
        self._loading = True
        self.bass_box.setChecked(self.config.bass_management)
        self.full_range_box.setChecked(self.config.full_range)
        self.crossover_spin.setValue(self.config.crossover_hz)
        self.lfe_spin.setValue(self.config.lfe_gain_db)
        self.upmix_box.setChecked(self.config.upmix)
        self.distance_box.setChecked(self.config.auto_distance)
        self._loading = False
        self.crossover_spin.setEnabled(self.config.bass_management)
        self.full_range_box.setEnabled(self.config.bass_management)

    def _on_options(self, *_args) -> None:
        if self._loading:
            return
        self.config.bass_management = self.bass_box.isChecked()
        self.config.full_range = self.full_range_box.isChecked()
        self.config.crossover_hz = self.crossover_spin.value()
        self.config.lfe_gain_db = self.lfe_spin.value()
        self.config.upmix = self.upmix_box.isChecked()
        self.config.auto_distance = self.distance_box.isChecked()
        self.crossover_spin.setEnabled(self.config.bass_management)
        self.full_range_box.setEnabled(self.config.bass_management)
        self._changed()

    def _open_sound_settings(self) -> None:
        try:
            # The classic dialog, where "Configurar" picks 5.1 / 7.1.
            subprocess.Popen(["control", "mmsys.cpl,,0"], creationflags=0x08000000)
        except OSError as exc:
            self.message.emit(tr("Nao consegui abrir a configuracao de som: {0}").format(exc))

    # ------------------------------------------------------------ saving

    def _changed(self) -> None:
        self._save_timer.start()
        if not self.active:
            self._sync_power()

    def _apply(self) -> None:
        self.settings.setValue(SETTINGS_KEY, self.config.to_json())
        if self.active:
            self._engine.update(self._copy_config())

    def _on_display_text(self) -> None:
        # Only the stereos' displays change: the audio is left alone.
        self.settings.setValue(SETTINGS_KEY, self.config.to_json())
        self.displays_changed.emit()

    def _fill_displays(self) -> None:
        for row in self._rows:
            if row.radio.enabled:
                row.set_display(ht.suggested_display(row.radio))

    def display_texts(self) -> dict[str, str]:
        """{output id: text} of the stereos in use that have a display text."""
        return {
            r.endpoint_id: r.display
            for r in self.config.radios
            if r.enabled and r.display.strip() and _is_philips_name(r.name)
        }

    def _copy_config(self) -> ht.TheaterConfig:
        # The engine thread gets its own copy; the UI keeps editing this one.
        return ht.TheaterConfig.from_json(self.config.to_json())

    # ------------------------------------------------------------ power

    def _can_start(self) -> bool:
        return bool(self.config.source_id) and any(
            r.enabled and any(b.role != "OFF" for b in r.boxes()) for r in self.config.radios
        )

    def toggle(self) -> None:
        if self.active:
            self.stop()
        else:
            self.start()

    def start(self) -> None:
        if self.active:
            return
        if not self.config.source_id:
            self.state_label.setText(tr("Falta a placa de som virtual"))
            self.detail_label.setText(tr("Instale o VB-CABLE no passo 1, logo abaixo."))
            return
        if not self._can_start():
            self.state_label.setText(tr("Nenhum radio para tocar"))
            self.detail_label.setText(tr("Marque pelo menos um radio e escolha o que as caixas fazem."))
            return
        from home_theater_engine import HomeTheaterEngine

        import wasapi

        cable = self._cable()
        if (cable is not None and cable.id == self.config.source_id and cable.channels < 8
                and not self._surround_failed):
            self._make_cable_7_1(cable.id)
        self._switch_default_output(wasapi)
        self._unmute_radios(wasapi)
        if self._engine is None:
            self._engine = HomeTheaterEngine(on_log=self._engine_log.emit)
        self._save_timer.stop()
        self.settings.setValue(SETTINGS_KEY, self.config.to_json())
        self._engine.start(self._copy_config())
        self._output_check, self._output_moved = 3, False  # check the output on the first poll
        self._status_timer.start()
        self._clear_meters()
        self._meter_timer.start()
        self._set_active(True)
        self._sync_power()
        self.state_label.setText(tr("Ligando..."))
        self.detail_label.setText("")

    def _switch_default_output(self, wasapi) -> None:
        current = wasapi.default_output_id()
        if not current or current == self.config.source_id:
            return
        try:
            wasapi.set_default_output(self.config.source_id)
        except Exception as exc:  # noqa: BLE001
            self.message.emit(tr("Surround Link: nao consegui trocar a saida de som do Windows ({0}).").format(exc))
            return
        self.settings.setValue(PREVIOUS_DEFAULT_KEY, current)
        self.settings.setValue(OUR_DEFAULT_KEY, self.config.source_id)
        self.message.emit(tr("Surround Link: a saida de som do Windows agora e a placa virtual."))

    def _unmute_radios(self, wasapi) -> None:
        """A stereo muted in Windows would stay silent in the home theater."""
        for radio in self.config.radios:
            if not radio.enabled:
                continue
            try:
                if wasapi.is_muted(radio.endpoint_id):
                    wasapi.set_muted(radio.endpoint_id, False)
                    self.message.emit(tr("Surround Link: {0} estava mudo no Windows, tirei o mudo.").format(radio.name))
            except Exception:  # noqa: BLE001 - not plugged in right now
                pass

    def stop(self) -> None:
        was_on = self.active
        self._test(None, False)
        if self._engine is not None:
            self._engine.stop()
        self._status_timer.stop()
        self._stop_meters()
        self._restore_default()
        self._set_active(False)
        self._sync_power()
        self._update_row_states()
        if was_on:
            self.message.emit(tr("Surround Link desligado."))

    def shutdown(self) -> None:
        """App is quitting: stop the audio and give Windows its output back."""
        self._save_timer.stop()
        self._status_timer.stop()
        self._meter_timer.stop()
        self.settings.setValue(SETTINGS_KEY, self.config.to_json())
        if self._engine is not None:
            self._engine.stop()
        self._restore_default()
        self._set_active(False)

    def _set_active(self, on: bool) -> None:
        if on != self._active:
            self._active = on
            self.active_changed.emit(on)

    def _restore_default(self) -> None:
        previous = str(self.settings.value(PREVIOUS_DEFAULT_KEY, "") or "")
        ours = str(self.settings.value(OUR_DEFAULT_KEY, "") or "")
        if not previous:
            return
        try:
            import wasapi

            # Only undo our own change: if the user picked another output
            # meanwhile, leave it alone.
            if not ours or wasapi.default_output_id() == ours:
                wasapi.set_default_output(previous)
        except Exception:  # noqa: BLE001 - the old output may be gone
            pass
        self.settings.remove(PREVIOUS_DEFAULT_KEY)
        self.settings.remove(OUR_DEFAULT_KEY)

    def _restore_leftover_default(self) -> None:
        """The app was closed abruptly while playing: undo the switch."""
        if self.settings.value(PREVIOUS_DEFAULT_KEY):
            self._restore_default()

    def _sync_power(self) -> None:
        on = self.active
        self.power_button.setText(tr("Desligar Surround Link") if on else tr("Ligar Surround Link"))
        if not on:
            self.state_label.setText(tr("Desligado"))
            count = len([r for r in self.config.radios if r.enabled])
            mode = ht.MODE_LABELS.get(self.config.mode, "")
            self.detail_label.setText(f"{mode}, {count} {tr('radio') if count == 1 else tr('radios')}.")
        self._sync_testable()

    def _sync_testable(self) -> None:
        on = self.active
        for row in self._rows:
            row.set_testable(on)
        box = self._box(self.room.selected_box)
        self.box_test.setEnabled(on and box is not None and box.role != "OFF")
        self.box_test.setToolTip("" if on else tr("Ligue o Surround Link para testar"))
        if not on:
            self.box_test.blockSignals(True)
            self.box_test.setChecked(False)
            self.box_test.blockSignals(False)
        else:
            self.box_test.blockSignals(True)
            self.box_test.setChecked(self._testing is not None and self._testing == self.room.selected_box)
            self.box_test.blockSignals(False)

    def _test(self, index: int | None, on: bool) -> None:
        target = index if on and index is not None and index >= 0 else None
        if not on and index is not None and self._testing != index:
            return  # an old button switching off; another box is testing now
        self._testing = target
        if self._engine is not None:
            self._engine.test_box(target)
        for row in self._rows:
            for side, button in enumerate(row.tests):
                button.blockSignals(True)
                button.setChecked(target == row.index * 2 + side)
                button.blockSignals(False)
        self.room.testing_box = target
        if target is not None:
            self._select_box(target)
        else:
            self._sync_testable()
        self.room.update()

    def _on_engine_log(self, text: str) -> None:
        self.message.emit(text)

    def _poll_status(self) -> None:
        if self._engine is None:
            return
        status = self._engine.status()
        if not self._engine.running:
            # The engine stopped by itself (an error it cannot get past).
            self._status_timer.stop()
            self._stop_meters()
            self._test(None, False)
            self._restore_default()
            self._set_active(False)
            self._sync_power()
            if status.error:
                self.state_label.setText(tr("Parou"))
                self.detail_label.setText(status.error)
            self._update_row_states()
            return
        if not status.playing:
            self.state_label.setText(status.error or tr("Ligando..."))
            self.detail_label.setText(tr("Quando ela voltar, o som volta sozinho.") if status.error else "")
            self._update_row_states()
            return
        if self._windows_output_moved():
            self.state_label.setText(tr("O Windows esta tocando em outra saida"))
            self.detail_label.setText(
                tr("Volte a saida de som do Windows para a placa virtual, ou desligue e ligue o Surround Link.")
            )
            self._update_row_states(status)
            return
        playing = len([r for r in status.radios if r.connected])
        wanted = len([r for r in self.config.radios if r.enabled])
        self.state_label.setText(tr("Tocando em {0}").format(status.source_layout))
        self.detail_label.setText(
            tr("{0} de {1} {2} tocando, atraso de {3:.0f} ms. O volume continua no Windows.").format(playing, wanted, tr('radio') if wanted == 1 else tr('radios'), status.latency_ms)
        )
        self._update_row_states(status)

    def _poll_levels(self) -> None:
        if self._engine is None or not self._engine.running:
            return
        peaks, clips = self._engine.levels()
        for row in self._rows:
            for side, meter in enumerate(row.meters):
                index = row.index * 2 + side
                if index < len(peaks):
                    meter.feed(peaks[index], clips[index])
                else:
                    meter.feed(0.0, 0)
        self._sync_clipping()

    def _stop_meters(self) -> None:
        self._meter_timer.stop()
        for row in self._rows:
            for meter in row.meters:
                meter.idle()

    def _clear_meters(self) -> None:
        for row in self._rows:
            for meter in row.meters:
                meter.clear()
        self._sync_clipping()

    def _sync_clipping(self) -> None:
        clipping = {
            row.index * 2 + side
            for row in self._rows
            for side, meter in enumerate(row.meters)
            if meter.clipped
        }
        if clipping != self.room.clipping:
            self.room.clipping = clipping
            self.room.update()

    def _windows_output_moved(self) -> bool:
        """Someone picked another output in Windows while we play."""
        self._output_check = (self._output_check + 1) % 4  # every 2 s is plenty
        if self._output_check == 0:
            try:
                import wasapi

                current = wasapi.default_output_id()
                self._output_moved = bool(current) and current != self.config.source_id
            except Exception:  # noqa: BLE001
                self._output_moved = False
        return self._output_moved

    def _update_row_states(self, status=None) -> None:
        present = {e.id for e in self._outputs}
        for row in self._rows:
            radio = row.radio
            here = not self._listed or radio.endpoint_id in present
            if status is not None and row.index < len(status.radios) and radio.enabled:
                here = here or status.radios[row.index].connected
            if not radio.enabled:
                row.set_state(tr("nao usado"), LED_OFF, here)
            elif status is not None and row.index < len(status.radios):
                if status.radios[row.index].connected:
                    row.set_state(tr("tocando"), LED_ON, True)
                elif "5.1" in status.radios[row.index].error and "7.1" in status.radios[row.index].error:
                    row.set_state(tr("configure 5.1 ou 7.1 no Windows"), LED_WAIT, here)
                else:
                    row.set_state(tr("conectando..."), LED_WAIT, here)
            elif not here:
                row.set_state(tr("desconectado"), LED_OFF, False)
            else:
                row.set_state(tr("pronto"), MUTED, True)


def _is_philips_name(name: str) -> bool:
    from profiles import is_philips_output_name

    return is_philips_output_name(name)
