"""One-click preset strip (Focus, Warm, Dim, Off + user-saved presets)."""

from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QInputDialog,
    QMenu,
    QPushButton,
    QScrollArea,
    QWidget,
)

from ..config import Preset


class PresetsBar(QWidget):
    preset_clicked = pyqtSignal(object)  # Preset
    save_requested = pyqtSignal(str)  # new preset name
    delete_requested = pyqtSignal(str)  # preset name to delete

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFixedHeight(34)

        self._inner = QWidget()
        self._row = QHBoxLayout(self._inner)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(6)
        self._scroll.setWidget(self._inner)
        outer.addWidget(self._scroll, 1)

        self._save_btn = QPushButton("+ Save")
        self._save_btn.setProperty("class", "chipBtn")
        self._save_btn.setToolTip("Save current light state as a preset")
        self._save_btn.clicked.connect(self._prompt_save)
        outer.addWidget(self._save_btn)

    def set_presets(self, presets: list[Preset]) -> None:
        while self._row.count():
            item = self._row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        for preset in presets:
            btn = QPushButton(preset.name)
            btn.setProperty("class", "chipBtn")
            btn.setToolTip(self._tooltip(preset))
            btn.clicked.connect(lambda _=False, p=preset: self.preset_clicked.emit(p))
            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.customContextMenuRequested.connect(
                lambda pos, b=btn, name=preset.name: self._show_menu(b, pos, name)
            )
            self._row.addWidget(btn)
        self._row.addStretch(1)

    @staticmethod
    def _tooltip(p: Preset) -> str:
        if not p.on:
            return "Turn light bar off"
        parts = []
        if p.brightness is not None:
            parts.append(f"{p.brightness}%")
        if p.kelvin is not None:
            parts.append(f"{p.kelvin} K")
        elif p.rgb:
            parts.append(f"#{p.rgb[0]:02x}{p.rgb[1]:02x}{p.rgb[2]:02x}")
        if p.scene:
            parts.append(f"Scene: {p.scene}")
        return " · ".join(parts) + "\n(Right-click to remove)"

    def _prompt_save(self) -> None:
        name, ok = QInputDialog.getText(self, "Save Preset", "Preset name:")
        if ok and name.strip():
            self.save_requested.emit(name.strip())

    def _show_menu(self, btn: QPushButton, pos, name: str) -> None:
        menu = QMenu(self)
        delete = menu.addAction(f"Delete '{name}'")
        action = menu.exec(btn.mapToGlobal(pos))
        if action == delete:
            self.delete_requested.emit(name)
