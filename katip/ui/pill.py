"""
Dynamic Floating Pill Overlay for Katip.
Renders an animated, draggable, glassmorphic pill widget indicating recording, audio levels, and status.
"""

import math
import sys
from PySide6.QtCore import QPoint, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget
from ..kde import OVERLAY_TITLE, ensure_overlay_rule

MODE_TITLES = {
    "dictation": "DİKTE",
    "chat": "CHAT",
    "email": "E-POSTA",
    "prompt": "PROMPT",
    "bullets": "NOTLAR",
}

class FloatingPill(QWidget):
    """Modern floating pill widget inspired by Dynamic Island / Wispr Flow."""

    # Custom signal if user clicks the pill to toggle
    clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)

        # Platform-specific non-activating window flags
        if sys.platform.startswith("win"):
            flags = (
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
        elif sys.platform == "darwin":
            flags = (
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.ToolTip
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
        else:
            # Use a managed tool window: a parentless Wayland tooltip may
            # never be mapped. A stable title also allows compositor rules
            # to distinguish this overlay from settings and result dialogs.
            flags = (
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
        self.setWindowFlags(flags)
        self.setWindowTitle(OVERLAY_TITLE)
        ensure_overlay_rule()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        # On Windows: Apply native WS_EX_NOACTIVATE style so active window never loses focus
        if sys.platform.startswith("win"):
            try:
                import ctypes
                hwnd = int(self.winId())
                GWL_EXSTYLE = -20
                WS_EX_NOACTIVATE = 0x08000000
                WS_EX_TOPMOST = 0x00000008
                user32 = ctypes.windll.user32
                cur_style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
                user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, cur_style | WS_EX_NOACTIVATE | WS_EX_TOPMOST)
            except Exception:
                pass

        # State management
        self.state = "hidden"  # "recording", "processing", "success", "error", "hidden"
        self.mode = "dictation"
        self.status_message = ""
        self.audio_level = 0.0
        self._smooth_level = 0.0
        self._phase1 = 0.0
        self._phase2 = 0.0

        # Precomputed dense dot-matrix tables (56x11 fine grid, zero per-frame allocations)
        self._matrix_cols = 56
        self._matrix_rows = 11
        self._col_u = [c / (self._matrix_cols - 1) for c in range(self._matrix_cols)]
        self._col_fade = [math.sin(math.pi * u) ** 0.65 for u in self._col_u]
        self._row_vignette = [
            0.35 + 0.65 * math.sin(math.pi * (r / (self._matrix_rows - 1)))
            for r in range(self._matrix_rows)
        ]
        # 24-level luminance palette (dim zinc matrix -> luminous pure white core)
        self._dot_brushes = []
        self._dot_radii = []
        for i in range(24):
            t = i / 23.0
            if i < 4:
                # Subtle cool-gray background matrix
                alpha = int(14 + i * 10)
                self._dot_brushes.append(QBrush(QColor(161, 161, 170, alpha)))
            else:
                alpha = int(55 + (t ** 1.15) * 200)
                self._dot_brushes.append(QBrush(QColor(255, 255, 255, min(255, alpha))))
            self._dot_radii.append(0.92 + (t ** 1.2) * 0.48)

        # Lookup table for Gaussian strand falloff (distance 0.0 .. 4.0 in 0.05 steps)
        self._falloff_lut1 = [math.exp(-((k * 0.05) ** 2) / 1.25) for k in range(81)]
        self._falloff_lut2 = [math.exp(-((k * 0.05) ** 2) / 1.45) * 0.88 for k in range(81)]

        # Dragging support
        self._drag_pos = QPoint()
        self._is_dragging = False

        # Animation timer (60 FPS)
        self._anim_timer = QTimer(self)
        self._anim_timer.timeout.connect(self._on_tick)

        # Auto-hide timer for success/error
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide_pill)

        self._tick_counter = 0
        self.resize(320, 54)
        self._center_on_screen()

    def _center_on_screen(self) -> None:
        """Positions pill near the top-center of the primary screen."""
        from PySide6.QtGui import QGuiApplication
        screen = QGuiApplication.primaryScreen()
        if screen:
            geom = screen.availableGeometry()
            x = geom.x() + (geom.width() - self.width()) // 2
            y = geom.y() + 60
            self.move(x, y)

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        self.update()

    def set_audio_level(self, level: float) -> None:
        self.audio_level = max(0.0, min(1.0, level))

    def _show_overlay(self) -> None:
        """Show the status pill without taking focus from the user's app."""
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.show()
        # On macOS and Wayland, raising the overlay can disturb the active
        # window. WindowStaysOnTopHint keeps it visible without an activation
        # request. Windows also has the native WS_EX_NOACTIVATE style above.
        if sys.platform.startswith("win"):
            self.raise_()
        self.repaint()

    def show_recording(self, mode: str) -> None:
        self._smooth_level = 0.0
        self._anim_timer.start(16)
        self._hide_timer.stop()
        self.state = "recording"
        self.mode = mode
        self.status_message = "Dinleniyor..."
        self._show_overlay()

    def show_processing(self) -> None:
        self._anim_timer.start(16)
        self._hide_timer.stop()
        self.state = "processing"
        self.status_message = "İşleniyor..."
        self._show_overlay()

    def show_success(self, latency: float = 0.0) -> None:
        self._anim_timer.stop()
        self.state = "success"
        if latency > 0:
            self.status_message = f"Girdi gönderildi! ({latency}s)"
        else:
            self.status_message = "Girdi gönderildi!"
        self._show_overlay()
        self._hide_timer.start(1600)

    def show_error(self, message: str) -> None:
        self._anim_timer.stop()
        self.state = "error"
        self.status_message = message[:28] + ("..." if len(message) > 28 else "")
        self._show_overlay()
        self._hide_timer.start(3500)

    def hide_pill(self) -> None:
        self._anim_timer.stop()
        self.state = "hidden"
        self.hide()

    def _on_tick(self) -> None:
        self._tick_counter += 1

        if self.state == "recording":
            # Fast attack, smooth release for an organic voice envelope
            target = min(1.0, self.audio_level * 1.45)
            rate = 0.36 if target > self._smooth_level else 0.12
            self._smooth_level += (target - self._smooth_level) * rate

            # Advance dual wave phases (slightly faster while actively speaking)
            speed = 0.10 + self._smooth_level * 0.12
            self._phase1 += speed
            self._phase2 += speed * 0.78
            self.update()
        elif self.state == "processing":
            self._phase1 += 0.11
            self.update()

    # --- Mouse Drag Support ---
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._is_dragging = True
            event.accept()

    def mouseMoveEvent(self, event):
        if self._is_dragging and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event):
        self._is_dragging = False
        event.accept()

    def mouseDoubleClickEvent(self, event):
        self.clicked.emit()
        event.accept()

    def _draw_dot_matrix_wave(self, painter: QPainter, area: QRectF) -> None:
        """Draws a dense 56x11 dot matrix with two silky intersecting glowing wave strands."""
        cols = self._matrix_cols
        rows = self._matrix_rows
        col_step = area.width() / (cols - 1)
        row_step = area.height() / (rows - 1)
        center_row = (rows - 1) / 2.0
        half_rows = center_row * 0.92

        # Quiet state stays calm near center (like 00:00); speaking expands into rich dual waves
        amp = 0.08 + self._smooth_level * 0.88
        p1 = self._phase1
        p2 = self._phase2
        brushes = self._dot_brushes
        radii = self._dot_radii
        col_u = self._col_u
        col_fade = self._col_fade
        row_vig = self._row_vignette
        lut1 = self._falloff_lut1
        lut2 = self._falloff_lut2
        x0 = area.x()
        y0 = area.y()

        painter.setPen(Qt.PenStyle.NoPen)

        for c in range(cols):
            fade = col_fade[c]
            if fade <= 0.05:
                continue
            u = col_u[c]
            cx = x0 + c * col_step
            local_amp = amp * fade

            # Two weaving multi-harmonic strands with shifting crests
            y1 = center_row + local_amp * half_rows * (
                0.55 * math.sin(u * 6.8 - p1)
                + 0.30 * math.sin(u * 12.5 - p1 * 1.45 + 0.7)
                + 0.15 * math.cos(u * 18.0 + p2)
            )
            y2 = center_row + local_amp * half_rows * (
                0.55 * math.sin(u * 5.6 + p2 + 2.1)
                + 0.30 * math.cos(u * 10.8 - p1 * 1.15)
                + 0.15 * math.sin(u * 15.5 - p2 * 1.7)
            )

            for r in range(rows):
                d1 = abs(r - y1)
                d2 = abs(r - y2)
                i1 = lut1[int(d1 * 20.0)] if d1 < 4.0 else 0.0
                i2 = lut2[int(d2 * 20.0)] if d2 < 4.0 else 0.0

                if i1 > 0.04 or i2 > 0.04:
                    peak = i1 if i1 >= i2 else i2
                    overlap = i2 if i1 >= i2 else i1
                    intensity = min(1.0, peak + 0.30 * overlap) * fade
                    idx = 3 + int(intensity * 20.0)
                    if idx > 23:
                        idx = 23
                else:
                    # Faint vignetted dot grid in the background
                    bg_level = fade * row_vig[r]
                    if bg_level < 0.18:
                        continue
                    idx = 2 if bg_level > 0.65 else (1 if bg_level > 0.38 else 0)

                rad = radii[idx]
                cy = y0 + r * row_step
                painter.setBrush(brushes[idx])
                painter.drawEllipse(QRectF(cx - rad, cy - rad, rad * 2.0, rad * 2.0))

    def _draw_processing_dots(self, painter: QPainter, area: QRectF) -> None:
        """Draws a calm dense dot-matrix shimmer during processing."""
        cols = 20
        rows = 7
        col_step = area.width() / (cols - 1)
        row_step = area.height() / (rows - 1)
        sweep = (math.sin(self._phase1 * 0.85) + 1.0) * 0.5
        brushes = self._dot_brushes
        radii = self._dot_radii

        painter.setPen(Qt.PenStyle.NoPen)
        for c in range(cols):
            u = c / (cols - 1)
            fade = math.sin(math.pi * u) ** 0.7
            dist = abs(u - sweep)
            glow = max(0.0, 1.0 - dist / 0.26) * fade
            base_idx = int(glow * 21.0)
            cx = area.x() + c * col_step
            for r in range(rows):
                row_weight = 1.0 - abs(r - 3.0) * 0.18
                idx = min(23, max(0, int(base_idx * row_weight)))
                rad = radii[idx]
                painter.setBrush(brushes[idx])
                cy = area.y() + r * row_step
                painter.drawEllipse(QRectF(cx - rad, cy - rad, rad * 2.0, rad * 2.0))

    # --- Custom Drawing ---
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = QRectF(4, 4, self.width() - 8, self.height() - 8)
        radius = rect.height() / 2.0

        # Draw Background Capsule (Dark Zinc)
        bg_path = QPainterPath()
        bg_path.addRoundedRect(rect, radius, radius)
        painter.fillPath(bg_path, QBrush(QColor(13, 13, 16, 248)))

        # Subtle state border
        if self.state == "recording":
            border_color = QColor(63, 63, 70, 235)  # Zinc-700 clean border
        elif self.state == "processing":
            pulse = (math.sin(self._tick_counter * 0.14) + 1.0) / 2.0
            border_color = QColor(113, 113, 122, int(150 + pulse * 85))  # Zinc-500 gentle pulse
        elif self.state == "success":
            border_color = QColor(34, 197, 94, 210)  # Emerald-500
        elif self.state == "error":
            border_color = QColor(244, 63, 94, 210)  # Rose-500
        else:
            border_color = QColor(63, 63, 70, 220)

        painter.strokePath(bg_path, QPen(border_color, 1.25))

        # Draw Mode Badge (Left side)
        mode_str = MODE_TITLES.get(self.mode, "DİKTE")
        badge_rect = QRectF(rect.x() + 10, rect.y() + (rect.height() - 24) / 2.0, 56, 24)
        badge_path = QPainterPath()
        badge_path.addRoundedRect(badge_rect, 12, 12)
        painter.fillPath(badge_path, QBrush(QColor(39, 39, 42, 190)))  # Zinc-800 pill badge

        painter.setPen(QColor(228, 228, 231))  # Zinc-200
        badge_font = QFont("Segoe UI", 8, QFont.Weight.Bold)
        badge_font.setFamilies(["-apple-system", "BlinkMacSystemFont", "Segoe UI", "Inter", "Roboto", "sans-serif"])
        painter.setFont(badge_font)
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, mode_str)

        center_y = rect.y() + rect.height() / 2.0

        # State Specific Indicators
        if self.state == "recording":
            # Wide Dense Dot-Matrix Dual-Strand Audio Waveform (no red dot)
            wave_rect = QRectF(rect.x() + 74.0, rect.y() + 6.0, rect.width() - 86.0, rect.height() - 12.0)
            self._draw_dot_matrix_wave(painter, wave_rect)

        elif self.state == "processing":
            # Compact dot-matrix shimmer + status text
            dots_rect = QRectF(rect.x() + 78.0, rect.y() + 13.0, 74.0, rect.height() - 26.0)
            self._draw_processing_dots(painter, dots_rect)

            painter.setPen(QColor(228, 228, 231))
            text_font = QFont("Sans-Serif", 9, QFont.Weight.Medium)
            painter.setFont(text_font)
            text_rect = QRectF(rect.x() + 162.0, rect.y(), rect.width() - 172.0, rect.height())
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.status_message)

        elif self.state == "success":
            # Green check circle
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(16, 185, 129)))
            center_pt = QPoint(int(rect.x() + 82), int(center_y))
            painter.drawEllipse(center_pt, 7, 7)

            painter.setPen(QPen(QColor(255, 255, 255), 1.6))
            painter.drawLine(center_pt.x() - 3, center_pt.y(), center_pt.x() - 1, center_pt.y() + 2)
            painter.drawLine(center_pt.x() - 1, center_pt.y() + 2, center_pt.x() + 3, center_pt.y() - 2)

            painter.setPen(QColor(167, 243, 208))
            text_font = QFont("Sans-Serif", 9, QFont.Weight.Bold)
            painter.setFont(text_font)
            text_rect = QRectF(rect.x() + 98, rect.y(), rect.width() - 108, rect.height())
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.status_message)

        elif self.state == "error":
            painter.setPen(QColor(253, 164, 175))
            text_font = QFont("Sans-Serif", 8, QFont.Weight.Medium)
            painter.setFont(text_font)
            text_rect = QRectF(rect.x() + 74, rect.y(), rect.width() - 84, rect.height())
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, f"⚠️ {self.status_message}")
