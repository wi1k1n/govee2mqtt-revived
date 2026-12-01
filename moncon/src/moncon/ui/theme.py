"""Dark desktop theme and programmatically drawn lightbar icons."""

from __future__ import annotations

from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPen, QPixmap

DARK_QSS = """
QMainWindow, QDialog, QWidget {
    background-color: #181a1f;
    color: #e6e8ee;
    font-family: "Segoe UI", system-ui, sans-serif;
    font-size: 13px;
}

QTabWidget::pane {
    border: 1px solid #2a2e38;
    border-radius: 8px;
    background-color: #1e2128;
    top: -1px;
}

QTabBar::tab {
    background-color: #181a1f;
    color: #9aa3b2;
    padding: 7px 14px;
    margin-right: 4px;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    border: 1px solid transparent;
}

QTabBar::tab:selected {
    background-color: #1e2128;
    color: #ffffff;
    border: 1px solid #2a2e38;
    border-bottom-color: #1e2128;
    font-weight: 600;
}

QTabBar::tab:hover:!selected {
    color: #d6dbe6;
    background-color: #20242c;
}

QGroupBox {
    border: 1px solid #2c313c;
    border-radius: 8px;
    margin-top: 10px;
    padding: 12px 10px 10px 10px;
    background-color: #21252d;
    font-weight: 600;
    color: #cfd5e1;
}

QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 6px;
    color: #9aa3b2;
}

QPushButton {
    background-color: #2a2f3a;
    color: #e6e8ee;
    border: 1px solid #383e4d;
    border-radius: 6px;
    padding: 6px 12px;
}

QPushButton:hover {
    background-color: #343b48;
    border-color: #4b5569;
}

QPushButton:pressed {
    background-color: #232730;
}

QPushButton:checked {
    background-color: #3b82f6;
    border-color: #60a5fa;
    color: #ffffff;
    font-weight: 600;
}

QPushButton#powerBtn {
    font-size: 14px;
    font-weight: 700;
    padding: 10px 18px;
    border-radius: 8px;
}

QPushButton#powerBtn:checked {
    background-color: #22c55e;
    border-color: #4ade80;
    color: #0b1610;
}

QPushButton.chipBtn {
    padding: 4px 10px;
    border-radius: 12px;
    font-size: 12px;
}

QLineEdit, QSpinBox, QComboBox, QPlainTextEdit, QListWidget {
    background-color: #15171c;
    color: #e6e8ee;
    border: 1px solid #2f3542;
    border-radius: 6px;
    padding: 5px 8px;
    selection-background-color: #3b82f6;
}

QLineEdit:focus, QSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus {
    border-color: #60a5fa;
}

QListWidget::item {
    padding: 6px 8px;
    border-radius: 4px;
}

QListWidget::item:selected {
    background-color: #2c4a7c;
    color: #ffffff;
}

QListWidget::item:hover:!selected {
    background-color: #242934;
}

QSlider::groove:horizontal {
    height: 8px;
    border-radius: 4px;
    background: #2b303c;
}

QSlider::sub-page:horizontal {
    height: 8px;
    border-radius: 4px;
    background: #3b82f6;
}

QSlider::handle:horizontal {
    background: #f3f4f6;
    border: 2px solid #3b82f6;
    width: 16px;
    height: 16px;
    margin: -5px 0;
    border-radius: 9px;
}

QSlider#kelvinSlider::groove:horizontal {
    height: 10px;
    border-radius: 5px;
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 0,
        stop: 0.0 #ff9d42,
        stop: 0.45 #fff3dc,
        stop: 1.0 #b7d7ff
    );
}

QSlider#kelvinSlider::sub-page:horizontal {
    background: transparent;
}

QSlider#kelvinSlider::handle:horizontal {
    background: #ffffff;
    border: 2px solid #181a1f;
    width: 16px;
    height: 16px;
    margin: -4px 0;
    border-radius: 9px;
}

QLabel.muted {
    color: #8f98a8;
    font-size: 12px;
}

QLabel.badge {
    padding: 2px 8px;
    border-radius: 10px;
    font-size: 11px;
    font-weight: 600;
}

QStatusBar {
    background-color: #14161a;
    color: #9aa3b2;
    border-top: 1px solid #262a33;
}
"""


def make_app_icon(on: bool = True, rgb: tuple[int, int, int] | None = None, size: int = 64) -> QIcon:
    """Draw a minimal monitor + glowing lightbar icon."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)

    # Monitor silhouette
    p.setPen(QPen(QColor("#9aa3b2"), max(2, size // 22)))
    p.setBrush(QColor("#20242c"))
    p.drawRoundedRect(QRectF(size * 0.12, size * 0.24, size * 0.76, size * 0.50), 5, 5)
    # Stand
    p.drawLine(int(size * 0.50), int(size * 0.75), int(size * 0.50), int(size * 0.87))
    p.drawLine(int(size * 0.34), int(size * 0.87), int(size * 0.66), int(size * 0.87))

    # Lightbar on top of monitor
    bar_rect = QRectF(size * 0.18, size * 0.13, size * 0.64, size * 0.11)
    if on:
        glow = QColor(*rgb) if rgb else QColor("#ffd88a")
        grad = QLinearGradient(bar_rect.left(), bar_rect.top(), bar_rect.right(), bar_rect.top())
        grad.setColorAt(0.0, glow.lighter(115))
        grad.setColorAt(1.0, glow)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad)
        p.drawRoundedRect(bar_rect, 4, 4)

        # Soft downward glow cone inside screen bezel
        cone = QLinearGradient(0, size * 0.24, 0, size * 0.58)
        c1 = QColor(glow)
        c1.setAlpha(120)
        c2 = QColor(glow)
        c2.setAlpha(0)
        cone.setColorAt(0.0, c1)
        cone.setColorAt(1.0, c2)
        p.setBrush(cone)
        p.drawRect(QRectF(size * 0.18, size * 0.25, size * 0.64, size * 0.32))
    else:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#4b5563"))
        p.drawRoundedRect(bar_rect, 4, 4)

    p.end()
    return QIcon(pm)
