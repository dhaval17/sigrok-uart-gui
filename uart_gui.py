#!/usr/bin/env python3
"""Graphical UART console for a sigrok logic analyzer.

Captures with sigrok-cli, decodes with sigrok's uart decoder, and shows the
console text (with timestamps), a hex dump, the waveform with the decoded
frames (where the baud rate can be measured by hand or automatically), and
the exact sigrok-cli commands. Sources: a live analyzer, a saved capture (.sr/.vcd/.bin), or a
demo replay that needs no hardware.

Needs Python 3, PyQt5 (sudo apt install python3-pyqt5) and sigrok-cli.
"""

from __future__ import annotations

import bisect
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from PyQt5.QtCore import (QEvent, QObject, QProcess, QSettings, QThread, QTimer, Qt,
                          pyqtSignal)
from PyQt5.QtGui import (QColor, QFont, QFontDatabase, QFontInfo, QIntValidator,
                         QKeySequence, QPalette, QSyntaxHighlighter,
                         QTextCharFormat, QTextCursor, QTextDocument)
from PyQt5.QtWidgets import (QAction, QApplication, QCheckBox, QComboBox,
                             QFileDialog, QFormLayout, QFrame, QHBoxLayout,
                             QLabel, QLineEdit, QMainWindow, QMessageBox,
                             QPlainTextEdit, QPushButton, QScrollArea,
                             QShortcut, QSizePolicy, QSpinBox, QSplitter,
                             QTabWidget, QToolBar, QToolButton, QVBoxLayout,
                             QWidget)

import sigrok_uart as su
from waveform import WaveformPane

APP_DIR = Path(__file__).resolve().parent
LOG_DIR = APP_DIR / "logs"
DEFAULT_DEMO_TEXT = APP_DIR / "examples" / "boot-log.txt"

SRC_DEVICE, SRC_FILE, SRC_DEMO = "Logic analyzer", "Capture file", "Demo replay"

# Dark theme -----------------------------------------------------------------
C = dict(window="#1e2027", panel="#23262e", base="#16181d", button="#2c3039",
         border="#343843", text="#d7dae0", muted="#8b919c", accent="#4c8dff",
         green="#2f8f57", red="#c0453f", amber="#e0a43a")

STYLE = """
QWidget { color: %(text)s; }
QMainWindow, QDialog, QMessageBox { background: %(window)s; }
QToolBar#mainToolbar { background: %(panel)s; border: none;
    border-bottom: 1px solid %(border)s; padding: 5px 8px; spacing: 6px; }
QToolBar QToolButton { padding: 5px 10px; border-radius: 5px; }
QToolBar QToolButton:hover { background: #343844; }
QToolBar QToolButton:checked { background: #30343e; }
QToolBar QToolButton:disabled { color: #5c616b; }
QToolButton#startButton { background: %(green)s; color: white; font-weight: bold;
    padding: 5px 18px; min-width: 70px; }
QToolButton#startButton:hover { background: #37a465; }
QToolButton#startButton[running="true"] { background: %(red)s; }
QToolButton#startButton[running="true"]:hover { background: #d4544d; }
QToolButton#startButton:disabled { background: #3a3f4a; color: #8b919c; }
QLabel#statePill { border-radius: 10px; padding: 3px 10px; font-weight: bold;
    font-size: 11px; background: #30343e; color: %(muted)s; }
QLabel#statePill[state="live"] { background: #1f4d33; color: #7ee2a8; }
QLabel#statePill[state="busy"] { background: #4d3d1f; color: %(amber)s; }
QLabel#warnBanner { background: #3d3220; color: #f3c46b; font-weight: bold;
    padding: 6px 12px; border-bottom: 1px solid #5a4a2a; }
QScrollArea#sidebarScroll, QWidget#sidebar { background: %(panel)s; }
QLabel#sectionTitle { color: %(muted)s; font-weight: bold; font-size: 11px;
    padding-top: 12px; padding-bottom: 2px; }
QComboBox, QLineEdit, QSpinBox { background: %(base)s; border: 1px solid %(border)s;
    border-radius: 4px; padding: 3px 6px; selection-background-color: %(accent)s; }
QComboBox:focus, QLineEdit:focus, QSpinBox:focus { border-color: %(accent)s; }
QComboBox:disabled, QLineEdit:disabled, QSpinBox:disabled { color: #6b707a; }
QComboBox QAbstractItemView { background: %(base)s; border: 1px solid %(border)s;
    selection-background-color: #2f3a52; }
QPushButton, QToolButton { background: %(button)s; border: 1px solid %(border)s;
    border-radius: 5px; padding: 4px 10px; }
QToolBar QToolButton { background: transparent; border: none; }
QPushButton:hover, QToolButton:hover { background: #353a45; }
QPushButton:pressed { background: #2a2e37; }
QPushButton:disabled, QToolButton:disabled { color: #5c616b; }
QCheckBox { spacing: 7px; }
QCheckBox::indicator { width: 14px; height: 14px; border: 1px solid #555b68;
    border-radius: 3px; background: %(base)s; }
QCheckBox::indicator:hover { border-color: %(accent)s; }
QCheckBox::indicator:checked { background: %(accent)s; border-color: %(accent)s;
    image: url(CHECK_SVG); }
QCheckBox::indicator:disabled { background: #2a2d35; border-color: #3a3f4a; }
QCheckBox::indicator:checked:disabled { background: #3b4a6b; }
QCheckBox:disabled { color: #6b707a; }
QTabWidget::pane { border: none; }
QTabBar { background: %(window)s; }
QTabBar::tab { background: transparent; color: %(muted)s; padding: 7px 16px;
    border: none; border-bottom: 2px solid transparent; }
QTabBar::tab:selected { color: %(text)s; border-bottom-color: %(accent)s; }
QTabBar::tab:hover { color: %(text)s; }
QPlainTextEdit#console { background: %(base)s; color: %(text)s; border: none;
    selection-background-color: #3d4b6b; }
QWidget#findBar { background: %(panel)s; border-top: 1px solid %(border)s; }
QSplitter::handle { background: %(border)s; }
QSplitter::handle:horizontal { width: 1px; }
QStatusBar { background: %(panel)s; color: %(muted)s; border-top: 1px solid %(border)s; }
QStatusBar QLabel { color: %(muted)s; padding: 0 6px; }
QScrollBar:vertical { background: transparent; width: 11px; margin: 0; }
QScrollBar:horizontal { background: transparent; height: 11px; margin: 0; }
QScrollBar::handle { background: #3a3f4a; border-radius: 4px; margin: 2px; }
QScrollBar::handle:hover { background: #4a505d; }
QScrollBar::handle:vertical { min-height: 30px; }
QScrollBar::handle:horizontal { min-width: 30px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: none; }
QWidget#waveHeader { background: %(panel)s; border-top: 1px solid %(border)s;
    border-bottom: 1px solid %(border)s; }
QWidget#measurePanel, QScrollArea#measureScroll { background: %(panel)s; }
QScrollArea#measureScroll { border-left: 1px solid %(border)s; }
QLabel#hintLabel { color: #6b707a; font-size: 11px; }
QLabel#mutedLabel { color: %(muted)s; }
QFrame#sep { color: %(border)s; background: %(border)s; max-height: 1px; border: none; }
QSplitter::handle:vertical { height: 1px; }
QToolTip { background: %(button)s; color: %(text)s; border: 1px solid %(border)s;
    padding: 4px; }
""" % C
STYLE = STYLE.replace("CHECK_SVG", (APP_DIR / "assets" / "check.svg").as_posix())


def apply_theme(app: QApplication) -> None:
    app.setStyle("Fusion")
    pal = QPalette()
    for role, color in (
        (QPalette.Window, C["window"]), (QPalette.WindowText, C["text"]),
        (QPalette.Base, C["base"]), (QPalette.AlternateBase, C["panel"]),
        (QPalette.Text, C["text"]), (QPalette.Button, C["button"]),
        (QPalette.ButtonText, C["text"]), (QPalette.ToolTipBase, C["button"]),
        (QPalette.ToolTipText, C["text"]), (QPalette.Highlight, C["accent"]),
        (QPalette.HighlightedText, "#ffffff"), (QPalette.Link, C["accent"]),
        (QPalette.PlaceholderText, "#6b707a"), (QPalette.BrightText, "#ffffff"),
    ):
        pal.setColor(role, QColor(color))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, QColor("#5c616b"))
    app.setPalette(pal)
    app.setStyleSheet(STYLE)


def fixed_font() -> QFont:
    f = QFontDatabase.systemFont(QFontDatabase.FixedFont)
    if not QFontInfo(f).fixedPitch():   # some platforms hand back a proportional font
        for family in ("DejaVu Sans Mono", "Ubuntu Mono", "Liberation Mono", "Monospace"):
            f = QFont(family)
            f.setStyleHint(QFont.TypeWriter)
            if QFontInfo(f).fixedPitch():
                break
    f.setPointSize(max(f.pointSize(), 10))
    return f


def fmt(color: str, bold: bool = False, background: str | None = None) -> QTextCharFormat:
    f = QTextCharFormat()
    f.setForeground(QColor(color))
    if bold:
        f.setFontWeight(QFont.Bold)
    if background:
        f.setBackground(QColor(background))
    return f


# --------------------------------------------------------------------------
# highlighting

class ConsoleHighlighter(QSyntaxHighlighter):
    RULES = [
        (re.compile(r"^\[\s*\+?\d+\.\d+\]"), fmt("#6b7280")),
        (re.compile(r"(?i)\b(error|errors|fail|failed|failure|fatal|panic|abort(ed)?|"
                    r"exception|timeout|not found)\b"), fmt("#ff6b6b", True)),
        (re.compile(r"(?i)\b(warn|warning)\b"), fmt("#f5b041", True)),
        (re.compile(r"(?i)\b(ok|done|success(ful)?|pass(ed)?)\b"), fmt("#6bd88a", True)),
        (re.compile(r"\b0x[0-9A-Fa-f]+\b"), fmt("#7fb4ff")),
        (re.compile(r"\u27e8(FE|PE|BRK|\?)\u27e9"), fmt("#ffffff", True, "#b03030")),
    ]
    HEX_RULES = [
        (re.compile(r"^\[\s*\d+\.\d+\]"), fmt("#6b7280")),
        (re.compile(r"(?<=\]  )[0-9A-F]{8}"), fmt("#7fb4ff")),
        (re.compile(r"\|.*\|$"), fmt("#c3e88d")),
    ]

    def __init__(self, doc: QTextDocument, hex_mode: bool = False) -> None:
        super().__init__(doc)
        self.rules = self.HEX_RULES if hex_mode else self.RULES
        self.search: re.Pattern | None = None
        self.search_fmt = fmt("#000000", False, "#ffd54f")

    def set_search(self, text: str) -> None:
        self.search = re.compile(re.escape(text), re.I) if text else None
        self.rehighlight()

    def highlightBlock(self, text: str) -> None:
        for rx, f in self.rules:
            for m in rx.finditer(text):
                self.setFormat(m.start(), m.end() - m.start(), f)
        if self.search:
            for m in self.search.finditer(text):
                self.setFormat(m.start(), m.end() - m.start(), self.search_fmt)


# --------------------------------------------------------------------------
# a capture session: sigrok-cli processes (and the demo signal generator)

def sigint(proc: subprocess.Popen | None) -> None:
    if proc and proc.poll() is None:
        try:
            proc.send_signal(signal.SIGINT)   # sigrok-cli stops cleanly on SIGINT
        except ProcessLookupError:
            pass


class Session(QObject):
    """One run, on background threads so a busy window never stalls the
    analyzer:

      analyzer -> sigrok-cli -O binary ─┐
      demo     -> python UART signal ───┴> raw buffer (waveform)
                                          [raw .bin file -> .sr at the end]
                                          sigrok-cli -i - (decoder) -> events
      file     -> sigrok-cli -i FILE (decoder) -> events

    Signals are emitted from worker threads; Qt queues them to the window.
    """

    events = pyqtSignal(list)
    log = pyqtSignal(str)
    finished = pyqtSignal(dict)

    def __init__(self, source: str, cfg: su.UartConfig, samplerate: int, *,
                 driver: str = "", path: str = "", raw_path: Path | None = None,
                 raw_buffer: su.RawBuffer | None = None,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.source, self.cfg, self.samplerate = source, cfg, samplerate
        self.driver, self.path, self.raw_path = driver, path, raw_path
        self.raw_buffer = raw_buffer
        self.decoder: subprocess.Popen | None = None
        self.capture: subprocess.Popen | None = None
        self.raw_file = None
        self.queue: queue.Queue = queue.Queue()
        self.samples_in = 0
        self.stopping = False
        self.errors: list[str] = []
        self._stop = threading.Event()
        self._done = False
        self._threads: list[threading.Thread] = []

    # -- helpers
    def _popen(self, cmd: list[str], name: str, stdin=subprocess.DEVNULL) -> subprocess.Popen:
        self.log.emit(f"$ {su.shell_join(cmd)}")
        p = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        self._thread(self._read_stderr, p, name)
        return p

    def _thread(self, fn, *args) -> threading.Thread:
        t = threading.Thread(target=fn, args=args, daemon=True)
        self._threads.append(t)
        t.start()
        return t

    def _read_stderr(self, p: subprocess.Popen, name: str) -> None:
        for raw in p.stderr:
            line = raw.decode(errors="replace").strip()
            if line:
                self.errors.append(line)
                self.log.emit(f"[{name}] {line}")

    # -- start
    def start(self) -> None:
        cfg = self.cfg
        piped = self.source != SRC_FILE
        try:
            if piped:
                cmd = su.decode_cmd(su.stdin_args(self.samplerate), cfg, channel="0")
                self.decoder = self._popen(cmd, "decoder", stdin=subprocess.PIPE)
            else:
                cmd = su.decode_cmd(su.file_args(self.path, self.samplerate), cfg)
                self.decoder = self._popen(cmd, "decoder")
            self._reader = self._thread(self._read_decoder)
            if piped:
                if self.raw_path:
                    self.raw_path.parent.mkdir(parents=True, exist_ok=True)
                    self.raw_file = open(self.raw_path, "wb")
                self._thread(self._write_decoder)
                if self.source == SRC_DEVICE:
                    self.capture = self._popen(
                        su.raw_capture_cmd(self.driver, self.samplerate, cfg.channel),
                        "capture", stdin=subprocess.PIPE)  # kept open: EOF may stop it
                    self._thread(self._read_capture)
                else:
                    self.log.emit(f"(demo: replaying {Path(self.path).name} as a "
                                  f"{su.DEMO_BAUD} baud, "
                                  f"{'inverted' if su.DEMO_INVERTED else 'normal'} UART "
                                  f"at {su.format_rate(self.samplerate)}Sa/s)")
                    self._thread(self._demo_loop, Path(self.path).read_bytes())
        except OSError as e:
            self.errors.append(str(e))
            self.log.emit(f"could not start sigrok-cli: {e}")
            self.stopping = True
            self._end_feed()
            QTimer.singleShot(0, lambda: self._finish())
            return
        self._thread(self._monitor)

    # -- data flow (worker threads)
    def _feed(self, data: bytes) -> None:
        self.samples_in += len(data)
        if self.raw_file:
            self.raw_file.write(data)
        if self.raw_buffer is not None:
            self.raw_buffer.append(data)
        self.queue.put(data)

    def _end_feed(self) -> None:
        if self.raw_file:
            self.raw_file.close()
            self.raw_file = None
        self.queue.put(None)

    def _read_capture(self) -> None:
        out = self.capture.stdout
        while True:
            b = out.read1(1 << 16)
            if not b:
                break
            self._feed(b)
        code = self.capture.wait()
        if not self.stopping:
            self.log.emit(f"(capture stopped by itself, exit code {code})")
        self._end_feed()

    def _demo_loop(self, text: bytes) -> None:
        gen = su.UartSignal(text, self.samplerate)
        t0 = time.monotonic()
        while not self._stop.is_set():
            due = int((time.monotonic() - t0) * self.samplerate) - self.samples_in
            due = min(due, self.samplerate // 2)   # catch up at most 0.5 s at once
            if due > 0:
                self._feed(gen.read(due))
            self._stop.wait(0.02)
        self._end_feed()

    def _write_decoder(self) -> None:
        """Feeds the decoder from a queue, so a slow decoder never holds up
        the capture (it catches up from memory)."""
        stdin = self.decoder.stdin
        broken = False
        while True:
            data = self.queue.get()
            if data is None:
                break
            if broken:
                continue
            try:
                stdin.write(data)
                stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                broken = True        # decoder died; keep draining the queue
        try:
            stdin.close()
        except (BrokenPipeError, OSError):
            pass

    def _read_decoder(self) -> None:
        parser = su.AnnotationParser()
        out = self.decoder.stdout
        while True:
            b = out.read1(1 << 16)
            if not b:
                break
            evs = parser.feed(b)
            if evs:
                self.events.emit(evs)
        evs = parser.flush()
        if evs:
            self.events.emit(evs)

    def _monitor(self) -> None:
        code = self.decoder.wait()
        self._reader.join()
        # decoder gone: make sure the feeding side stops too
        self._stop.set()
        if self.capture and self.capture.poll() is None:
            sigint(self.capture)
            try:
                self.capture.wait(5)
            except subprocess.TimeoutExpired:
                self.capture.kill()
        self.log.emit(f"(decoder exited, code {code})")
        extra = {}
        if self.raw_path:
            for t in self._threads:          # the raw file is closed by the feeder
                if t is not threading.current_thread():
                    t.join(5)
            if self.raw_path.exists() and self.raw_path.stat().st_size:
                sr = self.raw_path.with_suffix(".sr")
                name = "D0" if self.source == SRC_DEMO else self.cfg.channel
                cmd = su.to_sr_cmd(self.raw_path, self.samplerate, sr, name)
                self.log.emit(f"$ {su.shell_join(cmd)}")
                r = subprocess.run(cmd, capture_output=True)
                if r.returncode == 0 and sr.exists():
                    self.raw_path.unlink(missing_ok=True)
                    self.log.emit(f"(saved raw capture: {sr})")
                    extra["sr_path"] = str(sr)
                else:
                    self.log.emit(f"(could not convert; raw samples kept in {self.raw_path})")
        self._finish(**extra)

    # -- stop (GUI thread)
    def stop(self) -> None:
        if self.stopping or self._done:
            return
        self.stopping = True
        if self.source == SRC_DEMO:
            self._stop.set()                 # feeder ends -> decoder drains -> exits
        elif self.source == SRC_DEVICE:
            sigint(self.capture)             # same, once the capture has flushed
        else:
            sigint(self.decoder)
        QTimer.singleShot(5000, self._force_kill)

    def _force_kill(self) -> None:
        for p in (self.capture, self.decoder):
            if p and p.poll() is None:
                self.log.emit("(sigrok-cli did not stop on SIGINT; killing it)")
                p.kill()

    def _finish(self, **extra) -> None:
        if self._done:
            return
        self._done = True
        self.finished.emit({"user_stop": self.stopping, "errors": self.errors, **extra})


# --------------------------------------------------------------------------
# background jobs (scan, detect)

class Job(QThread):
    result = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, fn, parent=None) -> None:
        super().__init__(parent)
        self.fn = fn

    def run(self) -> None:
        try:
            self.result.emit(self.fn())
        except Exception as e:  # shown to the user
            self.failed.emit(str(e) or type(e).__name__)


# --------------------------------------------------------------------------
# main window

class MainWindow(QMainWindow):
    TS_MODES = [("Since start", "abs"), ("Since previous line", "delta"), ("Off", "off")]
    CAPTURE_EXTS = (".sr", ".vcd", ".bin", ".raw")

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("sigrok UART console")
        self.settings = QSettings("sigrok-uart-gui", "sigrok-uart-gui")
        self.session: Session | None = None
        self.job: Job | None = None
        self.pending: list[su.Event] = []
        self.all_events: list[su.Event] = []
        self.event_starts: list[int] = []        # parallel to all_events, for lookups
        self.raw = su.RawBuffer(cap=100_000_000)  # raw samples for the waveform
        self.loader: Job | None = None
        self.rate_for_ts = 1
        self.devices: list[su.Device] = []
        self.last_sr: str | None = None
        self.log_file = None
        self.started_at = 0.0
        self.got_new = False
        self._rate_mark = (0.0, 0)
        self.byte_rate = 0.0

        self._build_ui()
        self._load_settings()
        self._source_changed()
        self.clear()
        self._set_state("idle")
        self.setAcceptDrops(True)

        self.render_timer = QTimer(self)
        self.render_timer.timeout.connect(self._render_pending)
        self.render_timer.start(50)

        if not su.have_sigrok():
            self._log("sigrok-cli not found: install it with ./install.sh")
            QTimer.singleShot(0, lambda: QMessageBox.warning(
                self, "sigrok-cli missing",
                "sigrok-cli is not installed.\n\nRun ./install.sh (or "
                "sudo apt install sigrok-cli sigrok-firmware-fx2lafw)."))
        elif self.source.currentText() == SRC_DEVICE:
            QTimer.singleShot(0, self.scan)

    # ---------------------------------------------------------------- UI
    @staticmethod
    def _section(title: str) -> QLabel:
        lab = QLabel(title.upper())
        lab.setObjectName("sectionTitle")
        return lab

    @staticmethod
    def _form() -> QFormLayout:
        f = QFormLayout()
        f.setContentsMargins(0, 2, 0, 6)
        f.setHorizontalSpacing(10)
        f.setVerticalSpacing(6)
        f.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        f.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        return f

    def _build_ui(self) -> None:
        # ---- toolbar
        tb = QToolBar("Main")
        tb.setObjectName("mainToolbar")
        tb.setMovable(False)
        tb.setFloatable(False)
        tb.setContextMenuPolicy(Qt.PreventContextMenu)
        self.addToolBar(Qt.TopToolBarArea, tb)

        self.sidebar_act = QAction("☰", self, checkable=True, checked=True)
        self.sidebar_act.setToolTip("Show / hide settings (Ctrl+B)")
        self.sidebar_act.setShortcut(QKeySequence("Ctrl+B"))
        self.sidebar_act.toggled.connect(lambda on: self.sidebar_scroll.setVisible(on))
        tb.addAction(self.sidebar_act)

        self.start_btn = QToolButton()
        self.start_btn.setObjectName("startButton")
        self.start_btn.setShortcut(QKeySequence("F5"))
        self.start_btn.setToolTip("Start / stop (F5)")
        self.start_btn.clicked.connect(self.toggle)
        tb.addWidget(self.start_btn)
        tb.addSeparator()

        def action(text, tip, slot, key=None):
            a = QAction(text, self)
            a.setToolTip(tip)
            a.triggered.connect(slot)
            if key:
                a.setShortcut(QKeySequence(key))
            tb.addAction(a)
            return a

        action("Clear", "Clear the console (Ctrl+L)", self.clear, "Ctrl+L")
        action("Save text…", "Save the console text (Ctrl+S)", self.save_text, QKeySequence.Save)
        action("Open capture…", "Decode a saved .sr / .vcd / .bin capture (Ctrl+O)",
               self.open_capture, QKeySequence.Open)
        self.pv_act = action("PulseView", "Open the last saved capture in PulseView",
                             self.open_pulseview)
        self.pv_act.setEnabled(False)
        tb.addSeparator()
        self.wave_act = QAction("Waveform", self, checkable=True, checked=True)
        self.wave_act.setToolTip("Show / hide the waveform (Ctrl+J)")
        self.wave_act.setShortcut(QKeySequence("Ctrl+J"))
        self.wave_act.toggled.connect(lambda on: self.wave.setVisible(on))
        tb.addAction(self.wave_act)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)
        self.state_pill = QLabel()
        self.state_pill.setObjectName("statePill")
        tb.addWidget(self.state_pill)

        # ---- sidebar
        side = QWidget()
        side.setObjectName("sidebar")
        sv = QVBoxLayout(side)
        sv.setContentsMargins(14, 6, 14, 12)
        sv.setSpacing(2)

        sv.addWidget(self._section("Source"))
        f = self._form()
        self.source = QComboBox()
        self.source.addItems([SRC_DEVICE, SRC_FILE, SRC_DEMO])
        self.source.currentTextChanged.connect(self._source_changed)
        f.addRow("Read from", self.source)

        self.device = QComboBox()
        self.device.setMinimumContentsLength(14)
        self.device.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.device.currentIndexChanged.connect(self._device_changed)
        self.scan_btn = QToolButton(text="Scan")
        self.scan_btn.setToolTip("Look for analyzers again")
        self.scan_btn.clicked.connect(self.scan)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.device, 1)
        row.addWidget(self.scan_btn)
        self.device_label = QLabel("Analyzer")
        self.device_row = QWidget()
        self.device_row.setLayout(row)
        f.addRow(self.device_label, self.device_row)

        self.path = QLineEdit()
        self.path.editingFinished.connect(self._path_changed)
        browse = QToolButton(text="…")
        browse.setToolTip("Browse")
        browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.path, 1)
        row.addWidget(browse)
        self.path_label = QLabel("File")
        self.path_row = QWidget()
        self.path_row.setLayout(row)
        f.addRow(self.path_label, self.path_row)

        self.samplerate = QComboBox()
        self.samplerate.setEditable(True)
        self.samplerate.addItems(su.FX2_SAMPLERATES)
        self.samplerate.setToolTip("At least 8x the baud rate: 1m is plenty for 115200.")
        self.samplerate_label = QLabel("Sample rate")
        f.addRow(self.samplerate_label, self.samplerate)
        self.record_raw = QCheckBox("Save raw samples (.sr)")
        self.record_raw.setToolTip("Keep the raw signal while decoding, as a .sr file in "
                                   "logs/ that PulseView can open")
        f.addRow("", self.record_raw)
        sv.addLayout(f)

        sv.addWidget(self._section("UART"))
        f = self._form()
        self.channel = QComboBox()
        self.channel.setEditable(True)
        self.channel.addItems([f"D{i}" for i in range(8)])
        f.addRow("Channel", self.channel)
        self.baud = QComboBox()
        self.baud.setEditable(True)
        self.baud.addItems([str(b) for b in su.STANDARD_BAUDS])
        self.baud.setValidator(QIntValidator(50, 50_000_000, self))
        f.addRow("Baud", self.baud)
        frame = QHBoxLayout()
        frame.setSpacing(4)
        self.data_bits = QComboBox()
        self.data_bits.addItems(su.DATA_BITS)
        self.parity = QComboBox()
        self.parity.addItems(su.PARITIES)
        self.stop_bits = QComboBox()
        self.stop_bits.addItems(su.STOP_BITS)
        for w, tip in ((self.data_bits, "Data bits"), (self.parity, "Parity"),
                       (self.stop_bits, "Stop bits")):
            w.setToolTip(tip)
            frame.addWidget(w, 1)
        f.addRow("Frame", frame)
        self.invert = QCheckBox("Inverted (idles low)")
        self.invert.setToolTip("A normal TTL UART idles high. Tick this when the line idles "
                               "near 0 V.")
        f.addRow("", self.invert)
        drow = QHBoxLayout()
        self.detect_btn = QPushButton("Auto-detect")
        self.detect_btn.setToolTip("Capture raw samples, measure the bit width and the "
                                   "idle level, then test-decode both polarities.")
        self.detect_btn.clicked.connect(self.auto_detect)
        self.detect_secs = QSpinBox()
        self.detect_secs.setRange(1, 60)
        self.detect_secs.setSuffix(" s")
        self.detect_secs.setToolTip("How long to capture from the analyzer")
        drow.addWidget(self.detect_btn, 1)
        drow.addWidget(self.detect_secs)
        f.addRow("", drow)
        sv.addLayout(f)

        sv.addWidget(self._section("Display"))
        f = self._form()
        self.ts_mode = QComboBox()
        for label, mode in self.TS_MODES:
            self.ts_mode.addItem(label, mode)
        self.ts_mode.setToolTip("'Since previous line' shows how long each step of a "
                                "boot took")
        self.ts_mode.currentIndexChanged.connect(self._rerender)
        f.addRow("Timestamps", self.ts_mode)
        self.show_err = QCheckBox("Decode errors inline")
        self.show_err.setToolTip("Mark frame errors ⟨FE⟩, parity errors ⟨PE⟩ and breaks ⟨BRK⟩")
        self.show_err.toggled.connect(self._rerender)
        self.wrap = QCheckBox("Wrap long lines")
        self.wrap.toggled.connect(self._apply_wrap)
        self.autoscroll = QCheckBox("Auto-scroll")
        self.save_log = QCheckBox("Log text to logs/")
        for w in (self.show_err, self.wrap, self.autoscroll, self.save_log):
            f.addRow("", w)
        sv.addLayout(f)
        sv.addStretch(1)

        self.sidebar_scroll = QScrollArea()
        self.sidebar_scroll.setObjectName("sidebarScroll")
        self.sidebar_scroll.setWidget(side)
        self.sidebar_scroll.setWidgetResizable(True)
        self.sidebar_scroll.setFrameShape(QFrame.NoFrame)
        self.sidebar_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # never narrower than the settings need (scrolling sideways is off)
        self.sidebar_scroll.setMinimumWidth(side.minimumSizeHint().width() + 14)

        # ---- views
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.console = self._text_view()
        self.console.setPlaceholderText(
            "Press Start (F5) to begin.\n\n"
            "• Logic analyzer: wire GND to GND and D0 to the device's TX, then power "
            "the device on.\n"
            "• No hardware? Choose Demo replay, or drop a .sr capture here.")
        self.hexview = self._text_view()
        self.siglog = self._text_view()
        self.hl = ConsoleHighlighter(self.console.document())
        self.hex_hl = ConsoleHighlighter(self.hexview.document(), hex_mode=True)

        console_page = QWidget()
        cv = QVBoxLayout(console_page)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(0)
        self.warn_label = QLabel()
        self.warn_label.setObjectName("warnBanner")
        self.warn_label.setWordWrap(True)
        self.warn_label.hide()
        cv.addWidget(self.warn_label)
        cv.addWidget(self.console, 1)
        findbar = QWidget()
        findbar.setObjectName("findBar")
        find = QHBoxLayout(findbar)
        find.setContentsMargins(8, 4, 8, 4)
        self.find_edit = QLineEdit(placeholderText="Find (Ctrl+F)")
        self.find_edit.setClearButtonEnabled(True)
        self.find_edit.textChanged.connect(self._search_changed)
        self.find_edit.returnPressed.connect(lambda: self.find(False))
        prev_b = QToolButton(text="▲")
        prev_b.setToolTip("Previous (Shift+F3)")
        prev_b.clicked.connect(lambda: self.find(True))
        next_b = QToolButton(text="▼")
        next_b.setToolTip("Next (F3)")
        next_b.clicked.connect(lambda: self.find(False))
        self.find_count = QLabel()
        self.find_count.setMinimumWidth(70)
        find.addWidget(self.find_edit, 1)
        find.addWidget(prev_b)
        find.addWidget(next_b)
        find.addWidget(self.find_count)
        cv.addWidget(findbar)

        self.tabs.addTab(console_page, "Console")
        self.tabs.addTab(self.hexview, "Hex")
        self.tabs.addTab(self.siglog, "sigrok-cli")

        self.wave = WaveformPane()
        self.wave.panel.useBaud.connect(self._use_baud)
        self.wave.panel.applyDetect.connect(self._apply_detect)
        self.wave.panel.detectRequested.connect(self._wave_detect)
        self.vsplit = QSplitter(Qt.Vertical)
        self.vsplit.addWidget(self.tabs)
        self.vsplit.addWidget(self.wave)
        self.vsplit.setCollapsible(0, False)
        self.vsplit.setStretchFactor(0, 3)
        self.vsplit.setStretchFactor(1, 2)
        self.vsplit.setSizes([380, 400])
        for view in (self.console, self.hexview):
            view.viewport().installEventFilter(self)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.addWidget(self.sidebar_scroll)
        self.splitter.addWidget(self.vsplit)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setCollapsible(1, False)
        self.splitter.setSizes([340, 900])
        self.setCentralWidget(self.splitter)

        self.status_line = QLabel()
        self.statusBar().addPermanentWidget(self.status_line)

        QShortcut(QKeySequence.Find, self, lambda: (self.tabs.setCurrentIndex(0),
                                                     self.find_edit.setFocus(),
                                                     self.find_edit.selectAll()))
        QShortcut(QKeySequence("F3"), self, lambda: self.find(False))
        QShortcut(QKeySequence("Shift+F3"), self, lambda: self.find(True))
        QShortcut(QKeySequence.ZoomIn, self, lambda: self._zoom(1))
        QShortcut(QKeySequence("Ctrl+="), self, lambda: self._zoom(1))
        QShortcut(QKeySequence.ZoomOut, self, lambda: self._zoom(-1))
        QShortcut(QKeySequence("Ctrl+0"), self, lambda: self._zoom(0))

        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self._update_status)
        self.status_timer.start(500)

    def _text_view(self) -> QPlainTextEdit:
        v = QPlainTextEdit(readOnly=True)
        v.setObjectName("console")
        v.setFont(fixed_font())
        v.setFrameShape(QFrame.NoFrame)
        v.setMaximumBlockCount(500_000)
        v.setUndoRedoEnabled(False)
        v.setLineWrapMode(QPlainTextEdit.NoWrap)
        return v

    def _views(self) -> tuple[QPlainTextEdit, ...]:
        return (self.console, self.hexview, self.siglog)

    def _ts_mode(self) -> str:
        return self.ts_mode.currentData() or "abs"

    def _apply_wrap(self, on: bool) -> None:
        mode = QPlainTextEdit.WidgetWidth if on else QPlainTextEdit.NoWrap
        self.console.setLineWrapMode(mode)
        self.siglog.setLineWrapMode(mode)

    def _zoom(self, step: int) -> None:
        size = self.font_size + step if step else fixed_font().pointSize()
        self._set_font_size(size)

    def _set_font_size(self, size: int) -> None:
        self.font_size = max(6, min(int(size), 40))
        for v in self._views():
            f = v.font()
            f.setPointSize(self.font_size)
            v.setFont(f)

    def _set_state(self, state: str) -> None:
        """idle / running / stopping / detecting: toolbar button and pill."""
        text = {"idle": "▶  Start", "running": "■  Stop", "stopping": "Stopping…",
                "detecting": "▶  Start"}[state]
        self.start_btn.setText(text)
        self.start_btn.setEnabled(state in ("idle", "running"))
        self.start_btn.setProperty("running", state in ("running", "stopping"))
        self.start_btn.style().unpolish(self.start_btn)
        self.start_btn.style().polish(self.start_btn)
        live = {SRC_DEVICE: "CAPTURING", SRC_FILE: "DECODING", SRC_DEMO: "DEMO"}
        pill = {"idle": ("IDLE", "idle"),
                "running": (live.get(self.source.currentText(), "RUNNING"), "live"),
                "stopping": ("STOPPING", "busy"),
                "detecting": ("DETECTING", "busy")}[state]
        self.state_pill.setText("●  " + pill[0])
        self.state_pill.setProperty("state", pill[1])
        self.state_pill.style().unpolish(self.state_pill)
        self.state_pill.style().polish(self.state_pill)

    # ---------------------------------------------------------- settings
    def _load_settings(self) -> None:
        s = self.settings
        self.file_path = s.value("file_path", "")      # before source: its signal uses them
        self.demo_path = s.value("demo_path", str(DEFAULT_DEMO_TEXT))
        self.source.setCurrentText(s.value("source", SRC_DEVICE))
        self.samplerate.setCurrentText(s.value("samplerate", "1m"))
        self.channel.setCurrentText(s.value("channel", "D0"))
        self.baud.setCurrentText(str(s.value("baud", 115200)))
        self.invert.setChecked(s.value("invert", True, type=bool))
        self.data_bits.setCurrentText(s.value("data_bits", "8"))
        self.parity.setCurrentText(s.value("parity", "none"))
        self.stop_bits.setCurrentText(s.value("stop_bits", "1.0"))
        i = self.ts_mode.findData(s.value("ts_mode", "abs"))
        self.ts_mode.setCurrentIndex(max(i, 0))
        self.show_err.setChecked(s.value("inline_errors", True, type=bool))
        self.wrap.setChecked(s.value("wrap", False, type=bool))
        self.autoscroll.setChecked(s.value("autoscroll", True, type=bool))
        self.save_log.setChecked(s.value("save_log", True, type=bool))
        self.record_raw.setChecked(s.value("record_raw", False, type=bool))
        self.detect_secs.setValue(int(s.value("detect_secs", 5)))
        self.sidebar_act.setChecked(s.value("sidebar", True, type=bool))
        self.wave_act.setChecked(s.value("waveform", True, type=bool))
        self._set_font_size(int(s.value("font_size", fixed_font().pointSize())))
        geo = s.value("geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        else:
            self.resize(1200, 760)
        split = s.value("splitter")
        if split is not None:
            self.splitter.restoreState(split)
        vsplit = s.value("vsplit")
        if vsplit is not None:
            self.vsplit.restoreState(vsplit)

    def _save_settings(self) -> None:
        s = self.settings
        self._remember_path()
        for key, val in (
            ("source", self.source.currentText()),
            ("samplerate", self.samplerate.currentText()),
            ("channel", self.channel.currentText()),
            ("baud", self.baud.currentText()),
            ("invert", self.invert.isChecked()),
            ("data_bits", self.data_bits.currentText()),
            ("parity", self.parity.currentText()),
            ("stop_bits", self.stop_bits.currentText()),
            ("ts_mode", self._ts_mode()),
            ("inline_errors", self.show_err.isChecked()),
            ("wrap", self.wrap.isChecked()),
            ("autoscroll", self.autoscroll.isChecked()),
            ("save_log", self.save_log.isChecked()),
            ("record_raw", self.record_raw.isChecked()),
            ("detect_secs", self.detect_secs.value()),
            ("sidebar", self.sidebar_act.isChecked()),
            ("waveform", self.wave_act.isChecked()),
            ("vsplit", self.vsplit.saveState()),
            ("font_size", self.font_size),
            ("file_path", self.file_path),
            ("demo_path", self.demo_path),
            ("geometry", self.saveGeometry()),
            ("splitter", self.splitter.saveState()),
        ):
            s.setValue(key, val)

    def closeEvent(self, e) -> None:
        if self.session:
            self.session.stop()
        self._save_settings()
        super().closeEvent(e)

    # ---------------------------------------------------- drag and drop
    def _dropped_path(self, e) -> str | None:
        urls = e.mimeData().urls() if e.mimeData().hasUrls() else []
        if len(urls) == 1 and urls[0].isLocalFile():
            p = urls[0].toLocalFile()
            if p.lower().endswith(self.CAPTURE_EXTS + (".txt", ".log")):
                return p
        return None

    def dragEnterEvent(self, e) -> None:
        if not self.session and self._dropped_path(e):
            e.acceptProposedAction()

    def dropEvent(self, e) -> None:
        p = self._dropped_path(e)
        if p and not self.session:
            e.acceptProposedAction()
            if p.lower().endswith(self.CAPTURE_EXTS):
                self.load_capture(p)
            else:   # a text file: replay it as a demo signal
                self.source.setCurrentText(SRC_DEMO)
                self.path.setText(p)
                self._remember_path()
                self.statusBar().showMessage(f"Demo replay will use {Path(p).name}: press Start")

    def open_capture(self) -> None:
        if self.session:
            return
        fn, _ = QFileDialog.getOpenFileName(
            self, "Open capture", self.file_path or str(LOG_DIR),
            "Captures (*.sr *.vcd *.bin *.raw);;All files (*)")
        if fn:
            self.load_capture(fn)

    def load_capture(self, path: str) -> None:
        """Switch to the Capture file source and decode `path` right away."""
        self.source.setCurrentText(SRC_FILE)
        self.path.setText(path)
        self._path_changed()
        self.start()

    # ------------------------------------------------------ source panel
    def _remember_path(self) -> None:
        src = getattr(self, "_shown_source", None)
        if src == SRC_FILE:
            self.file_path = self.path.text()
        elif src == SRC_DEMO:
            self.demo_path = self.path.text()

    def _source_changed(self, *_):
        self._remember_path()
        src = self.source.currentText()
        self._shown_source = src
        dev, fil, demo = src == SRC_DEVICE, src == SRC_FILE, src == SRC_DEMO
        for w in (self.device_row, self.device_label):
            w.setVisible(dev)
        for w in (self.path_row, self.path_label):
            w.setVisible(not dev)
        self.path_label.setText("Capture" if fil else "Text file")
        self.path.setPlaceholderText(".sr, .vcd or raw .bin capture" if fil
                                     else "any text file")
        self.path.setText(self.file_path if fil else self.demo_path if demo else "")
        self.record_raw.setVisible(not fil)
        self.samplerate.setEnabled(not fil or self.path.text().lower().endswith((".bin", ".raw")))
        self.samplerate_label.setText("Sample rate" if not fil else "Rate (.bin only)")
        self.detect_secs.setVisible(dev)
        self.channel.setEnabled(not demo)
        if demo:
            self.channel.setCurrentText("D0")
            self.samplerate.setEnabled(True)
        if fil:
            self._path_changed()
        if dev and not self.devices and su.have_sigrok() and self.isVisible():
            self.scan()

    def _browse(self) -> None:
        if self.source.currentText() == SRC_FILE:
            fn, _ = QFileDialog.getOpenFileName(
                self, "Open capture", self.path.text() or str(LOG_DIR),
                "Captures (*.sr *.vcd *.bin *.raw);;All files (*)")
        else:
            fn, _ = QFileDialog.getOpenFileName(
                self, "Text to replay", self.path.text() or str(APP_DIR / "examples"),
                "Text (*.txt *.log);;All files (*)")
        if fn:
            self.path.setText(fn)
            self._path_changed()

    def _path_changed(self) -> None:
        self._remember_path()
        if self.source.currentText() != SRC_FILE:
            return
        p = self.path.text().strip()
        is_bin = p.lower().endswith((".bin", ".raw"))
        self.samplerate.setEnabled(is_bin)
        if not p or not Path(p).is_file() or not su.have_sigrok():
            return
        try:
            rate = su.parse_rate(self.samplerate.currentText()) if is_bin else None
            file_rate, chans = su.file_info(p, rate)
        except Exception as e:
            self._log(f"cannot read {p}: {e}")
            return
        if file_rate and not is_bin:
            self.samplerate.setCurrentText(su.format_rate(file_rate))
        if chans:
            cur = self.channel.currentText()
            self.channel.clear()
            self.channel.addItems(chans)
            self.channel.setCurrentText(cur if cur in chans else chans[0])
        self._log(f"{Path(p).name}: {su.format_rate(file_rate or 0)}Sa/s, "
                  f"channels {' '.join(chans)}")

    def scan(self) -> None:
        if self.job and self.job.isRunning():
            return
        self.scan_btn.setEnabled(False)
        self.device.clear()
        self.device.addItem("scanning…")
        self._log(f"$ {su.SIGROK_CLI} --scan")
        self.job = Job(su.scan_devices, self)
        self.job.result.connect(self._scanned)
        self.job.failed.connect(lambda e: (self._log(f"scan failed: {e}"), self._scanned([])))
        self.job.start()

    def _scanned(self, devices: list) -> None:
        self.scan_btn.setEnabled(True)
        # the demo driver is not a UART source; the Demo replay source is
        self.devices = [d for d in devices if d.driver != "demo"]
        self.device.clear()
        for d in self.devices:
            self.device.addItem(f"{d.description}  ({d.spec})", d.spec)
            self._log(f"found {d.spec}: {d.description}")
        if not self.devices:
            self.device.addItem("no analyzer found — plug it in, then Scan", "")
            self._log("no analyzer found (only the demo driver, if anything)")
        self._device_changed()

    def _device_changed(self, *_):
        i = self.device.currentIndex()
        if 0 <= i < len(self.devices):
            chans = [c for c in self.devices[i].channels if not c.startswith("A")]
            if chans:
                cur = self.channel.currentText()
                self.channel.clear()
                self.channel.addItems(chans)
                self.channel.setCurrentText(cur if cur in chans else chans[0])

    # --------------------------------------------------------- run / stop
    def _cfg(self) -> su.UartConfig:
        return su.UartConfig(
            channel=self.channel.currentText().strip() or "D0",
            baud=int(self.baud.currentText() or 115200),
            invert=self.invert.isChecked(),
            data_bits=int(self.data_bits.currentText()),
            parity=self.parity.currentText(),
            stop_bits=float(self.stop_bits.currentText()))

    def toggle(self) -> None:
        if self.session:
            self._set_state("stopping")
            self.session.stop()
        else:
            self.start()

    def start(self) -> None:
        if not su.have_sigrok():
            QMessageBox.warning(self, "sigrok-cli missing", "Install sigrok-cli first (./install.sh).")
            return
        src = self.source.currentText()
        try:
            cfg = self._cfg()
            rate = su.parse_rate(self.samplerate.currentText())
        except ValueError as e:
            QMessageBox.warning(self, "Settings", str(e))
            return
        driver = path = ""
        if src == SRC_DEVICE:
            driver = self.device.currentData() or ""
            if not driver:
                QMessageBox.information(self, "No analyzer",
                                        "No analyzer selected. Plug it in and press Scan.")
                return
            busy = su.busy_analyzer_users()
            if busy:
                QMessageBox.warning(self, "Analyzer busy",
                                    f"{' and '.join(busy)} is already running and probably "
                                    "holds the analyzer. Stop it first.")
                return
        else:
            path = self.path.text().strip()
            if not Path(path).is_file():
                QMessageBox.warning(self, "File", f"File not found:\n{path}")
                return
            if src == SRC_FILE:
                is_bin = path.lower().endswith((".bin", ".raw"))
                file_rate, chans = su.file_info(path, rate if is_bin else None)
                rate = file_rate or rate
                if chans and cfg.channel not in chans:
                    QMessageBox.warning(self, "Channel", f"Channel {cfg.channel} is not in "
                                        f"this file. It has: {' '.join(chans)}")
                    return
        if rate < 4 * cfg.baud:
            QMessageBox.warning(self, "Sample rate too low",
                                f"{su.format_rate(rate)}Sa/s is under 4 samples per bit at "
                                f"{cfg.baud} baud. Use at least "
                                f"{su.format_rate(cfg.baud * 8)} (8x).")
            return

        stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
        raw_path = (LOG_DIR / f"{stamp}.bin") if (src != SRC_FILE and
                                                  self.record_raw.isChecked()) else None
        self.clear()
        self.rate_for_ts = rate
        self.bit_samples = rate / cfg.baud
        self.hexer = su.HexDumper(gap_samples=self.bit_samples * 10 * 3)
        if self.save_log.isChecked() and src != SRC_FILE:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            log_path = LOG_DIR / f"{stamp}.log"
            self.log_file = open(log_path, "ab")
            self._log(f"(logging decoded bytes to {log_path})")

        self.raw.clear()
        chan_label = "D0 (demo)" if src == SRC_DEMO else cfg.channel
        self.wave.set_source(self.raw, rate, self.all_events, self.event_starts, cfg, chan_label)
        self.wave.follow.setChecked(src != SRC_FILE)
        if src == SRC_FILE:
            self._load_file_samples(path, cfg.channel, rate)
        self.session = Session(src, cfg, rate, driver=driver, path=path,
                               raw_path=raw_path,
                               raw_buffer=None if src == SRC_FILE else self.raw,
                               parent=self)
        self.session.events.connect(self._on_events)
        self.session.log.connect(self._log)
        self.session.finished.connect(self._on_finished)
        self.started_at = time.monotonic()
        self._rate_mark = (time.monotonic(), 0)
        self.byte_rate = 0.0
        self.session.start()
        self._set_running(True)
        self._set_state("running")
        what = {SRC_DEVICE: "Capturing from the analyzer — power the box on now",
                SRC_FILE: f"Decoding {Path(path).name}",
                SRC_DEMO: "Replaying the demo signal"}[src]
        self.statusBar().showMessage(what)

    def _set_running(self, running: bool) -> None:
        for w in (self.source, self.device_row, self.path_row,
                  self.samplerate, self.record_raw, self.channel, self.baud,
                  self.data_bits, self.parity, self.stop_bits, self.invert,
                  self.detect_btn):
            w.setEnabled(not running)
        if not running:
            self._source_changed()

    def _on_finished(self, info: dict) -> None:
        self._render_pending()
        rows = self.hexer.flush()
        if rows:
            self._append(self.hexview, ("\n" if not self.hexview.document().isEmpty()
                                        else "") + "\n".join(rows))
        if self.log_file:
            self.log_file.close()
            self.log_file = None
        self.session.deleteLater()
        self.session = None
        self._set_running(False)
        self._set_state("idle")
        if info.get("sr_path"):
            self.last_sr = info["sr_path"]
        have_pv = bool(shutil.which("pulseview"))
        self.pv_act.setEnabled(bool(self.last_sr and have_pv))
        self.pv_act.setToolTip(f"Open {self.last_sr} in PulseView" if have_pv and self.last_sr
                               else "Open the last saved capture in PulseView" if have_pv
                               else "PulseView is not installed (./install.sh --pulseview)")
        msg = "Stopped" if info.get("user_stop") else "Finished"
        if info.get("errors") and not self.stats["data"]:
            msg += " — sigrok-cli said: " + info["errors"][-1]
            self.tabs.setCurrentWidget(self.siglog)
        self.statusBar().showMessage(msg)
        self._update_status()

    # ------------------------------------------------------- rendering
    def _reset_stats(self) -> None:
        self.stats = {"data": 0, "lines": 0, "frame_error": 0,
                      "parity_error": 0, "break": 0, "other": 0}

    def clear(self) -> None:
        self.pending.clear()
        self.all_events.clear()        # in place: the waveform holds these lists
        self.event_starts.clear()
        self.console.clear()
        self.hexview.clear()
        self.asm = su.TextAssembler(self._ts_mode(), self.show_err.isChecked())
        self.hexer = su.HexDumper(gap_samples=getattr(self, "bit_samples", 9) * 30)
        self._reset_stats()
        self._set_warning("")
        self._update_status()

    def _on_events(self, evs: list) -> None:
        self.pending.extend(evs)
        if self.log_file:
            data = bytes(e.value & 0xFF for e in evs if e.kind == "data")
            if data:
                self.log_file.write(data)
                self.log_file.flush()

    @staticmethod
    def _park_cursor(view: QPlainTextEdit) -> None:
        """Put the view's own cursor at the start of the last line. Qt scrolls
        to that cursor when the view is shown or resized; left at the end of a
        long line it would scroll the timestamps out of sight."""
        if view.textCursor().hasSelection():
            return                      # don't lose what the user selected
        c = QTextCursor(view.document())
        c.movePosition(QTextCursor.End)
        c.movePosition(QTextCursor.StartOfBlock)
        view.setTextCursor(c)

    def _append(self, view: QPlainTextEdit, text: str) -> None:
        vbar, hbar = view.verticalScrollBar(), view.horizontalScrollBar()
        at_bottom = vbar.value() >= vbar.maximum() - 4
        vpos, hpos = vbar.value(), hbar.value()
        cur = QTextCursor(view.document())
        cur.movePosition(QTextCursor.End)
        cur.insertText(text)
        self._park_cursor(view)
        follow = self.autoscroll.isChecked() and at_bottom
        vbar.setValue(vbar.maximum() if follow else vpos)
        hbar.setValue(hpos)             # stay where the user was sideways

    def _render_pending(self) -> None:
        self._wave_tick()
        if not self.pending:
            if self.got_new:      # line went quiet: show the partial hex row
                rows = self.hexer.flush()
                if rows:
                    self._append(self.hexview, ("\n" if not self.hexview.document().isEmpty()
                                                else "") + "\n".join(rows))
            self.got_new = False
            return
        evs, self.pending = self.pending, []
        self.all_events.extend(evs)
        self.event_starts.extend(e.start for e in evs)
        self.got_new = True
        rate = self.rate_for_ts
        text, rows = [], []
        for e in evs:
            secs = e.start / rate
            self.stats[e.kind] = self.stats.get(e.kind, 0) + 1
            if e.kind == "data" and e.value == 0x0A:
                self.stats["lines"] += 1
            text.append(self.asm.feed(e, secs))
            rows += self.hexer.feed(e, secs)
        self._append(self.console, "".join(text))
        if rows:
            self._append(self.hexview, ("\n" if not self.hexview.document().isEmpty()
                                        else "") + "\n".join(rows))
        self._check_errors()

    # ------------------------------------------------------- waveform
    def _wave_tick(self) -> None:
        if not self.wave.isVisible():
            return
        if self.session and self.wave.follow.isChecked():
            self.wave.view.follow_end()
        elif self.pending or self.got_new or (self.loader and self.loader.isRunning()):
            self.wave.view.update()

    def _load_file_samples(self, path: str, channel: str, rate: int) -> None:
        """Read a capture's raw samples into the waveform buffer (in the
        background; decoding runs at the same time)."""
        is_bin = path.lower().endswith((".bin", ".raw"))
        cap = self.raw.cap

        def work():
            data = su.read_file_samples(path, channel, rate if is_bin else None,
                                        max_samples=cap)
            for i in range(0, len(data), 1 << 22):
                self.raw.append(data[i:i + (1 << 22)])
            return len(data)

        def done(n):
            note = " (first part only)" if n >= cap else ""
            self._log(f"(waveform: {n:,} samples loaded{note})")
            self.wave.view.fit()

        self.loader = Job(work, self)
        self.loader.result.connect(done)
        self.loader.failed.connect(lambda e: self._log(f"waveform: could not read samples: {e}"))
        self.loader.start()

    def eventFilter(self, obj, ev) -> bool:
        """Click a console or hex line: show that moment in the waveform."""
        if ev.type() == QEvent.MouseButtonRelease and ev.button() == Qt.LeftButton:
            for view, starts in ((self.console, self.asm.block_starts),
                                 (self.hexview, self.hexer.row_starts)):
                if obj is view.viewport() and not view.textCursor().hasSelection():
                    block = view.cursorForPosition(ev.pos()).blockNumber()
                    offset = max(0, len(starts) - view.document().blockCount())
                    i = block + offset
                    if 0 <= i < len(starts):
                        self.show_in_waveform(starts[i], self._line_end(starts, i))
        return super().eventFilter(obj, ev)

    def _line_end(self, starts: list[int], i: int) -> int | None:
        """Last sample of the last byte before line i + 1 starts."""
        if i + 1 >= len(starts):
            return None
        j = bisect.bisect_left(self.event_starts, starts[i + 1]) - 1
        return self.all_events[j].end if j >= 0 else None

    def show_in_waveform(self, sample: int, until: int | None = None) -> None:
        """Show the line that starts at `sample` (up to `until`, the next
        line's start) in the waveform, with a marker at its start."""
        if not self.wave_act.isChecked():
            self.wave_act.setChecked(True)
        v = self.wave.view
        self.wave.follow.setChecked(False)
        v.mark = float(sample)
        bit = self.wave.bit_samples or 10
        if until is None or until <= sample:
            until = sample + bit * 120
        # the whole line, but at least ~3 and at most ~60 bytes of it
        until = min(max(until + bit * 2, sample + bit * 30), sample + bit * 600)
        v.show_range(sample - bit * 3, until)

    def _use_baud(self, baud: int) -> None:
        self.baud.setCurrentText(str(baud))
        later = " (takes effect at the next Start)" if self.session else ""
        self.statusBar().showMessage(f"Baud rate set to {baud}{later}")

    def _apply_detect(self, baud: int, invert: bool) -> None:
        self.baud.setCurrentText(str(baud))
        self.invert.setChecked(invert)
        later = " (takes effect at the next Start)" if self.session else ""
        self.statusBar().showMessage(f"Applied {baud} baud, "
                                     f"{'inverted' if invert else 'normal'}{later}")

    def _wave_detect(self, scope: str) -> None:
        v = self.wave.view
        if not v.has_data():
            self.wave.panel.show_detect(None, "No samples to analyse yet.")
            return
        if scope == "visible":
            samples = self.wave.visible_samples()
        else:
            samples = self.raw.get(self.raw.start, self.raw.start + 20_000_000)
        rate = v.rate
        self.wave.panel.set_busy(True)
        job = Job(lambda: su.detect(samples, rate), self)
        job.result.connect(lambda res: (self.wave.panel.show_detect(res),
                                        [self._log(f"waveform detect: {l}")
                                         for l in res.summary().splitlines()]))
        job.failed.connect(lambda e: self.wave.panel.show_detect(None, e))
        job.start()
        self._wave_job = job

    def _rerender(self, *_):
        """Rebuild the console from the stored events (timestamps toggled)."""
        if not hasattr(self, "asm"):
            return
        self.asm = su.TextAssembler(self._ts_mode(), self.show_err.isChecked())
        rate = self.rate_for_ts
        text = "".join(self.asm.feed(e, e.start / rate) for e in self.all_events)
        self.console.setPlainText(text)
        self._park_cursor(self.console)
        if self.autoscroll.isChecked():
            self.console.verticalScrollBar().setValue(self.console.verticalScrollBar().maximum())

    def _check_errors(self) -> None:
        n = self.stats["data"]
        bad = self.stats["frame_error"] + self.stats["parity_error"]
        if n + bad >= 40 and bad > 0.05 * (n + bad):
            self._set_warning(f"⚠  {bad / (n + bad):.0%} of frames have errors: "
                                    "wrong baud rate or polarity? Try Auto-detect.")
        else:
            self._set_warning("")

    def _set_warning(self, text: str) -> None:
        if text != self.warn_label.text():
            self.warn_label.setText(text)
            self.warn_label.setVisible(bool(text))

    def _update_status(self) -> None:
        s = self.stats
        parts = [f"{s['data']:,} bytes", f"{s['lines']:,} lines"]
        errs = s["frame_error"] + s["parity_error"]
        parts.append(f"{errs:,} errors" if errs else "no errors")
        if s["break"]:
            parts.append(f"{s['break']} breaks")
        if self.session:
            now = time.monotonic()
            t0, n0 = self._rate_mark
            if now - t0 >= 1.0:
                self.byte_rate = (s["data"] - n0) / (now - t0)
                self._rate_mark = (now, s["data"])
            if self.session.source != SRC_FILE:
                rate = self.byte_rate
                parts.append(f"{rate / 1000:.1f} kB/s" if rate >= 1000 else f"{rate:.0f} B/s")
            el = int(now - self.started_at)
            parts.append(f"{el // 60:02d}:{el % 60:02d}")
        self.status_line.setText("  ·  ".join(parts))

    def _log(self, text: str) -> None:
        self.siglog.appendPlainText(f"{datetime.now():%H:%M:%S}  {text}")

    # ----------------------------------------------------------- search
    def _search_changed(self, text: str) -> None:
        self.hl.set_search(text)
        if text:
            n = len(re.findall(re.escape(text), self.console.toPlainText(), re.I))
            self.find_count.setText(f"{n} found")
            self.find(False, from_start=True)
        else:
            self.find_count.clear()

    def find(self, backward: bool, from_start: bool = False) -> None:
        text = self.find_edit.text()
        if not text:
            return
        flags = QTextDocument.FindBackward if backward else QTextDocument.FindFlags()
        if from_start:
            self.console.moveCursor(QTextCursor.Start)
        if not self.console.find(text, flags):
            self.console.moveCursor(QTextCursor.End if backward else QTextCursor.Start)
            self.console.find(text, flags)

    # ----------------------------------------------------------- actions
    def save_text(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        fn, _ = QFileDialog.getSaveFileName(
            self, "Save console text",
            str(LOG_DIR / f"console-{datetime.now():%Y-%m-%d-%H%M%S}.txt"),
            "Text (*.txt *.log);;All files (*)")
        if fn:
            Path(fn).write_text(self.console.toPlainText() + "\n", encoding="utf-8")
            self.statusBar().showMessage(f"Saved {fn}")

    def open_pulseview(self) -> None:
        if self.last_sr and shutil.which("pulseview"):
            QProcess.startDetached("pulseview", [self.last_sr])
            self._log(f"$ pulseview {self.last_sr}")

    # ------------------------------------------------------- auto-detect
    def auto_detect(self) -> None:
        src = self.source.currentText()
        try:
            rate = su.parse_rate(self.samplerate.currentText())
        except ValueError as e:
            QMessageBox.warning(self, "Settings", str(e))
            return
        chan = self.channel.currentText().strip()
        if src == SRC_DEVICE:
            driver = self.device.currentData() or ""
            if not driver:
                QMessageBox.information(self, "No analyzer", "Plug the analyzer in and press Scan.")
                return
            if su.busy_analyzer_users():
                QMessageBox.warning(self, "Analyzer busy", "Stop PulseView / sigrok-cli first.")
                return
            secs = self.detect_secs.value()
            self._log(f"$ {su.shell_join(su.raw_capture_cmd(driver, rate, chan))}  "
                      f"(for {secs} s)")
            self.statusBar().showMessage(f"Auto-detect: capturing {secs} s — "
                                         "power-cycle the box (or make it print) now…")

            def work():
                data = su.capture_samples(driver, rate, chan, secs)
                return su.detect(data, rate)
        elif src == SRC_FILE:
            path = self.path.text().strip()
            if not Path(path).is_file():
                QMessageBox.warning(self, "File", "Choose a capture file first.")
                return
            is_bin = path.lower().endswith((".bin", ".raw"))
            self._log(f"$ {su.shell_join(su.file_samples_cmd(path, chan, rate if is_bin else None))}")
            self.statusBar().showMessage("Auto-detect: analysing the capture…")

            def work():
                file_rate, _ = su.file_info(path, rate if is_bin else None)
                r = file_rate or rate
                return su.detect(su.read_file_samples(path, chan, r if is_bin else None), r)
        else:
            path = self.path.text().strip()
            if not Path(path).is_file():
                QMessageBox.warning(self, "File", "Choose a text file to replay first.")
                return
            self.statusBar().showMessage("Auto-detect: analysing the demo signal…")

            def work():
                sig = su.UartSignal(Path(path).read_bytes()[:4000], rate)
                return su.detect(sig.read_all(), rate)

        self.detect_btn.setEnabled(False)
        self._set_state("detecting")
        self.detect_btn.setText("Detecting…")
        self.job = Job(work, self)
        self.job.result.connect(self._detected)
        self.job.failed.connect(self._detect_failed)
        self.job.start()

    def _detect_done(self) -> None:
        self.detect_btn.setEnabled(True)
        self._set_state("idle")
        self.detect_btn.setText("Auto-detect")

    def _detect_failed(self, err: str) -> None:
        self._detect_done()
        self._log(f"auto-detect failed: {err}")
        self.statusBar().showMessage("Auto-detect failed")
        QMessageBox.warning(self, "Auto-detect", err)

    def _detected(self, res: su.DetectResult) -> None:
        self._detect_done()
        for line in res.summary().splitlines():
            self._log(f"detect: {line}")
        if not res.ok:
            self.statusBar().showMessage("Auto-detect: no result")
            QMessageBox.information(self, "Auto-detect", res.summary())
            return
        box = QMessageBox(self)
        box.setWindowTitle("Auto-detect")
        box.setIcon(QMessageBox.Question)
        box.setText(f"<b>{res.baud} baud, {'inverted' if res.invert else 'not inverted'}</b>")
        box.setInformativeText("Apply these settings?")
        box.setDetailedText(res.summary())
        box.setStandardButtons(QMessageBox.Apply | QMessageBox.Cancel)
        box.setDefaultButton(QMessageBox.Apply)
        if box.exec_() == QMessageBox.Apply:
            self.baud.setCurrentText(str(res.baud))
            self.invert.setChecked(bool(res.invert))
            self.statusBar().showMessage(f"Applied {res.baud} baud, "
                                         f"{'inverted' if res.invert else 'normal'}")
        else:
            self.statusBar().showMessage("Auto-detect finished")


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("sigrok UART console")
    apply_theme(app)
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # Ctrl-C in the terminal quits
    w = MainWindow()
    w.show()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
