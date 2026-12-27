"""
Dynamic Floating Pill Overlay for Katip.
Renders an animated, draggable, glassmorphic pill widget indicating recording, audio levels, and status.
"""

import math
import sys
from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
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
        self._proc_phase = 0.0
        self._proc_settle = 0.0
        self._bloom_u = 0.5
        self._success_progress = 1.0
        self._ring_progress = 1.0
        self._success_latency = 0.0

        # Smooth opacity animation (rendered via QPainter.setOpacity for cross-platform safety)
        self._opacity = 1.0
        self._fading_in = False
        self._fade_in_progress = 1.0
        self._fading_out = False
        self._fade_out_progress = 0.0
        self._fade_out_start_opacity = 1.0

        # Precomputed dense dot-matrix tables (56x11 fine grid, zero per-frame allocations)
        self._matrix_cols = 56
        self._matrix_rows = 11
        self._col_u = [c / (self._matrix_cols - 1) for c in range(self._matrix_cols)]
        # Smooth optical edge feathering so outer columns dissolve seamlessly into obsidian
        self._col_fade = [math.sin(math.pi * u) ** 1.55 for u in self._col_u]
        self._col_amp_env = [math.sin(math.pi * u) ** 0.72 for u in self._col_u]
        self._col_bg_fade = [math.sin(math.pi * u) ** 1.80 for u in self._col_u]
        self._col_proc_gain = [
            f * min(1.42, 1.0 / (f ** 0.44 + 0.09)) for f in self._col_fade
        ]
        self._row_vignette = [
            math.sin(math.pi * (r + 0.5) / self._matrix_rows) ** 1.15
            for r in range(self._matrix_rows)
        ]

        # Preallocated rolling acoustic energy trail (center-outward wave packets)
        self._energy_trail = [0.0] * self._matrix_cols
        self._energy_next = [0.0] * self._matrix_cols

        # 32-level luminance palette:
        #   0..3   : subtle zinc micro-grid backdrop
        #   4..27  : smooth continuous feather from whisper-silver (alpha 18) to pure white
        #   28..31 : pure specular white crossing nodes & comet cores
        self._dot_brushes: list[QBrush] = []
        self._dot_radii: list[float] = []
        self._dot_diams: list[float] = []
        for i in range(32):
            if i < 4:
                alpha = 10 + i * 7
                self._dot_brushes.append(QBrush(QColor(161, 161, 170, alpha)))
                rad = 0.72 + i * 0.04
            elif i < 28:
                t = (i - 4) / 23.0
                r_ch = int(218 + 37 * t)
                g_ch = int(222 + 33 * t)
                b_ch = int(232 + 23 * t)
                alpha = int(18 + (t ** 1.25) * 230)
                self._dot_brushes.append(QBrush(QColor(r_ch, g_ch, b_ch, min(255, alpha))))
                rad = 0.80 + (t ** 1.12) * 0.44
            else:
                k = (i - 28) / 3.0
                alpha = int(249 + k * 6)
                self._dot_brushes.append(QBrush(QColor(255, 255, 255, min(255, alpha))))
                rad = 1.28 + k * 0.17
            self._dot_radii.append(rad)
            self._dot_diams.append(rad * 2.0)

        # Crisp Gaussian strand falloff LUTs (distance 0.0 .. 4.0 in 0.05 steps)
        # Tight core (sigma^2 ~ 0.56-0.60) with delicate gossamer halo keeps dual strands razor-sharp
        self._falloff_lut1 = [
            0.86 * math.exp(-((k * 0.05) ** 2) / 0.56)
            + 0.10 * math.exp(-((k * 0.05) ** 2) / 2.2)
            for k in range(81)
        ]
        self._falloff_lut2 = [
            0.76 * math.exp(-((k * 0.05) ** 2) / 0.60)
            + 0.10 * math.exp(-((k * 0.05) ** 2) / 2.2)
            for k in range(81)
        ]
        self._falloff_lut_proc = [
            0.85 * math.exp(-((k * 0.05) ** 2) / 0.72)
            + 0.12 * math.exp(-((k * 0.05) ** 2) / 2.4)
            for k in range(81)
        ]

        # Prebuilt static pens, brushes, and fonts (zero per-frame allocation)
        self._border_pen_recording = QPen(QColor(82, 82, 91, 180), 1.0)
        self._border_pen_success = QPen(QColor(161, 161, 170, 185), 1.0)
        self._border_pen_error = QPen(QColor(244, 63, 94, 152), 1.0)
        self._border_pen_idle = QPen(QColor(63, 63, 70, 175), 1.0)

        self._medallion_aura_brush = QBrush(QColor(255, 255, 255, 16))
        self._medallion_fill_brush = QBrush(QColor(34, 34, 39, 240))
        self._medallion_rim_pen = QPen(QColor(122, 122, 134, 195), 1.0)

        self._check_pen = QPen(QColor(252, 252, 254, 250), 1.95)
        self._check_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        self._check_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)

        self._err_halo_brush = QBrush(QColor(244, 63, 94, 42))
        self._err_dot_brush = QBrush(QColor(244, 63, 94, 232))
        self._err_text_color = QColor(228, 228, 231)

        font_families = ["Inter", "-apple-system", "BlinkMacSystemFont", "Segoe UI", "Roboto", "sans-serif"]
        self._lat_font = QFont("Inter", 9, QFont.Weight.Medium)
        self._lat_font.setFamilies(font_families)
        self._err_font = QFont("Inter", 8, QFont.Weight.Medium)
        self._err_font.setFamilies(font_families)

        # Cached capsule geometry & coordinate tables (rebuilt only on resize)
        self._cached_size = (-1, -1)
        self._capsule_rect = QRectF()
        self._wave_rect = QRectF()
        self._bg_path = QPainterPath()
        self._inner_path = QPainterPath()
        self._bg_brush = QBrush()
        self._inner_pen = QPen()
        self._col_xs: list[float] = []
        self._row_ys: list[float] = []

        # Dragging support
        self._drag_pos = QPoint()
        self._is_dragging = False

        # Animation timer (60 FPS)
        self._anim_timer = QTimer(self)
        self._anim_timer.timeout.connect(self._on_tick)

        # Auto-hide timer for success/error (triggers smooth 220ms fade-out)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._begin_fade_out)

        self._tick_counter = 0
        self.resize(264, 48)
        self._ensure_geometry()
        self._center_on_screen()

    def _ensure_geometry(self) -> None:
        """Caches capsule paths, gradients, and dot coordinates for the current size."""
        size = (self.width(), self.height())
        if size == self._cached_size:
            return
        self._cached_size = size

        rect = QRectF(4.0, 4.0, size[0] - 8.0, size[1] - 8.0)
        radius = 8.0
        self._capsule_rect = rect
        self._wave_rect = QRectF(
            rect.x() + 14.0,
            rect.y() + 5.0,
            rect.width() - 28.0,
            rect.height() - 10.0,
        )

        bg_path = QPainterPath()
        bg_path.addRoundedRect(rect, radius, radius)
        self._bg_path = bg_path

        bg_grad = QLinearGradient(rect.x(), rect.y(), rect.x(), rect.bottom())
        bg_grad.setColorAt(0.0, QColor(24, 24, 28, 248))
        bg_grad.setColorAt(0.55, QColor(13, 13, 16, 252))
        bg_grad.setColorAt(1.0, QColor(9, 9, 12, 252))
        self._bg_brush = QBrush(bg_grad)

        inner_rect = rect.adjusted(0.75, 0.75, -0.75, -0.75)
        inner_path = QPainterPath()
        inner_path.addRoundedRect(inner_rect, radius - 0.75, radius - 0.75)
        self._inner_path = inner_path

        # Top-biased glass specular bevel sheen
        sheen_grad = QLinearGradient(rect.x(), inner_rect.y(), rect.x(), inner_rect.bottom())
        sheen_grad.setColorAt(0.0, QColor(255, 255, 255, 30))
        sheen_grad.setColorAt(0.45, QColor(255, 255, 255, 8))
        sheen_grad.setColorAt(1.0, QColor(255, 255, 255, 0))
        self._inner_pen = QPen(QBrush(sheen_grad), 1.0)

        col_step = self._wave_rect.width() / (self._matrix_cols - 1)
        row_step = self._wave_rect.height() / (self._matrix_rows - 1)
        x0 = self._wave_rect.x()
        y0 = self._wave_rect.y()
        self._col_xs = [x0 + c * col_step for c in range(self._matrix_cols)]
        self._row_ys = [y0 + r * row_step for r in range(self._matrix_rows)]

    def _center_on_screen(self) -> None:
        """Positions pill near the top-center of the primary screen."""
        from PySide6.QtGui import QGuiApplication
        screen = QGuiApplication.primaryScreen()
        if screen:
            geom = screen.availableGeometry()
            x = geom.x() + (geom.width() - self.width()) // 2
            y = geom.y() + 28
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

    def _begin_active_state(self) -> None:
        """Cancels any pending fade-out and starts a smooth 160ms ease-out entrance if needed."""
        self._hide_timer.stop()
        was_hidden = self.state == "hidden"
        self._fading_out = False
        self._fade_out_progress = 0.0

        if was_hidden:
            self._fading_in = True
            self._fade_in_progress = 0.06
            t = 1.0 - self._fade_in_progress
            self._opacity = 1.0 - (t * t * t)
        elif self._opacity < 0.99:
            # Smoothly reverse upward from current mid-fade opacity with zero flicker
            self._fading_in = True
            rem = max(0.0, 1.0 - self._opacity)
            self._fade_in_progress = max(0.06, 1.0 - (rem ** (1.0 / 3.0)))
        else:
            self._fading_in = False
            self._fade_in_progress = 1.0
            self._opacity = 1.0

    def _begin_fade_out(self) -> None:
        """Starts the smooth 220ms auto-hide fade-out before hiding the pill."""
        if self.state == "hidden":
            return
        self._fading_in = False
        self._fading_out = True
        self._fade_out_progress = 0.0
        self._fade_out_start_opacity = self._opacity
        self._anim_timer.start(16)

    def show_recording(self, mode: str) -> None:
        self._begin_active_state()
        self._smooth_level = 0.0
        for i in range(self._matrix_cols):
            self._energy_trail[i] = 0.0
            self._energy_next[i] = 0.0
        self._bloom_u = 0.5
        self._anim_timer.start(16)
        self.state = "recording"
        self.mode = mode
        self.status_message = "Dinleniyor..."
        self._show_overlay()

    def show_processing(self) -> None:
        self._begin_active_state()
        self._proc_settle = 1.0
        self._anim_timer.start(16)
        self.state = "processing"
        self.status_message = "İşleniyor..."
        self._show_overlay()

    def show_success(self, latency: float = 0.0) -> None:
        self._begin_active_state()
        self.state = "success"
        self._success_latency = latency if latency > 0 else 0.0
        self._success_progress = 0.0
        self._ring_progress = 0.0
        self.status_message = f"{latency:.1f}s" if latency > 0 else ""
        self._anim_timer.start(16)
        self._show_overlay()
        self._hide_timer.start(980)

    def show_error(self, message: str) -> None:
        self._begin_active_state()
        self.state = "error"
        self.status_message = message[:30] + ("..." if len(message) > 30 else "")
        if self._fading_in:
            self._anim_timer.start(16)
        else:
            self._anim_timer.stop()
        self._show_overlay()
        self._hide_timer.start(3000)

    def hide_pill(self) -> None:
        self._anim_timer.stop()
        self._hide_timer.stop()
        self._fading_in = False
        self._fading_out = False
        self._fade_out_progress = 0.0
        self._opacity = 0.0
        self.state = "hidden"
        self.hide()

    def _step_energy_trail(self, live: float) -> None:
        """Propagates live acoustic energy symmetrically outward from center with spatial smoothing."""
        trail = self._energy_trail
        nxt = self._energy_next
        n = self._matrix_cols
        mid_l = (n // 2) - 1
        mid_r = n // 2

        for c in range(mid_l):
            prev_c = trail[c - 1] if c > 0 else 0.0
            nxt[c] = (0.72 * trail[c + 1] + 0.20 * trail[c] + 0.08 * prev_c) * 0.993

        for c in range(mid_r + 1, n):
            next_c = trail[c + 1] if c + 1 < n else 0.0
            nxt[c] = (0.72 * trail[c - 1] + 0.20 * trail[c] + 0.08 * next_c) * 0.993

        nxt[mid_l] = 0.66 * live + 0.24 * trail[mid_l] + 0.10 * trail[mid_l - 1]
        nxt[mid_r] = 0.66 * live + 0.24 * trail[mid_r] + 0.10 * trail[mid_r + 1]

        self._energy_trail, self._energy_next = nxt, trail

    def _on_tick(self) -> None:
        self._tick_counter += 1
        needs_repaint = False

        # Opacity transitions (160ms ease-out entrance / 220ms smoothstep auto-hide)
        if self._fading_out:
            self._fade_out_progress = min(1.0, self._fade_out_progress + (16.0 / 220.0))
            t = self._fade_out_progress
            smooth = 1.0 - (t * t * (3.0 - 2.0 * t))
            self._opacity = self._fade_out_start_opacity * smooth
            needs_repaint = True
            if self._fade_out_progress >= 1.0:
                self.hide_pill()
                return
        elif self._fading_in:
            self._fade_in_progress = min(1.0, self._fade_in_progress + (16.0 / 160.0))
            inv = 1.0 - self._fade_in_progress
            self._opacity = 1.0 - (inv * inv * inv)
            needs_repaint = True
            if self._fade_in_progress >= 1.0:
                self._fading_in = False
                self._opacity = 1.0

        if self.state == "recording":
            # Fast attack, smooth release for an organic voice envelope
            target = min(1.0, self.audio_level * 1.45)
            rate = 0.38 if target > self._smooth_level else 0.13
            self._smooth_level += (target - self._smooth_level) * rate

            self._step_energy_trail(self._smooth_level)

            # Advance counter-weaving dual wave phases
            speed = 0.095 + self._smooth_level * 0.125
            self._phase1 += speed
            self._phase2 += speed * 0.81

            # Gently glide the ambient OLED bloom with active wave motion
            target_bloom = 0.50 + 0.14 * math.sin(self._phase1 * 0.52) * min(1.0, self._smooth_level * 1.45)
            self._bloom_u += (target_bloom - self._bloom_u) * 0.12
            needs_repaint = True

        elif self.state == "processing":
            self._proc_phase += 0.068
            if self._proc_settle > 0.004:
                self._proc_settle *= 0.87
                trail = self._energy_trail
                for i in range(self._matrix_cols):
                    trail[i] *= 0.88
            else:
                self._proc_settle = 0.0
            needs_repaint = True

        elif self.state == "success":
            animating = False
            if self._success_progress < 1.0:
                self._success_progress = min(1.0, self._success_progress + 0.072)
                animating = True
            if self._ring_progress < 1.0:
                self._ring_progress = min(1.0, self._ring_progress + 0.036)
                animating = True
            if animating:
                needs_repaint = True
            elif not self._fading_in and not self._fading_out:
                self._anim_timer.stop()

        elif self.state == "error":
            if not self._fading_in and not self._fading_out:
                self._anim_timer.stop()

        if needs_repaint:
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

    def _draw_ambient_bloom(
        self,
        painter: QPainter,
        cx: float,
        cy: float,
        radius: float,
        r: int,
        g: int,
        b: int,
        alpha: int,
    ) -> None:
        """Draws one subtle OLED radial bloom clipped cleanly inside the capsule."""
        if alpha <= 0:
            return
        bloom = QRadialGradient(cx, cy, radius)
        bloom.setColorAt(0.0, QColor(r, g, b, alpha))
        bloom.setColorAt(0.48, QColor(r, g, b, alpha // 3))
        bloom.setColorAt(1.0, QColor(r, g, b, 0))
        painter.fillPath(self._bg_path, QBrush(bloom))

    def _draw_dot_matrix_wave(self, painter: QPainter, area: QRectF) -> None:
        """Draws a dense 56x11 dot matrix with crisp counter-weaving dual ribbons and acoustic energy trail."""
        cols = self._matrix_cols
        rows = self._matrix_rows
        center_row = (rows - 1) / 2.0
        half_rows = center_row * 0.92

        p1 = self._phase1
        p2 = self._phase2
        brushes = self._dot_brushes
        radii = self._dot_radii
        diams = self._dot_diams
        col_u = self._col_u
        col_fade = self._col_fade
        col_amp_env = self._col_amp_env
        col_bg_fade = self._col_bg_fade
        row_vig = self._row_vignette
        lut1 = self._falloff_lut1
        lut2 = self._falloff_lut2
        trail = self._energy_trail
        col_xs = self._col_xs
        row_ys = self._row_ys

        # Single lightweight ambient OLED bloom illuminated by live acoustic energy
        bloom_cx = area.x() + self._bloom_u * area.width()
        bloom_cy = area.y() + area.height() * 0.5
        bloom_energy = max(self._smooth_level, trail[cols // 2])
        bloom_alpha = int(12 + min(1.0, bloom_energy) * 32)
        bloom_radius = 86.0 + min(1.0, bloom_energy) * 30.0
        self._draw_ambient_bloom(painter, bloom_cx, bloom_cy, bloom_radius, 236, 240, 252, bloom_alpha)

        painter.setPen(Qt.PenStyle.NoPen)
        last_idx = -1
        helix_drift = 0.45 + 0.35 * math.sin(p2 * 0.55)

        for c in range(cols):
            fade = col_fade[c]
            if fade <= 0.015:
                continue
            u = col_u[c]
            cx = col_xs[c]
            bg_fade = col_bg_fade[c]
            local_energy = trail[c]

            # Whisper-calm luminous horizon in silence; expressive wide rippling dual ribbons when speaking
            shaped_energy = local_energy ** 0.82 if local_energy > 0.0 else 0.0
            local_amp = (0.048 + 0.94 * shaped_energy) * col_amp_env[c]
            quiet_gain = 0.68 + 0.32 * min(1.0, local_energy * 2.2)
            crossing_scale = min(1.0, local_energy * 2.4)

            # Naturally braided counter-phased double-helix ribbons with organic opposing harmonics
            y1 = center_row + local_amp * half_rows * (
                0.62 * math.sin(u * 9.0 - p1)
                + 0.24 * math.sin(u * 14.5 - p1 * 1.42 + 0.7)
                + 0.14 * math.cos(u * 20.0 + p2 * 0.85)
            )
            y2 = center_row + local_amp * half_rows * (
                -0.60 * math.sin(u * 9.0 - p1 + helix_drift)
                + 0.26 * math.sin(u * 12.2 + p2 * 1.15 + 1.2)
                + 0.14 * math.cos(u * 17.0 - p1 * 1.1)
            )

            for r in range(rows):
                d1 = abs(r - y1)
                d2 = abs(r - y2)
                i1 = lut1[int(d1 * 20.0)] if d1 < 4.0 else 0.0
                i2 = lut2[int(d2 * 20.0)] if d2 < 4.0 else 0.0

                raw = 0.0
                if i1 > 0.025 or i2 > 0.025:
                    if i1 >= i2:
                        peak = i1
                        overlap = i2
                    else:
                        peak = i2
                        overlap = i1
                    crossing_boost = (i1 * i2) * 0.56 * crossing_scale
                    raw = (peak + 0.16 * overlap + crossing_boost) * quiet_gain * fade

                if raw >= 0.055:
                    if raw <= 0.96:
                        idx = 4 + int(((raw - 0.055) / 0.905) * 23.0)
                        if idx > 27:
                            idx = 27
                    else:
                        idx = 28 + int(min(1.0, (raw - 0.96) / 0.22) * 3.0)
                        if idx > 31:
                            idx = 31
                else:
                    # Whisper-delicate optically vignetted background dot matrix
                    bg_level = bg_fade * row_vig[r]
                    if bg_level < 0.15:
                        continue
                    idx = 3 if bg_level > 0.78 else (2 if bg_level > 0.52 else (1 if bg_level > 0.30 else 0))

                if idx != last_idx:
                    painter.setBrush(brushes[idx])
                    last_idx = idx
                rad = radii[idx]
                diam = diams[idx]
                painter.drawEllipse(QRectF(cx - rad, row_ys[r] - rad, diam, diam))

    def _draw_processing_dots(self, painter: QPainter, area: QRectF) -> None:
        """Draws a hypnotic never-dark twin-comet luminous shimmer across the 56x11 dot matrix."""
        cols = self._matrix_cols
        rows = self._matrix_rows
        center_row = (rows - 1) / 2.0
        p = self._proc_phase
        settle = self._proc_settle

        # Primary and counter-gliding companion comets stay strictly inside the visible interior [0.20, 0.80]
        c1 = 0.50 + 0.30 * math.sin(p)
        v1 = math.cos(p)
        c2 = 0.50 + 0.30 * math.sin(p + math.pi * 0.92)
        v2 = math.cos(p + math.pi * 0.92)

        # Dynamic OLED bloom tracks the primary comet smoothly across the glass capsule
        bloom_cx = area.x() + c1 * area.width()
        bloom_cy = area.y() + area.height() * 0.5
        self._draw_ambient_bloom(painter, bloom_cx, bloom_cy, 88.0, 236, 240, 255, 28)

        brushes = self._dot_brushes
        radii = self._dot_radii
        diams = self._dot_diams
        col_u = self._col_u
        col_fade = self._col_fade
        col_amp_env = self._col_amp_env
        col_bg_fade = self._col_bg_fade
        col_proc_gain = self._col_proc_gain
        row_vig = self._row_vignette
        lut_p = self._falloff_lut_proc
        trail = self._energy_trail
        col_xs = self._col_xs
        row_ys = self._row_ys

        painter.setPen(Qt.PenStyle.NoPen)
        last_idx = -1

        for c in range(cols):
            fade = col_fade[c]
            if fade <= 0.015:
                continue
            u = col_u[c]
            cx = col_xs[c]
            bg_fade = col_bg_fade[c]
            proc_gain = col_proc_gain[c]

            # Smooth C-infinity directional comet kernels (crisp head, silky trailing wake, zero turnaround pop)
            d1_u = u - c1
            sig1 = (0.115 - 0.040 * v1) if d1_u >= 0.0 else (0.115 + 0.040 * v1)
            g1 = math.exp(-(d1_u * d1_u) / (2.0 * sig1 * sig1))

            d2_u = u - c2
            sig2 = (0.105 - 0.035 * v2) if d2_u >= 0.0 else (0.105 + 0.035 * v2)
            g2 = math.exp(-(d2_u * d2_u) / (2.0 * sig2 * sig2)) * 0.65

            # Smoothly settle residual recording energy into a gentle liquid bioluminescent weave
            settle_wave = settle * trail[c] * 2.8
            amp_env = col_amp_env[c]
            y1 = center_row + (0.98 + settle_wave) * amp_env * math.sin(u * 5.8 - p * 1.45)
            y2 = center_row - (0.98 + settle_wave) * amp_env * math.sin(u * 5.0 + p * 1.20 + 0.85)

            # Continuous delicate fiber-optic baseline ensures the pill never feels dark or empty
            base_thread = 0.22 * fade
            h1 = base_thread + g1 * 1.18 * proc_gain
            h2 = base_thread * 0.78 + g2 * 1.08 * proc_gain

            for r in range(rows):
                dr1 = abs(r - y1)
                dr2 = abs(r - y2)
                v_l1 = lut_p[int(dr1 * 20.0)] if dr1 < 4.0 else 0.0
                v_l2 = lut_p[int(dr2 * 20.0)] if dr2 < 4.0 else 0.0

                s1 = v_l1 * h1
                s2 = v_l2 * h2
                raw = 0.0
                if s1 > 0.025 or s2 > 0.025:
                    if s1 >= s2:
                        raw = s1 + 0.24 * s2 + 0.28 * s1 * s2
                    else:
                        raw = s2 + 0.24 * s1 + 0.28 * s1 * s2

                if raw >= 0.055:
                    if raw <= 0.96:
                        idx = 4 + int(((raw - 0.055) / 0.905) * 23.0)
                        if idx > 27:
                            idx = 27
                    else:
                        idx = 28 + int(min(1.0, (raw - 0.96) / 0.24) * 3.0)
                        if idx > 31:
                            idx = 31
                else:
                    bg_level = bg_fade * row_vig[r]
                    if bg_level < 0.16:
                        continue
                    idx = 2 if bg_level > 0.68 else (1 if bg_level > 0.36 else 0)

                if idx != last_idx:
                    painter.setBrush(brushes[idx])
                    last_idx = idx
                rad = radii[idx]
                diam = diams[idx]
                painter.drawEllipse(QRectF(cx - rad, row_ys[r] - rad, diam, diam))

    def _draw_subtle_matrix_backdrop(self, painter: QPainter) -> None:
        """Draws a delicate optically feathered dot backdrop behind the minimalist success mark."""
        cols = self._matrix_cols
        rows = self._matrix_rows
        brushes = self._dot_brushes
        col_bg_fade = self._col_bg_fade
        row_vig = self._row_vignette
        col_xs = self._col_xs
        row_ys = self._row_ys

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(brushes[0])
        for c in range(0, cols, 2):
            fade = col_bg_fade[c]
            if fade <= 0.16:
                continue
            cx = col_xs[c]
            for r in range(1, rows - 1, 2):
                if fade * row_vig[r] < 0.26:
                    continue
                painter.drawEllipse(QRectF(cx - 0.78, row_ys[r] - 0.78, 1.56, 1.56))

    # --- Custom Drawing ---
    def paintEvent(self, event):
        self._ensure_geometry()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._opacity < 0.999:
            painter.setOpacity(max(0.0, min(1.0, self._opacity)))

        rect = self._capsule_rect

        # Draw Background Capsule (Sleek Obsidian-Zinc glass gradient)
        painter.fillPath(self._bg_path, self._bg_brush)

        # Top-biased specular glass inner sheen
        painter.strokePath(self._inner_path, self._inner_pen)

        # Refined thin outer rim (monochrome zinc, subtle rose only on error)
        if self.state == "recording":
            painter.strokePath(self._bg_path, self._border_pen_recording)
        elif self.state == "processing":
            pulse = (math.sin(self._proc_phase * 1.35) + 1.0) * 0.5
            painter.strokePath(
                self._bg_path,
                QPen(QColor(113, 113, 122, int(132 + pulse * 82)), 1.0),
            )
        elif self.state == "success":
            painter.strokePath(self._bg_path, self._border_pen_success)
        elif self.state == "error":
            painter.strokePath(self._bg_path, self._border_pen_error)
        else:
            painter.strokePath(self._bg_path, self._border_pen_idle)

        center_y = rect.y() + rect.height() / 2.0
        wave_rect = self._wave_rect

        # State Specific Indicators (no mode badge, no clutter)
        if self.state == "recording":
            self._draw_dot_matrix_wave(painter, wave_rect)

        elif self.state == "processing":
            self._draw_processing_dots(painter, wave_rect)

        elif self.state == "success":
            has_latency = self._success_latency > 0
            center_x = rect.x() + rect.width() / 2.0
            circle_cx = center_x - (16.5 if has_latency else 0.0)

            # Subtle OLED glow behind the completion medallion
            ring_p = self._ring_progress
            ring_ease = 1.0 - ((1.0 - ring_p) ** 2.4)
            glow_alpha = int(16 + (1.0 - ring_ease) * 14)
            self._draw_ambient_bloom(painter, circle_cx, center_y, 58.0, 244, 244, 250, glow_alpha)

            self._draw_subtle_matrix_backdrop(painter)

            # Delicate expanding concentric ring pulse (softly fades out inside the capsule)
            if 0.0 < ring_p < 1.0:
                ring_r = 10.5 + ring_ease * 7.2
                ring_alpha = int(175 * ((1.0 - ring_ease) ** 1.35))
                if ring_alpha > 2:
                    painter.save()
                    painter.setClipPath(self._bg_path)
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.setPen(QPen(QColor(244, 244, 248, ring_alpha), 1.4 - 0.75 * ring_ease))
                    painter.drawEllipse(
                        QRectF(circle_cx - ring_r, center_y - ring_r, ring_r * 2.0, ring_r * 2.0)
                    )
                    painter.restore()

            # Subtle micro-scale pop on medallion + soft outer aura
            prog = 1.0 - ((1.0 - self._success_progress) ** 2.2)
            circle_r = 10.5 * (0.91 + 0.09 * prog)

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._medallion_aura_brush)
            aura_r = circle_r + 3.2
            painter.drawEllipse(QRectF(circle_cx - aura_r, center_y - aura_r, aura_r * 2.0, aura_r * 2.0))

            painter.setBrush(self._medallion_fill_brush)
            painter.setPen(self._medallion_rim_pen)
            painter.drawEllipse(
                QRectF(circle_cx - circle_r, center_y - circle_r, circle_r * 2.0, circle_r * 2.0)
            )

            # Animated crisp pure-white rounded checkmark
            p0 = QPointF(circle_cx - 4.3, center_y + 0.3)
            p1 = QPointF(circle_cx - 1.3, center_y + 3.4)
            p2 = QPointF(circle_cx + 4.6, center_y - 3.1)

            painter.setPen(self._check_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)

            if prog > 0.0:
                check_path = QPainterPath()
                check_path.moveTo(p0)
                if prog < 0.38:
                    t = prog / 0.38
                    check_path.lineTo(QPointF(p0.x() + (p1.x() - p0.x()) * t, p0.y() + (p1.y() - p0.y()) * t))
                else:
                    check_path.lineTo(p1)
                    t = (prog - 0.38) / 0.62
                    check_path.lineTo(QPointF(p1.x() + (p2.x() - p1.x()) * t, p1.y() + (p2.y() - p1.y()) * t))
                painter.drawPath(check_path)

            if has_latency:
                lat_alpha = int(225 * min(1.0, prog * 1.35))
                glide_x = 2.5 * (1.0 - prog)
                painter.setPen(QColor(161, 161, 170, lat_alpha))
                painter.setFont(self._lat_font)
                lat_rect = QRectF(circle_cx + 18.0 + glide_x, rect.y(), 48.0, rect.height())
                painter.drawText(lat_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.status_message)

        elif self.state == "error":
            # Minimalist rose OLED bloom + indicator + crisp muted message
            dot_cx = rect.x() + 22.0
            self._draw_ambient_bloom(painter, dot_cx + 4.0, center_y, 56.0, 244, 63, 94, 24)

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._err_halo_brush)
            painter.drawEllipse(QRectF(dot_cx - 7.5, center_y - 7.5, 15.0, 15.0))
            painter.setBrush(self._err_dot_brush)
            painter.drawEllipse(QRectF(dot_cx - 3.2, center_y - 3.2, 6.4, 6.4))

            painter.setPen(self._err_text_color)
            painter.setFont(self._err_font)
            text_rect = QRectF(rect.x() + 36.0, rect.y(), rect.width() - 48.0, rect.height())
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.status_message)
