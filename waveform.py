"""Waveform pane for uart_gui.py: the raw UART line with the decoded frames
drawn under it, two measuring cursors, a pulse-width histogram and baud-rate
detection, so the baud rate can be worked out by hand or automatically.
"""

from __future__ import annotations

import bisect
import math
import re

from pathlib import Path

from PyQt5.QtCore import QLineF, QPointF, QRectF, Qt, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import (QColor, QDesktopServices, QFont, QFontMetrics,
                         QPainter, QPainterPath, QPen, QPolygonF)
from PyQt5.QtWidgets import (QCheckBox, QFrame, QGridLayout, QHBoxLayout,
                             QLabel, QPushButton, QScrollArea, QSizePolicy, QSpinBox,
                             QToolButton, QVBoxLayout, QWidget)

import sigrok_uart as su

COL = dict(
    bg="#16181d", ruler="#1c1f26", grid="#242832", text="#aeb4bf",
    muted="#6b7280", trace="#5ee08a", start="#2f7d55", data="#2b4c80",
    stop="#5b4a99", frame="#223049", frame_edge="#4c8dff", err="#c0453f",
    brk="#d08a2a", a="#4fd1ff", b="#ff6bd6", mark="#f5b041", hover="#596070",
    bar="#4c8dff", accent="#4c8dff",
)


def nice_step(x: float) -> float:
    """1, 2 or 5 times a power of ten, at least x."""
    if x <= 0:
        return 1.0
    e = math.floor(math.log10(x))
    f = x / 10 ** e
    return (1 if f <= 1 else 2 if f <= 2 else 5 if f <= 5 else 10) * 10 ** e


def fmt_time(t: float) -> str:
    a = abs(t)
    if a >= 1:
        return f"{t:.6g} s"
    if a >= 1e-3:
        return f"{t * 1e3:.4g} ms"
    if a >= 1e-6:
        return f"{t * 1e6:.4g} µs"
    return f"{t * 1e9:.4g} ns"


def byte_label(v: int, wide: bool) -> str:
    if not wide:
        return f"{v:02X}"
    names = {0x0A: "\\n", 0x0D: "\\r", 0x09: "\\t", 0x20: "' '", 0x1B: "ESC"}
    if v in names:
        return f"{v:02X} {names[v]}"
    return f"{v:02X} '{chr(v)}'" if 32 < v < 127 else f"{v:02X}"


# --------------------------------------------------------------------------

class WaveView(QWidget):
    """Draws the line and its decoded frames. Wheel zooms, drag pans,
    click sets cursor A, right-click cursor B, double-click measures the
    pulse under the mouse."""

    cursorsChanged = pyqtSignal(bool)   # True when set by double-click on a pulse
    viewChanged = pyqtSignal()
    userInteracted = pyqtSignal()
    hoverChanged = pyqtSignal(object)   # sample number or None

    RULER_H = 20
    BITS_H = 18
    BYTES_H = 22

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(170)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.ClickFocus)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.buf: su.RawBuffer | None = None
        self.rate = 1_000_000
        self.events: list = []
        self.starts: list[int] = []
        self.data_bits = 8
        self.stop_bits = 1.0
        self.frame_guess = 2000.0      # samples; how far back a frame may start
        self.x0 = 0.0                  # sample at the left edge
        self.spp = 1.0                 # samples per pixel
        self.cur_a: float | None = None
        self.cur_b: float | None = None
        self.mark: float | None = None
        self.hover: float | None = None
        self.snap = True
        self._drag = None
        self.small = QFont(self.font())
        self.small.setPointSizeF(max(7.0, self.font().pointSizeF() * 0.85))
        self.mono = QFont("DejaVu Sans Mono")
        self.mono.setStyleHint(QFont.TypeWriter)
        self.mono.setPointSizeF(self.small.pointSizeF())

    # ---------------------------------------------------------- setup
    def set_source(self, buf: su.RawBuffer, rate: int, events: list, starts: list,
                   data_bits: int, stop_bits: float, bit_samples: float) -> None:
        self.buf, self.rate, self.events, self.starts = buf, rate, events, starts
        self.data_bits, self.stop_bits = data_bits, stop_bits
        self.frame_guess = bit_samples * (data_bits + 4) * 1.5
        self.cur_a = self.cur_b = self.mark = None
        self.x0 = 0.0
        self.spp = max(bit_samples * 300 / max(self.width(), 100), 1 / 64)   # ~30 bytes
        self.cursorsChanged.emit(False)
        self.viewChanged.emit()
        self.update()

    # ---------------------------------------------------------- geometry
    def s2x(self, s: float) -> float:
        return (s - self.x0) / self.spp

    def x2s(self, x: float) -> float:
        return self.x0 + x * self.spp

    def visible(self) -> tuple[float, float]:
        return self.x0, self.x0 + self.width() * self.spp

    def _rows(self):
        h = self.height()
        bytes_top = h - self.BYTES_H - 3
        bits_top = bytes_top - self.BITS_H - 3
        return self.RULER_H + 8, bits_top - 8, bits_top, bytes_top

    def has_data(self) -> bool:
        return self.buf is not None and self.buf.end > self.buf.start

    # ---------------------------------------------------------- view control
    def set_view(self, x0: float, spp: float) -> None:
        w = max(self.width(), 1)
        lo = 1 / 64
        # zoom out no further than the whole capture (but never below 100
        # samples/pixel: a capture that has only just started is tiny)
        hi = max((self.buf.end - self.buf.start) / w * 1.5, 100.0) if self.has_data() else spp
        self.spp = min(max(spp, lo), max(hi, lo))
        if self.has_data():
            span = w * self.spp
            x0 = min(max(x0, self.buf.start - span * 0.5), self.buf.end - span * 0.5)
        self.x0 = x0
        self.update()
        self.viewChanged.emit()

    def zoom(self, factor: float, px: float | None = None) -> None:
        px = self.width() / 2 if px is None else px
        s = self.x2s(px)
        spp = self.spp * factor
        self.set_view(s - px * spp, spp)

    def fit(self) -> None:
        if self.has_data():
            total = self.buf.end - self.buf.start
            self.set_view(self.buf.start - total * 0.01, total * 1.02 / max(self.width(), 1))

    def center_on(self, s: float, span: float | None = None) -> None:
        spp = span / max(self.width(), 1) if span else self.spp
        self.set_view(s - self.width() * spp * 0.3, spp)

    def show_range(self, s0: float, s1: float, pad: float = 0.04) -> None:
        span = max(s1 - s0, 1) * (1 + 2 * pad)
        spp = span / max(self.width(), 1)
        self.set_view(s0 - span * pad / (1 + 2 * pad), spp)

    def follow_end(self) -> None:
        if self.has_data():
            self.set_view(self.buf.end - self.width() * self.spp * 0.97, self.spp)

    # ---------------------------------------------------------- painting
    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, False)
        w, h = self.width(), self.height()
        p.fillRect(self.rect(), QColor(COL["bg"]))
        if not self.has_data():
            p.setPen(QColor(COL["muted"]))
            p.drawText(self.rect(), Qt.AlignCenter,
                       "No samples yet: start a capture, run the demo or open a capture file.")
            return
        top, bottom, bits_top, bytes_top = self._rows()
        self._paint_ruler(p, w, top, bytes_top + self.BYTES_H)
        self._paint_cursor_band(p, h)
        self._paint_trace(p, w, top, bottom)
        self._paint_frames(p, w, bits_top, bytes_top)
        self._paint_markers(p, w, h)

    def _paint_ruler(self, p: QPainter, w: int, top: int, grid_bottom: int) -> None:
        p.fillRect(0, 0, w, self.RULER_H, QColor(COL["ruler"]))
        step_s = nice_step(110 * self.spp / self.rate)
        step = step_s * self.rate
        dec = max(0, -math.floor(math.log10(step_s)))
        s0, s1 = self.visible()
        k = math.ceil(s0 / step)
        p.setFont(self.small)
        fm = QFontMetrics(self.small)
        while k * step <= s1:
            s = k * step
            x = round(self.s2x(s))
            p.setPen(QColor(COL["grid"]))
            p.drawLine(x, top - 4, x, grid_bottom)
            p.setPen(QColor(COL["muted"]))
            p.drawLine(x, self.RULER_H - 5, x, self.RULER_H)
            label = f"{s / self.rate:.{dec}f}s"
            p.drawText(x + 3, self.RULER_H - 6, label)
            k += 1
        _ = fm

    def _paint_cursor_band(self, p: QPainter, h: int) -> None:
        if self.cur_a is not None and self.cur_b is not None:
            xa, xb = sorted((self.s2x(self.cur_a), self.s2x(self.cur_b)))
            c = QColor(COL["a"])
            c.setAlpha(28)
            p.fillRect(QRectF(xa, self.RULER_H, xb - xa, h - self.RULER_H), c)

    def _paint_trace(self, p: QPainter, w: int, top: int, bottom: int) -> None:
        yh, yl = top + 4, bottom - 4
        pen = QPen(QColor(COL["trace"]), 1.6)
        p.setPen(pen)
        s0, s1 = self.visible()
        if self.spp < 2:
            a = max(self.buf.start, math.floor(s0) - 1)
            bits = self.buf.get(a, math.ceil(s1) + 2)
            path = QPainterPath()
            first = True
            for m in re.finditer(rb"\x00+|\x01+", bits):
                y = yh if m.group()[0] else yl
                xa, xb = self.s2x(a + m.start()), self.s2x(a + m.end())
                if first:
                    path.moveTo(xa, y)
                    first = False
                else:
                    path.lineTo(xa, y)
                path.lineTo(xb, y)
            p.setRenderHint(QPainter.Antialiasing, True)
            p.drawPath(path)
            p.setRenderHint(QPainter.Antialiasing, False)
            if self.spp < 1 / 6:      # far in: show the individual samples
                p.setPen(QPen(QColor(COL["trace"]), 3))
                for i, v in enumerate(bits):
                    p.drawPoint(QPointF(self.s2x(a + i + 0.5), yh if v else yl))
        else:
            states = self.buf.column_states(s0, self.spp, w)
            lines = []
            prev = None
            for c, st in enumerate(states):
                if st == 3:
                    prev = None
                    continue
                if st == 2:
                    lines.append(QLineF(c + 0.5, yh, c + 0.5, yl))
                    prev = 2
                    continue
                y = yh if st == 1 else yl
                lines.append(QLineF(c, y, c + 1, y))
                if prev in (0, 1) and prev != st:
                    lines.append(QLineF(c, yh, c, yl))
                prev = st
            p.drawLines(lines)
        p.setPen(QColor(COL["muted"]))
        p.setFont(self.small)
        p.drawText(4, yh - 2 if yh > top + 12 else yh + 12, "1")
        p.drawText(4, yl - 3, "0")

    def _paint_frames(self, p: QPainter, w: int, bits_top: int, bytes_top: int) -> None:
        if not self.events:
            return
        s0, s1 = self.visible()
        i0 = bisect.bisect_left(self.starts, s0 - self.frame_guess)
        i1 = bisect.bisect_right(self.starts, s1 + 1)
        if i1 - i0 > 4 * w:
            p.setPen(QColor(COL["muted"]))
            p.setFont(self.small)
            p.drawText(QRectF(0, bytes_top, w, self.BYTES_H), Qt.AlignCenter,
                       "zoom in to see the decoded bytes")
            return
        p.setFont(self.mono)
        fm = QFontMetrics(self.mono)
        bh, ch = self.BYTES_H, self.BITS_H
        for e in self.events[i0:i1]:
            if e.kind == "data":
                bw = (e.end - e.start) / max(self.data_bits, 1)
                fs, fe = e.start - bw, e.end + bw * max(self.stop_bits, 0.5)
                xa, xb = self.s2x(fs), self.s2x(fe)
                if xb < 0 or xa > w:
                    continue
                r = QRectF(xa + 0.5, bytes_top, max(xb - xa - 1, 1), bh)
                p.setPen(QPen(QColor(COL["frame_edge"]), 1))
                p.setBrush(QColor(COL["frame"]))
                p.drawRect(r)
                text = byte_label(e.value, fm.horizontalAdvance("4C '\\n'") < r.width() - 4)
                if fm.horizontalAdvance(text) < r.width() - 4:
                    p.setPen(QColor("#e6e9ef"))
                    p.drawText(r, Qt.AlignCenter, text)
                if bw / self.spp >= 7:          # room for each bit
                    cells = [(fs, e.start, "S", COL["start"])]
                    cells += [(e.start + i * bw, e.start + (i + 1) * bw,
                               str((e.value >> i) & 1), COL["data"])
                              for i in range(self.data_bits)]
                    cells.append((e.end, fe, "T", COL["stop"]))
                    for a, b, label, color in cells:
                        cr = QRectF(self.s2x(a) + 0.5, bits_top, self.s2x(b) - self.s2x(a) - 1, ch)
                        p.fillRect(cr, QColor(color))
                        if cr.width() >= fm.horizontalAdvance("0") + 2:
                            p.setPen(QColor("#e6e9ef"))
                            p.drawText(cr, Qt.AlignCenter, label)
            else:
                xa, xb = self.s2x(e.start), self.s2x(e.end)
                if xb < 0 or xa > w:
                    continue
                color = COL["brk"] if e.kind == "break" else COL["err"]
                tag = {"frame_error": "FE", "parity_error": "PE", "break": "BRK"}.get(e.kind, "?")
                r = QRectF(xa, bits_top, max(xb - xa, 2), ch)
                p.fillRect(r, QColor(color))
                if r.width() > fm.horizontalAdvance(tag) + 2:
                    p.setPen(QColor("#ffffff"))
                    p.drawText(r, Qt.AlignCenter, tag)
        p.setBrush(Qt.NoBrush)

    def _paint_markers(self, p: QPainter, w: int, h: int) -> None:
        p.setFont(self.small)
        if self.mark is not None:
            x = self.s2x(self.mark)
            if -10 <= x <= w + 10:
                c = QColor(COL["mark"])
                p.setPen(QPen(c, 1, Qt.DotLine))
                p.drawLine(QPointF(x, self.RULER_H), QPointF(x, h))
                p.setBrush(c)
                p.setPen(Qt.NoPen)
                p.drawPolygon(QPolygonF([QPointF(x - 5, self.RULER_H), QPointF(x + 5, self.RULER_H),
                                         QPointF(x, self.RULER_H + 7)]))
                p.setBrush(Qt.NoBrush)
        for name, s, color in (("A", self.cur_a, COL["a"]), ("B", self.cur_b, COL["b"])):
            if s is None:
                continue
            x = self.s2x(s)
            if -10 <= x <= w + 10:
                p.setPen(QPen(QColor(color), 1.2))
                p.drawLine(QPointF(x, self.RULER_H), QPointF(x, h))
                flag = QRectF(x - 8, self.RULER_H + 1, 16, 14)
                p.fillRect(flag, QColor(color))
                p.setPen(QColor("#111318"))
                p.drawText(flag, Qt.AlignCenter, name)
        if self.cur_a is not None and self.cur_b is not None:
            xa, xb = sorted((self.s2x(self.cur_a), self.s2x(self.cur_b)))
            dt = abs(self.cur_b - self.cur_a) / self.rate
            text = f"Δ {fmt_time(dt)}"
            fm = QFontMetrics(self.small)
            tw = fm.horizontalAdvance(text) + 10
            cx = min(max((xa + xb) / 2, tw / 2), w - tw / 2)
            r = QRectF(cx - tw / 2, 1, tw, self.RULER_H - 3)
            p.fillRect(r, QColor("#2b3140"))
            p.setPen(QColor(COL["a"]))
            p.drawText(r, Qt.AlignCenter, text)
        if self.hover is not None and self._drag is None:
            x = self.s2x(self.hover)
            p.setPen(QPen(QColor(COL["hover"]), 1, Qt.DashLine))
            p.drawLine(QPointF(x, self.RULER_H), QPointF(x, h))

    # ---------------------------------------------------------- mouse
    def _snapped(self, x: float) -> float:
        s = self.x2s(x)
        if self.snap and self.has_data():
            e = self.buf.nearest_edge(s, 8 * self.spp + 1)
            if e is not None:
                return float(e)
        return s

    def set_cursor(self, which: str, s: float | None) -> None:
        setattr(self, f"cur_{which}", s)
        self.update()
        self.cursorsChanged.emit(False)

    def clear_cursors(self) -> None:
        self.cur_a = self.cur_b = None
        self.update()
        self.cursorsChanged.emit(False)

    def measure_pulse(self, x: float) -> bool:
        if not self.has_data():
            return False
        s = self.x2s(x)
        radius = min(max(self.width() * self.spp, 20 * self.frame_guess), 20_000_000)
        pulse = self.buf.pulse_at(s, radius)
        if not pulse:
            return False
        self.cur_a, self.cur_b = float(pulse[0]), float(pulse[1])
        self.update()
        self.cursorsChanged.emit(True)
        return True

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self._drag = (e.x(), self.x0, False)
        elif e.button() == Qt.RightButton and self.has_data():
            self.set_cursor("b", self._snapped(e.x()))
            self.userInteracted.emit()

    def mouseMoveEvent(self, e) -> None:
        self.hover = self.x2s(e.x()) if self.has_data() else None
        self.hoverChanged.emit(self.hover)
        if self._drag and e.buttons() & Qt.LeftButton:
            x_start, x0, moved = self._drag
            dx = e.x() - x_start
            if moved or abs(dx) > 3:
                self._drag = (x_start, x0, True)
                self.setCursor(Qt.ClosedHandCursor)
                self.set_view(x0 - dx * self.spp, self.spp)
                self.userInteracted.emit()
                return
        self.update()

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.LeftButton and self._drag:
            moved = self._drag[2]
            self._drag = None
            self.unsetCursor()
            if not moved and self.has_data():
                self.set_cursor("a", self._snapped(e.x()))
                self.userInteracted.emit()

    def mouseDoubleClickEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self.measure_pulse(e.x())
            self.userInteracted.emit()

    def leaveEvent(self, _e) -> None:
        self.hover = None
        self.hoverChanged.emit(None)
        self.update()

    def wheelEvent(self, e) -> None:
        if not self.has_data():
            return
        dy, dx = e.angleDelta().y(), e.angleDelta().x()
        if e.modifiers() & Qt.ShiftModifier or abs(dx) > abs(dy):
            steps = (dx or dy) / 120
            self.set_view(self.x0 - steps * self.width() * self.spp * 0.15, self.spp)
        else:
            self.zoom(1.25 ** (-dy / 120), e.position().x())
        self.userInteracted.emit()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.viewChanged.emit()


# --------------------------------------------------------------------------

class PulseHistogram(QWidget):
    """How often each pulse width occurs. UART pulses are whole numbers of
    bits, so the bars bunch at 1, 2, 3 ... bit widths; the first bunch is
    one bit."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(80)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.counts: list[int] = []
        self.bin_w = 1.0
        self.unit: float | None = None
        self.rate = 1
        self.note = "no pulses"

    def set_data(self, lengths: list[int], unit: float | None, rate: int) -> None:
        self.unit, self.rate = unit, rate
        if not lengths:
            self.counts, self.note = [], "no pulses in view"
            self.update()
            return
        srt = sorted(lengths)
        xmax = unit * 11 if unit else srt[min(len(srt) - 1, int(len(srt) * 0.98))] * 1.1
        xmax = max(xmax, 4.0)
        nb = int(min(160, max(10, xmax)))
        self.bin_w = xmax / nb
        counts = [0] * nb
        for n in lengths:
            i = int(n / self.bin_w)
            if i < nb:
                counts[i] += 1
        self.counts = counts
        self.note = "" if unit else "no clear bit width"
        self.update()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        w, h = self.width(), self.height()
        p.fillRect(self.rect(), QColor(COL["bg"]))
        small = QFont(self.font())
        small.setPointSizeF(max(7.0, self.font().pointSizeF() * 0.8))
        lh = QFontMetrics(small).height()
        base = h - lh - 2
        if not self.counts:
            p.setPen(QColor(COL["muted"]))
            p.drawText(self.rect(), Qt.AlignCenter, self.note)
            return
        nb = len(self.counts)
        top = max(self.counts)
        bw = w / nb
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(COL["bar"]))
        for i, c in enumerate(self.counts):
            if c:
                bh = max(1.0, math.sqrt(c / top) * (base - lh))   # sqrt: small bunches stay visible
                p.drawRect(QRectF(i * bw, base - bh, max(bw - 0.5, 0.8), bh))
        p.setBrush(Qt.NoBrush)
        p.setFont(small)
        xmax = nb * self.bin_w
        if self.unit:
            for k in range(1, 11):
                x = k * self.unit / xmax * w
                if x > w:
                    break
                p.setPen(QPen(QColor(COL["mark"]), 1, Qt.DotLine))
                p.drawLine(QPointF(x, lh), QPointF(x, base))
                p.setPen(QColor(COL["mark"]))
                p.drawText(QRectF(x - 10, 0, 20, lh), Qt.AlignCenter, str(k))
        p.setPen(QColor(COL["muted"]))
        p.drawLine(0, base, w, base)
        p.drawText(QRectF(2, base + 1, 60, lh), Qt.AlignLeft, "0")
        p.drawText(QRectF(w - 90, base + 1, 88, lh), Qt.AlignRight,
                   fmt_time(xmax / self.rate))
        if self.note:
            p.drawText(QRectF(0, 0, w, lh), Qt.AlignCenter, self.note)


# --------------------------------------------------------------------------

class MeasurePanel(QWidget):
    useBaud = pyqtSignal(int)
    applyDetect = pyqtSignal(int, bool)
    detectRequested = pyqtSignal(str)       # 'visible' or 'all'

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("measurePanel")
        v = QVBoxLayout(self)
        v.setContentsMargins(10, 6, 10, 8)
        v.setSpacing(4)

        v.addWidget(self._title("Manual: cursors"))
        g = QGridLayout()
        g.setHorizontalSpacing(8)
        g.setVerticalSpacing(3)
        self.a_lbl, self.b_lbl, self.d_lbl = QLabel("—"), QLabel("—"), QLabel("—")
        for r, (name, lbl, color) in enumerate((("A", self.a_lbl, COL["a"]),
                                                 ("B", self.b_lbl, COL["b"]),
                                                 ("Δ", self.d_lbl, COL["text"]))):
            n = QLabel(name)
            n.setStyleSheet(f"color: {color}; font-weight: bold;")
            g.addWidget(n, r, 0)
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            g.addWidget(lbl, r, 1, 1, 2)
        g.addWidget(QLabel("Bits A→B"), 3, 0)
        self.bits = QSpinBox()
        self.bits.setRange(1, 100_000)
        self.bits.setToolTip("How many bit times lie between the cursors. For one "
                             "pulse of the shortest kind, that is 1.")
        self.bits.valueChanged.connect(self._recalc)
        g.addWidget(self.bits, 3, 1)
        self.use_btn = QPushButton("Use")
        self.use_btn.setToolTip("Put this baud rate in the UART settings")
        self.use_btn.setEnabled(False)
        self.use_btn.clicked.connect(self._use)
        g.addWidget(self.use_btn, 3, 2)
        self.baud_lbl = QLabel("Place cursors A and B")
        self.baud_lbl.setObjectName("bigValue")
        self.baud_lbl.setWordWrap(True)
        g.addWidget(self.baud_lbl, 4, 0, 1, 3)
        g.setColumnStretch(1, 1)
        v.addLayout(g)

        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        line.setObjectName("sep")
        v.addWidget(line)

        v.addWidget(self._title("Automatic: pulse widths in view"))
        self.hist = PulseHistogram()
        v.addWidget(self.hist, 1)
        self.hist_lbl = QLabel("")
        self.hist_lbl.setWordWrap(True)
        v.addWidget(self.hist_lbl)
        row = QHBoxLayout()
        self.det_vis = QPushButton("Detect (view)")
        self.det_vis.setToolTip("Measure baud rate and polarity from the visible signal, "
                                "then check by decoding it both ways")
        self.det_vis.clicked.connect(lambda: self.detectRequested.emit("visible"))
        self.det_all = QPushButton("Detect (all)")
        self.det_all.setToolTip("The same over the whole capture (first 20 M samples)")
        self.det_all.clicked.connect(lambda: self.detectRequested.emit("all"))
        row.addWidget(self.det_vis)
        row.addWidget(self.det_all)
        v.addLayout(row)
        row = QHBoxLayout()
        self.det_lbl = QLabel("")
        self.det_lbl.setWordWrap(True)
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._apply)
        row.addWidget(self.det_lbl, 1)
        row.addWidget(self.apply_btn)
        v.addLayout(row)

        self.rate = 1
        self.span: float | None = None
        self._baud: int | None = None
        self._detected: tuple[int, bool] | None = None

    @staticmethod
    def _title(text: str) -> QLabel:
        lab = QLabel(text.upper())
        lab.setObjectName("sectionTitle")
        return lab

    # -- manual
    def set_cursors(self, a: float | None, b: float | None, rate: int,
                    bit_guess: float | None = None) -> None:
        self.rate = rate
        self.a_lbl.setText(f"{a / rate:.6f} s" if a is not None else "—")
        self.b_lbl.setText(f"{b / rate:.6f} s" if b is not None else "—")
        if a is None or b is None or a == b:
            self.span = None
            self.d_lbl.setText("—")
        else:
            self.span = abs(b - a)
            self.d_lbl.setText(f"{fmt_time(self.span / rate)}  ({self.span:,.0f} samples)")
            if bit_guess:
                self.bits.blockSignals(True)
                self.bits.setValue(max(1, round(self.span / bit_guess)))
                self.bits.blockSignals(False)
        self._recalc()

    def _recalc(self) -> None:
        if not self.span:
            self.baud_lbl.setText("Click: cursor A · right-click: B · double-click: a pulse")
            self.use_btn.setEnabled(False)
            self._baud = None
            return
        n = self.bits.value()
        baud = su.baud_from_span(self.span, n, self.rate)
        std = su.snap_baud(baud)
        # cursors on edges are good to about +-1 sample each
        err = 100 / self.span
        acc = f"±{err:.1f} %" if err >= 0.1 else "±0.1 %"
        if std:
            off = (baud - std) / std * 100
            text = f"<b>{baud:,.0f} baud</b> ≈ {std} ({off:+.1f} %, {acc})"
        else:
            text = f"<b>{baud:,.0f} baud</b> ({acc}, not a standard rate)"
        if err > 2:
            text += "<br><span style='color:#e0a43a'>Span more bits for a closer reading.</span>"
        self.baud_lbl.setText(text)
        self._baud = std or int(round(baud))
        self.use_btn.setEnabled(True)
        self.use_btn.setText(f"Use {self._baud}")

    def _use(self) -> None:
        if self._baud:
            self.useBaud.emit(self._baud)

    # -- automatic
    def set_histogram(self, lengths: list[int], rate: int) -> None:
        unit = su.estimate_bit_width(lengths) if len(lengths) >= 10 else None
        self.hist.set_data(lengths, unit, rate)
        if unit:
            baud = rate / unit
            std = su.snap_baud(baud)
            extra = f" ≈ {std}" if std else ""
            warn = "  ·  too few samples per bit" if unit < 4 else ""
            self.hist_lbl.setText(f"1 bit ≈ {fmt_time(unit / rate)} ({unit:.2f} samples) "
                                  f"→ <b>{baud:,.0f} baud</b>{extra}{warn}")
        else:
            self.hist_lbl.setText("Not enough pulses in view to measure a bit width."
                                  if len(lengths) < 10 else "No clear bit width in view.")

    def set_busy(self, busy: bool) -> None:
        self.det_vis.setEnabled(not busy)
        self.det_all.setEnabled(not busy)
        if busy:
            self.det_lbl.setText("Detecting…")
            self.apply_btn.setEnabled(False)

    def show_detect(self, res: su.DetectResult | None, error: str = "") -> None:
        self.set_busy(False)
        if res is None or not res.ok:
            self._detected = None
            self.det_lbl.setText(error or (res.notes[0] if res and res.notes else "No result"))
            self.det_lbl.setToolTip(res.summary() if res else error)
            self.apply_btn.setEnabled(False)
            return
        self._detected = (res.baud, bool(res.invert))
        self.det_lbl.setText(f"<b>{res.baud} baud</b>, "
                             f"{'inverted' if res.invert else 'not inverted'}")
        self.det_lbl.setToolTip(res.summary())
        self.apply_btn.setEnabled(True)

    def _apply(self) -> None:
        if self._detected:
            self.applyDetect.emit(*self._detected)


# --------------------------------------------------------------------------

class WaveformPane(QWidget):
    """Header + waveform + measuring panel."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("waveformPane")
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.setMinimumHeight(330)

        head = QWidget()
        head.setObjectName("waveHeader")
        hl = QHBoxLayout(head)
        hl.setContentsMargins(10, 3, 6, 3)
        hl.setSpacing(6)
        title = QLabel("WAVEFORM")
        title.setObjectName("sectionTitle")
        self.chan_lbl = QLabel("")
        self.chan_lbl.setObjectName("mutedLabel")
        self.hover_lbl = QLabel("")
        self.hover_lbl.setObjectName("mutedLabel")
        self.hover_lbl.setMinimumWidth(120)
        hint = QLabel("wheel zoom · drag pan · click A · right-click B · double-click pulse")
        hint.setObjectName("hintLabel")
        self.snap = QCheckBox("Snap")
        self.snap.setToolTip("Snap cursors to the nearest edge")
        self.snap.setChecked(True)
        self.follow = QCheckBox("Follow")
        self.follow.setToolTip("Keep the newest samples in view while capturing")
        self.follow.setChecked(True)
        hl.addWidget(title)
        hl.addWidget(self.chan_lbl)
        hl.addSpacing(10)
        hl.addWidget(self.hover_lbl)
        hl.addStretch(1)
        hl.addWidget(hint)
        hl.addSpacing(8)
        hl.addWidget(self.snap)
        hl.addWidget(self.follow)
        self.view = WaveView()
        for text, tip, fn in (("−", "Zoom out", lambda: self.view.zoom(2.0)),
                              ("+", "Zoom in", lambda: self.view.zoom(0.5)),
                              ("Fit", "Show the whole capture", self.view.fit),
                              ("✕ Cursors", "Remove cursors A and B", self.view.clear_cursors),
                              ("?", "How to find the baud rate and polarity "
                                    "(docs/BAUD-AND-POLARITY.md)", self.open_guide)):
            b = QToolButton(text=text)
            b.setToolTip(tip)
            b.clicked.connect(fn)
            if text in ("−", "+", "Fit"):
                b.clicked.connect(lambda: self.follow.setChecked(False))
            hl.addWidget(b)
        v.addWidget(head)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self.view, 1)
        self.panel = MeasurePanel()
        scroll = QScrollArea()          # the panel scrolls rather than squashes
        scroll.setObjectName("measureScroll")
        scroll.setWidget(self.panel)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFixedWidth(340)
        body.addWidget(scroll)
        v.addLayout(body, 1)

        self.view.userInteracted.connect(lambda: self.follow.setChecked(False))
        self.view.hoverChanged.connect(self._hover)
        self.view.cursorsChanged.connect(self._cursors)
        self.snap.toggled.connect(lambda on: setattr(self.view, "snap", on))

        # the histogram follows the view, at most 4x a second
        self._hist_timer = QTimer(self)
        self._hist_timer.setSingleShot(True)
        self._hist_timer.timeout.connect(self._update_histogram)
        self.view.viewChanged.connect(lambda: self._hist_timer.isActive()
                                      or self._hist_timer.start(250))
        self.bit_samples: float | None = None

    def set_source(self, buf, rate, events, starts, cfg: su.UartConfig, channel_label: str) -> None:
        self.bit_samples = rate / cfg.baud
        self.chan_lbl.setText(f"{channel_label} · {su.format_rate(rate)}Sa/s · decoded at "
                              f"{cfg.baud} baud{', inverted' if cfg.invert else ''}")
        self.view.set_source(buf, rate, events, starts, cfg.data_bits, cfg.stop_bits,
                             self.bit_samples)

    @staticmethod
    def open_guide() -> None:
        guide = Path(__file__).resolve().parent / "docs" / "BAUD-AND-POLARITY.md"
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(guide)))

    def _hover(self, s) -> None:
        self.hover_lbl.setText(f"{s / self.view.rate:.6f} s" if s is not None else "")

    def _cursors(self, from_pulse: bool) -> None:
        v = self.view
        guess = self.bit_samples if from_pulse else None
        if from_pulse and self.bit_samples is None:
            guess = None
        self.panel.set_cursors(v.cur_a, v.cur_b, v.rate, guess)

    def _update_histogram(self) -> None:
        v = self.view
        if not v.has_data():
            self.panel.set_histogram([], v.rate)
            return
        s0, s1 = v.visible()
        if s1 - s0 > 3_000_000:                 # keep it quick: the middle 3 M samples
            mid = (s0 + s1) / 2
            s0, s1 = mid - 1_500_000, mid + 1_500_000
        runs = su.run_lengths(v.buf.get(s0, s1))
        self.panel.set_histogram([n for _, n in runs[1:-1]], v.rate)

    def visible_samples(self, max_samples: int = 20_000_000) -> bytes:
        s0, s1 = self.view.visible()
        if s1 - s0 > max_samples:
            mid = (s0 + s1) / 2
            s0, s1 = mid - max_samples / 2, mid + max_samples / 2
        return self.view.buf.get(s0, s1) if self.view.has_data() else b""
