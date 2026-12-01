"""Dynamic H2800 capability controls, RGBIC segment editor, and raw ptReal tool."""

from __future__ import annotations

import json
from typing import Any

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from ..models import (
    DYNAMIC_SCENE,
    DYNAMIC_SETTING,
    MODE,
    ONLINE,
    ON_OFF,
    RANGE,
    TOGGLE,
    Capability,
    DeviceInfo,
    DeviceState,
    short_type,
)

# Handled by LightPanel already
PRIMARY_INSTANCES = {"powerSwitch", "brightness", "colorRgb", "colorTemperatureK"}

# Hardware-verified H2800 LAN ptReal toggles (always available even without Platform API)
H2800_BUILTIN_TOGGLES: list[tuple[str, str]] = [
    ("ambientLightToggle", "Ambient Light"),
    ("wallWashingLightToggle", "Wall Washing Light"),
    ("deskLightToggle", "Desk Light"),
    ("gradientToggle", "Gradient Mode"),
]


class ZonesPanel(QWidget):
    toggle_changed = pyqtSignal(str, bool)
    capability_changed = pyqtSignal(str, object)
    segment_rgb_requested = pyqtSignal(list, tuple)  # (segments, (r,g,b))
    segment_brightness_requested = pyqtSignal(list, int)  # (segments, percent)
    raw_pt_real_requested = pyqtSignal(list)  # list[str] hex lines

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._syncing = False
        self._cap_widgets: dict[str, QWidget] = {}
        self._seg_buttons: dict[int, QPushButton] = {}
        self._seg_colors: dict[int, tuple[int, int, int]] = {}
        self._paint_rgb: tuple[int, int, int] = (41, 121, 255)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        outer.addWidget(scroll)

        body = QWidget()
        self._root = QVBoxLayout(body)
        self._root.setContentsMargins(10, 10, 10, 10)
        self._root.setSpacing(10)
        scroll.setWidget(body)

        # ---- Dynamic capabilities (toggles, modes, ranges) ----
        self._caps_box = QGroupBox("H2800 Zones & Toggles (LAN + Cloud)")
        self._caps_form = QFormLayout(self._caps_box)
        self._caps_form.setSpacing(8)
        self._root.addWidget(self._caps_box)

        # ---- RGBIC Segments ----
        seg_box = QGroupBox("RGBIC Segments (LAN ptReal)")
        seg_lay = QVBoxLayout(seg_box)
        self._seg_hint = QLabel("Select one or more segments below, then apply a color or brightness.")
        self._seg_hint.setWordWrap(True)
        self._seg_hint.setProperty("class", "muted")
        seg_lay.addWidget(self._seg_hint)

        self._seg_bar = QGridLayout()
        self._seg_bar.setSpacing(4)
        seg_lay.addLayout(self._seg_bar)

        seg_actions = QHBoxLayout()
        all_btn = QPushButton("All")
        all_btn.setProperty("class", "chipBtn")
        all_btn.clicked.connect(lambda: self._select_all_segments(True))
        none_btn = QPushButton("None")
        none_btn.setProperty("class", "chipBtn")
        none_btn.clicked.connect(lambda: self._select_all_segments(False))
        color_btn = QPushButton("Set Color...")
        color_btn.clicked.connect(self._pick_segment_color)
        seg_actions.addWidget(all_btn)
        seg_actions.addWidget(none_btn)
        seg_actions.addStretch(1)
        seg_actions.addWidget(color_btn)
        seg_lay.addLayout(seg_actions)

        seg_bri_row = QHBoxLayout()
        seg_bri_row.addWidget(QLabel("Seg Brightness:"))
        self._seg_bri = QSlider(Qt.Orientation.Horizontal)
        self._seg_bri.setRange(0, 100)
        self._seg_bri.setValue(100)
        self._seg_bri_lbl = QLabel("100%")
        self._seg_bri_lbl.setFixedWidth(40)
        self._seg_bri.valueChanged.connect(lambda v: self._seg_bri_lbl.setText(f"{v}%"))
        apply_bri = QPushButton("Apply")
        apply_bri.setProperty("class", "chipBtn")
        apply_bri.clicked.connect(self._apply_segment_brightness)
        seg_bri_row.addWidget(self._seg_bri, 1)
        seg_bri_row.addWidget(self._seg_bri_lbl)
        seg_bri_row.addWidget(apply_bri)
        seg_lay.addLayout(seg_bri_row)
        self._root.addWidget(seg_box)

        # ---- Raw ptReal & Capability Inspector ----
        diag_box = QGroupBox("H2800 Diagnostics & Raw ptReal (LAN)")
        diag_lay = QVBoxLayout(diag_box)

        pt_row = QHBoxLayout()
        self._pt_input = QLineEdit()
        self._pt_input.setPlaceholderText("Hex payload (auto-padded + XOR checksum), e.g. 33 36 01 01 01")
        send_pt_btn = QPushButton("Send ptReal")
        send_pt_btn.clicked.connect(self._send_raw_pt_real)
        pt_row.addWidget(self._pt_input, 1)
        pt_row.addWidget(send_pt_btn)
        diag_lay.addLayout(pt_row)

        self._raw_caps_view = QPlainTextEdit()
        self._raw_caps_view.setReadOnly(True)
        self._raw_caps_view.setMaximumHeight(130)
        self._raw_caps_view.setPlaceholderText("Discovered Platform API capabilities will appear here...")
        diag_lay.addWidget(self._raw_caps_view)
        self._root.addWidget(diag_box)

        # Populate H2800's hardware-verified LAN toggles & 16 RGBIC segments immediately
        self.set_device_info(None)

        self._root.addStretch(1)

    # ------------------------------------------------------ DeviceInfo sync

    def set_device_info(self, info: DeviceInfo | None) -> None:
        self._cap_widgets.clear()
        while self._caps_form.rowCount():
            self._caps_form.removeRow(0)

        # Always show H2800's verified LAN toggles so LAN-only mode works out of the box
        is_h2800 = info is None or info.sku.upper() == "H2800"
        if is_h2800:
            for instance, label in H2800_BUILTIN_TOGGLES:
                cb = QCheckBox("On")
                cb.setChecked(instance in ("ambientLightToggle", "deskLightToggle"))
                cb.toggled.connect(lambda checked, inst=instance: self._on_toggle(inst, checked))
                self._cap_widgets[instance] = cb
                self._caps_form.addRow(label + ":", cb)

        if info is None:
            self._raw_caps_view.clear()
            self._rebuild_segments(list(range(16)), declared=True)
            return

        for cap in info.capabilities:
            if (
                cap.instance in PRIMARY_INSTANCES
                or cap.instance in self._cap_widgets
                or cap.kind in (ONLINE, ON_OFF, DYNAMIC_SCENE, DYNAMIC_SETTING)
            ):
                continue
            widget = self._build_capability_widget(cap)
            if widget is not None:
                self._cap_widgets[cap.instance] = widget
                self._caps_form.addRow(cap.label + ":", widget)

        segs = info.segments()
        if segs:
            self._rebuild_segments(segs, declared=True)
        else:
            self._rebuild_segments(list(range(16)), declared=True)

        summary = [
            {"type": short_type(c.kind), "instance": c.instance, "parameters": c.parameters}
            for c in info.capabilities
        ]
        self._raw_caps_view.setPlainText(json.dumps(summary, indent=2))

    def _build_capability_widget(self, cap: Capability) -> QWidget | None:
        if cap.kind == TOGGLE:
            cb = QCheckBox("Enabled")
            cb.toggled.connect(lambda checked, inst=cap.instance: self._on_toggle(inst, checked))
            return cb

        if cap.kind == RANGE and cap.int_range():
            lo, hi = cap.int_range()  # type: ignore[misc]
            wrap = QWidget()
            row = QHBoxLayout(wrap)
            row.setContentsMargins(0, 0, 0, 0)
            sl = QSlider(Qt.Orientation.Horizontal)
            sl.setRange(lo, hi)
            lbl = QLabel(str(lo))
            lbl.setFixedWidth(40)
            sl.valueChanged.connect(lambda v, l=lbl: l.setText(str(v)))
            sl.sliderReleased.connect(lambda s=sl, inst=cap.instance: self._on_cap_value(inst, s.value()))
            row.addWidget(sl, 1)
            row.addWidget(lbl)
            wrap.setProperty("_slider", sl)
            return wrap

        if cap.kind == MODE and cap.enum_options():
            combo = QComboBox()
            for opt in cap.enum_options():
                combo.addItem(opt.name, opt.value)
            combo.currentIndexChanged.connect(
                lambda idx, c=combo, inst=cap.instance: self._on_cap_value(inst, c.itemData(idx))
            )
            return combo

        return None

    def apply_state(self, state: DeviceState) -> None:
        self._syncing = True
        try:
            for instance, val in state.capabilities.items():
                w = self._cap_widgets.get(instance)
                if w is None or val in ("", None):
                    continue
                if isinstance(w, QCheckBox):
                    try:
                        w.setChecked(bool(int(val)))
                    except (TypeError, ValueError):
                        w.setChecked(bool(val))
                elif isinstance(w, QComboBox):
                    idx = w.findData(val)
                    if idx >= 0:
                        w.setCurrentIndex(idx)
                else:
                    sl = w.property("_slider")
                    if isinstance(sl, QSlider):
                        try:
                            sl.setValue(int(val))
                        except (TypeError, ValueError):
                            pass
        finally:
            self._syncing = False

    # ------------------------------------------------------------ segments

    def _rebuild_segments(self, indices: list[int], *, declared: bool) -> None:
        self._seg_buttons.clear()
        while self._seg_bar.count():
            item = self._seg_bar.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        self._seg_hint.setText(
            f"{len(indices)} declared RGBIC segments. Click tiles to select, then pick a color."
            if declared
            else "10-segment preview (exact count loads from Platform API if supported)."
        )
        for pos, idx in enumerate(indices):
            btn = QPushButton(str(idx + 1))
            btn.setCheckable(True)
            btn.setMinimumWidth(30)
            btn.setFixedHeight(30)
            btn.setToolTip(f"Segment {idx + 1} (index {idx})")
            self._seg_bar.addWidget(btn, pos // 8, pos % 8)
            self._seg_buttons[idx] = btn

    def _selected_segments(self) -> list[int]:
        return [idx for idx, btn in self._seg_buttons.items() if btn.isChecked()]

    def _select_all_segments(self, checked: bool) -> None:
        for btn in self._seg_buttons.values():
            btn.setChecked(checked)

    def _pick_segment_color(self) -> None:
        segs = self._selected_segments()
        if not segs:
            segs = list(self._seg_buttons.keys())
        color = QColorDialog.getColor(QColor(*self._paint_rgb), self, "Segment Color")
        if not color.isValid():
            return
        rgb = (color.red(), color.green(), color.blue())
        self._paint_rgb = rgb
        for idx in segs:
            self._seg_colors[idx] = rgb
            btn = self._seg_buttons.get(idx)
            if btn:
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: rgb({rgb[0]},{rgb[1]},{rgb[2]}); "
                    "color: #0b0d12; font-weight: 700; border: 1px solid #383e4d; border-radius: 5px; } "
                    "QPushButton:checked { border: 2px solid #ffffff; }"
                )
        self.segment_rgb_requested.emit(segs, rgb)

    def _apply_segment_brightness(self) -> None:
        segs = self._selected_segments()
        if not segs:
            segs = list(self._seg_buttons.keys())
        self.segment_brightness_requested.emit(segs, self._seg_bri.value())

    # ------------------------------------------------------------ actions

    def _on_toggle(self, instance: str, checked: bool) -> None:
        if not self._syncing:
            self.toggle_changed.emit(instance, checked)

    def _on_cap_value(self, instance: str, value: Any) -> None:
        if not self._syncing and value is not None:
            self.capability_changed.emit(instance, value)

    def _send_raw_pt_real(self) -> None:
        text = self._pt_input.text().strip()
        if not text:
            return
        lines = [part.strip() for part in text.split(";") if part.strip()]
        self.raw_pt_real_requested.emit(lines)
