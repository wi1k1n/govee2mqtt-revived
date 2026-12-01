"""Primary light controls: power, brightness, 2700-6500K white, RGB color."""

from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QColorDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from ..models import DeviceState, H2800_DEFAULT_KELVIN_RANGE

QUICK_SWATCHES: list[tuple[str, tuple[int, int, int]]] = [
    ("Warm Amber", (255, 140, 40)),
    ("Coral", (255, 82, 82)),
    ("Magenta", (224, 64, 251)),
    ("Violet", (124, 77, 255)),
    ("Ocean", (41, 121, 255)),
    ("Cyan", (0, 229, 255)),
    ("Mint", (0, 230, 118)),
    ("White", (255, 255, 255)),
]


class LightPanel(QWidget):
    power_toggled = pyqtSignal(bool)
    brightness_changed = pyqtSignal(int)
    kelvin_changed = pyqtSignal(int)
    rgb_changed = pyqtSignal(tuple)  # (r, g, b)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._syncing = False
        self._current_rgb: tuple[int, int, int] = (255, 140, 40)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(10)

        # ---- Power & summary row ----
        top = QHBoxLayout()
        self.power_btn = QPushButton("Power Off")
        self.power_btn.setObjectName("powerBtn")
        self.power_btn.setCheckable(True)
        self.power_btn.clicked.connect(self._on_power_clicked)
        top.addWidget(self.power_btn)

        self.summary_lbl = QLabel("State: unknown")
        self.summary_lbl.setProperty("class", "muted")
        self.summary_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self.summary_lbl, 1)
        root.addLayout(top)

        # ---- Brightness ----
        bri_box = QGroupBox("Brightness")
        bri_lay = QVBoxLayout(bri_box)
        bri_row = QHBoxLayout()
        self.bri_slider = QSlider(Qt.Orientation.Horizontal)
        self.bri_slider.setRange(1, 100)
        self.bri_slider.setValue(60)
        self.bri_slider.valueChanged.connect(self._on_bri_slider)
        self.bri_lbl = QLabel("60%")
        self.bri_lbl.setFixedWidth(44)
        self.bri_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        bri_row.addWidget(self.bri_slider, 1)
        bri_row.addWidget(self.bri_lbl)
        bri_lay.addLayout(bri_row)

        bri_quick = QHBoxLayout()
        for pct in (10, 25, 50, 75, 100):
            b = QPushButton(f"{pct}%")
            b.setProperty("class", "chipBtn")
            b.clicked.connect(lambda _=False, v=pct: self._pick_brightness(v))
            bri_quick.addWidget(b)
        bri_lay.addLayout(bri_quick)
        root.addWidget(bri_box)

        # ---- Color Temperature (White Task Light) ----
        kel_box = QGroupBox("White Color Temperature")
        kel_lay = QVBoxLayout(kel_box)
        kel_row = QHBoxLayout()
        self.kel_slider = QSlider(Qt.Orientation.Horizontal)
        self.kel_slider.setObjectName("kelvinSlider")
        lo, hi = H2800_DEFAULT_KELVIN_RANGE
        self.kel_slider.setRange(lo, hi)
        self.kel_slider.setSingleStep(100)
        self.kel_slider.setValue(4500)
        self.kel_slider.valueChanged.connect(self._on_kel_slider)
        self.kel_lbl = QLabel("4500 K")
        self.kel_lbl.setFixedWidth(56)
        self.kel_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        kel_row.addWidget(self.kel_slider, 1)
        kel_row.addWidget(self.kel_lbl)
        kel_lay.addLayout(kel_row)

        self._kel_quick_row = QHBoxLayout()
        kel_lay.addLayout(self._kel_quick_row)
        self.set_kelvin_range(lo, hi)
        root.addWidget(kel_box)

        # ---- RGB Ambient Color ----
        rgb_box = QGroupBox("RGB Color")
        rgb_lay = QVBoxLayout(rgb_box)
        swatches = QGridLayout()
        swatches.setSpacing(6)
        for idx, (label, rgb) in enumerate(QUICK_SWATCHES):
            btn = QPushButton()
            btn.setToolTip(f"{label} (#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x})")
            btn.setFixedHeight(28)
            btn.setStyleSheet(
                f"background-color: rgb({rgb[0]},{rgb[1]},{rgb[2]}); "
                "border: 1px solid #3a4050; border-radius: 6px;"
            )
            btn.clicked.connect(lambda _=False, c=rgb: self._pick_rgb(c))
            swatches.addWidget(btn, idx // 4, idx % 4)
        rgb_lay.addLayout(swatches)

        pick_row = QHBoxLayout()
        self.color_preview = QLabel()
        self.color_preview.setFixedSize(26, 26)
        self.color_hex_lbl = QLabel("#ff8c28")
        self.color_hex_lbl.setProperty("class", "muted")
        self.pick_color_btn = QPushButton("Custom Color...")
        self.pick_color_btn.clicked.connect(self._open_color_dialog)
        pick_row.addWidget(self.color_preview)
        pick_row.addWidget(self.color_hex_lbl)
        pick_row.addStretch(1)
        pick_row.addWidget(self.pick_color_btn)
        rgb_lay.addLayout(pick_row)
        self._update_color_preview(self._current_rgb)
        root.addWidget(rgb_box)

        root.addStretch(1)

    # ------------------------------------------------------------ ranges

    def set_kelvin_range(self, lo: int, hi: int) -> None:
        self._syncing = True
        try:
            self.kel_slider.setRange(lo, hi)
        finally:
            self._syncing = False
        while self._kel_quick_row.count():
            item = self._kel_quick_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        presets = [
            ("Warm", lo),
            ("Soft", int(lo + (hi - lo) * 0.25)),
            ("Neutral", int(lo + (hi - lo) * 0.5)),
            ("Daylight", int(lo + (hi - lo) * 0.75)),
            ("Cool", hi),
        ]
        for label, k in presets:
            k_round = round(k / 100) * 100
            k_clamped = max(lo, min(hi, k_round))
            btn = QPushButton(f"{label}\n{k_clamped}K")
            btn.setProperty("class", "chipBtn")
            btn.clicked.connect(lambda _=False, val=k_clamped: self._pick_kelvin(val))
            self._kel_quick_row.addWidget(btn)

    def set_brightness_range(self, lo: int, hi: int) -> None:
        self._syncing = True
        try:
            self.bri_slider.setRange(lo, hi)
        finally:
            self._syncing = False

    # ------------------------------------------------------------ sync UI

    def apply_state(self, state: DeviceState) -> None:
        self._syncing = True
        try:
            if state.on is not None:
                self.power_btn.setChecked(state.on)
                self.power_btn.setText("Power On" if state.on else "Power Off")
            if state.brightness is not None:
                self.bri_slider.setValue(state.brightness)
                self.bri_lbl.setText(f"{state.brightness}%")
            if state.kelvin is not None:
                self.kel_slider.setValue(state.kelvin)
                self.kel_lbl.setText(f"{state.kelvin} K")
            if state.rgb is not None:
                self._current_rgb = state.rgb
                self._update_color_preview(state.rgb)

            parts = []
            if state.on is not None:
                parts.append("ON" if state.on else "OFF")
            if state.brightness is not None:
                parts.append(f"{state.brightness}%")
            if state.kelvin is not None:
                parts.append(f"{state.kelvin} K")
            elif state.rgb is not None:
                parts.append(f"#{state.rgb[0]:02x}{state.rgb[1]:02x}{state.rgb[2]:02x}")
            if state.source and state.source != "optimistic":
                parts.append(f"via {state.source}")
            self.summary_lbl.setText(" · ".join(parts) if parts else "State: unknown")
        finally:
            self._syncing = False

    # ------------------------------------------------------------ events

    def _on_power_clicked(self, checked: bool) -> None:
        if self._syncing:
            return
        self.power_btn.setText("Power On" if checked else "Power Off")
        self.power_toggled.emit(checked)

    def _on_bri_slider(self, value: int) -> None:
        self.bri_lbl.setText(f"{value}%")
        if not self._syncing:
            self.brightness_changed.emit(value)

    def _pick_brightness(self, value: int) -> None:
        self.bri_slider.setValue(value)

    def _on_kel_slider(self, value: int) -> None:
        self.kel_lbl.setText(f"{value} K")
        if not self._syncing:
            self.kelvin_changed.emit(value)

    def _pick_kelvin(self, value: int) -> None:
        self.kel_slider.setValue(value)

    def _pick_rgb(self, rgb: tuple[int, int, int]) -> None:
        self._current_rgb = rgb
        self._update_color_preview(rgb)
        self.rgb_changed.emit(rgb)

    def _open_color_dialog(self) -> None:
        initial = QColor(*self._current_rgb)
        color = QColorDialog.getColor(initial, self, "Choose Light Bar Color")
        if color.isValid():
            self._pick_rgb((color.red(), color.green(), color.blue()))

    def _update_color_preview(self, rgb: tuple[int, int, int]) -> None:
        self.color_preview.setStyleSheet(
            f"background-color: rgb({rgb[0]},{rgb[1]},{rgb[2]}); "
            "border: 1px solid #4b5569; border-radius: 5px;"
        )
        self.color_hex_lbl.setText(f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}")
