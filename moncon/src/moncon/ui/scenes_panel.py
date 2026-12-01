"""Searchable Scenes / DIY / Snapshots panel with favorites pinning."""

from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..models import Scene


class ScenesPanel(QWidget):
    scene_activated = pyqtSignal(object)  # Scene
    favorite_toggled = pyqtSignal(str)  # Scene.key

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._scenes: list[Scene] = []
        self._favorites: set[str] = set()

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # ---- Search & source filter ----
        bar = QHBoxLayout()
        self._search = QLineEdit()
        self._search.setPlaceholderText("Search scenes...")
        self._search.textChanged.connect(self._refresh_list)
        self._filter = QComboBox()
        self._filter.addItems(["All", "Favorites", "Dynamic", "DIY", "Snapshot", "Library"])
        self._filter.currentIndexChanged.connect(self._refresh_list)
        bar.addWidget(self._search, 1)
        bar.addWidget(self._filter)
        root.addLayout(bar)

        self._list = QListWidget()
        self._list.itemDoubleClicked.connect(self._on_activate)
        root.addWidget(self._list, 1)

        bottom = QHBoxLayout()
        self._count_lbl = QLabel("0 scenes")
        self._count_lbl.setProperty("class", "muted")
        self._fav_btn = QPushButton("★ Favorite")
        self._fav_btn.clicked.connect(self._on_toggle_favorite)
        self._apply_btn = QPushButton("Apply Scene")
        self._apply_btn.clicked.connect(self._on_activate)
        bottom.addWidget(self._count_lbl)
        bottom.addStretch(1)
        bottom.addWidget(self._fav_btn)
        bottom.addWidget(self._apply_btn)
        root.addLayout(bottom)

    def set_favorites(self, keys: list[str]) -> None:
        self._favorites = set(keys)
        self._refresh_list()

    def set_scenes(self, scenes: list[Scene]) -> None:
        self._scenes = list(scenes)
        self._refresh_list()

    def _refresh_list(self) -> None:
        query = self._search.text().strip().lower()
        filt = self._filter.currentText()
        self._list.clear()

        def matches(s: Scene) -> bool:
            if query and query not in s.name.lower():
                return False
            if filt == "Favorites":
                return s.key in self._favorites
            if filt == "Dynamic":
                return s.source == "scene"
            if filt == "DIY":
                return s.source == "diy"
            if filt == "Snapshot":
                return s.source == "snapshot"
            if filt == "Library":
                return s.source == "library"
            return True

        visible = [s for s in self._scenes if matches(s)]
        # Pin favorites to top
        visible.sort(key=lambda s: (s.key not in self._favorites, s.name.lower()))

        for s in visible:
            star = "★ " if s.key in self._favorites else "  "
            tag = s.source.upper()
            item = QListWidgetItem(f"{star}{s.name}   [{tag}]")
            item.setData(Qt.ItemDataRole.UserRole, s)
            self._list.addItem(item)

        self._count_lbl.setText(f"{len(visible)} / {len(self._scenes)} scenes")

    def _selected_scene(self) -> Scene | None:
        item = self._list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _on_activate(self, *_args) -> None:
        scene = self._selected_scene()
        if scene is not None:
            self.scene_activated.emit(scene)

    def _on_toggle_favorite(self) -> None:
        scene = self._selected_scene()
        if scene is None:
            return
        if scene.key in self._favorites:
            self._favorites.remove(scene.key)
        else:
            self._favorites.add(scene.key)
        self.favorite_toggled.emit(scene.key)
        self._refresh_list()
