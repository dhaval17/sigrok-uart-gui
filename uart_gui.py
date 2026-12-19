#!/usr/bin/env python3
"""Graphical UART console for a sigrok logic analyzer.

Captures with sigrok-cli, decodes with sigrok's uart decoder, and shows the
console text (with timestamps), a hex dump, and the exact sigrok-cli
commands. Sources: a live analyzer, a saved capture (.sr/.vcd/.bin), or a
demo replay that needs no hardware.

Needs Python 3, PyQt5 (sudo apt install python3-pyqt5) and sigrok-cli.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

from PyQt5.QtCore import (QObject, QProcess, QSettings, QThread, QTimer, Qt,
                          pyqtSignal)
from PyQt5.QtGui import (QColor, QFont, QFontDatabase, QFontInfo, QIntValidator,
                         QKeySequence, QSyntaxHighlighter, QTextCharFormat,
                         QTextCursor, QTextDocument)
from PyQt5.QtWidgets import (QAction, QApplication, QCheckBox, QComboBox,
                             QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
                             QLabel, QLineEdit, QMainWindow, QMessageBox,
                             QPlainTextEdit, QPushButton, QShortcut,
                             QSpinBox, QTabWidget, QToolButton, QVBoxLayout,
                             QWidget)

import sigrok_uart as su

APP_DIR = Path(__file__).resolve().parent
LOG_DIR = APP_DIR / "logs"
DEFAULT_DEMO_TEXT = APP_DIR / "examples" / "boot-log.txt"

SRC_DEVICE, SRC_FILE, SRC_DEMO = "Logic analyzer", "Capture file", "Demo replay"

CONSOLE_STYLE = ("QPlainTextEdit { background: #1b1d23; color: #d7dae0; "
                 "selection-background-color: #3d4b6b; border: none; }")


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
        (re.compile(r"^\[\s*\d+\.\d+\]"), fmt("#6b7280")),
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

def sigint(proc: QProcess) -> None:
    pid = proc.processId()
    if pid and proc.state() != QProcess.NotRunning:
        try:
            os.kill(pid, signal.SIGINT)   # sigrok-cli stops cleanly on SIGINT
        except ProcessLookupError:
            pass


class Session(QObject):
    """One run. Three layouts:

      analyzer -> sigrok-cli (capture + decode)                      -> events
      analyzer -> sigrok-cli -O binary -> [raw file] -> sigrok-cli -i - -> events
      demo     -> python UART signal   -> [raw file] -> sigrok-cli -i - -> events
      file     -> sigrok-cli -i FILE (decode)                         -> events
    """

    events = pyqtSignal(list)
    log = pyqtSignal(str)
    finished = pyqtSignal(dict)

    def __init__(self, source: str, cfg: su.UartConfig, samplerate: int, *,
                 driver: str = "", path: str = "", raw_path: Path | None = None,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.source, self.cfg, self.samplerate = source, cfg, samplerate
        self.driver, self.path, self.raw_path = driver, path, raw_path
        self.decoder: QProcess | None = None
        self.feeder: QProcess | None = None
        self.timer: QTimer | None = None
        self.signal_gen: su.UartSignal | None = None
        self.raw_file = None
        self.parser = su.AnnotationParser()
        self.samples_in = 0
        self.stopping = False
        self.errors: list[str] = []
        self._done = False

    # -- helpers
    def _proc(self, cmd: list[str], name: str) -> QProcess:
        p = QProcess(self)
        p.setProgram(cmd[0])
        p.setArguments(cmd[1:])
        p.readyReadStandardError.connect(lambda: self._stderr(p, name))
        self.log.emit(f"$ {su.shell_join(cmd)}")
        return p

    def _stderr(self, p: QProcess, name: str) -> None:
        text = bytes(p.readAllStandardError()).decode(errors="replace").strip()
        for line in text.splitlines():
            self.errors.append(line)
            self.log.emit(f"[{name}] {line}")

    # -- start
    def start(self) -> None:
        cfg = self.cfg
        piped = self.source == SRC_DEMO or (self.source == SRC_DEVICE and self.raw_path)
        if self.source == SRC_FILE:
            args = su.file_args(self.path, self.samplerate)
            cmd = su.decode_cmd(args, cfg)
        elif piped:
            cmd = su.decode_cmd(su.stdin_args(self.samplerate), cfg, channel="0")
        else:
            cmd = su.decode_cmd(su.device_args(self.driver, self.samplerate, cfg.channel), cfg)

        self.decoder = self._proc(cmd, "decoder")
        self.decoder.readyReadStandardOutput.connect(self._decoded)
        self.decoder.finished.connect(self._decoder_finished)
        self.decoder.errorOccurred.connect(self._proc_error)
        self.decoder.start()

        if self.raw_path:
            self.raw_path.parent.mkdir(parents=True, exist_ok=True)
            self.raw_file = open(self.raw_path, "wb")

        if self.source == SRC_DEVICE and self.raw_path:
            self.feeder = self._proc(
                su.raw_capture_cmd(self.driver, self.samplerate, cfg.channel), "capture")
            self.feeder.readyReadStandardOutput.connect(self._captured)
            self.feeder.finished.connect(self._feeder_finished)
            self.feeder.errorOccurred.connect(self._proc_error)
            self.feeder.start()
        elif self.source == SRC_DEMO:
            text = Path(self.path).read_bytes()
            self.signal_gen = su.UartSignal(text, self.samplerate)
            self.log.emit(f"(demo: replaying {Path(self.path).name} as a "
                          f"{su.DEMO_BAUD} baud, "
                          f"{'inverted' if su.DEMO_INVERTED else 'normal'} UART "
                          f"at {su.format_rate(self.samplerate)}Sa/s)")
            self._t0 = time.monotonic()
            self.timer = QTimer(self)
            self.timer.timeout.connect(self._demo_tick)
            self.timer.start(20)

    # -- data flow
    def _feed(self, data: bytes) -> None:
        self.samples_in += len(data)
        if self.raw_file:
            self.raw_file.write(data)
        if self.decoder and self.decoder.state() == QProcess.Running:
            self.decoder.write(data)

    def _captured(self) -> None:
        self._feed(bytes(self.feeder.readAllStandardOutput()))

    def _demo_tick(self) -> None:
        due = int((time.monotonic() - self._t0) * self.samplerate) - self.samples_in
        due = min(due, self.samplerate // 2)  # catch up at most 0.5 s at once
        if due > 0:
            self._feed(self.signal_gen.read(due))

    def _decoded(self) -> None:
        evs = self.parser.feed(bytes(self.decoder.readAllStandardOutput()))
        if evs:
            self.events.emit(evs)

    # -- stop
    def stop(self) -> None:
        if self.stopping or self._done:
            return
        self.stopping = True
        if self.timer:
            self.timer.stop()
            self._close_feed()
        elif self.feeder:
            sigint(self.feeder)          # -> _feeder_finished closes the pipe
        elif self.decoder:
            sigint(self.decoder)
        QTimer.singleShot(5000, self._force_kill)

    def _force_kill(self) -> None:
        for p in (self.feeder, self.decoder):
            if p and p.state() != QProcess.NotRunning:
                self.log.emit("(sigrok-cli did not stop on SIGINT; killing it)")
                p.kill()

    def _close_feed(self) -> None:
        if self.raw_file:
            self.raw_file.close()
            self.raw_file = None
        if self.decoder and self.decoder.state() == QProcess.Running:
            self.decoder.closeWriteChannel()   # decoder drains, then exits

    def _feeder_finished(self, code: int, status) -> None:
        if not self.stopping:
            self.log.emit(f"(capture stopped by itself, exit code {code})")
        self._close_feed()

    def _proc_error(self, err) -> None:
        if err == QProcess.FailedToStart:
            self.errors.append("could not start sigrok-cli")
            self.log.emit("could not start sigrok-cli: is it installed?")
            self._finish()

    def _decoder_finished(self, code: int, status) -> None:
        evs = self.parser.flush()
        if evs:
            self.events.emit(evs)
        if self.timer:
            self.timer.stop()
        if self.feeder and self.feeder.state() != QProcess.NotRunning:
            sigint(self.feeder)
        if self.raw_file:
            self.raw_file.close()
            self.raw_file = None
        self.log.emit(f"(decoder exited, code {code})")
        if self.raw_path and self.raw_path.exists() and self.raw_path.stat().st_size:
            self._convert_raw()
        else:
            self._finish()

    def _convert_raw(self) -> None:
        sr = self.raw_path.with_suffix(".sr")
        name = "D0" if self.source == SRC_DEMO else self.cfg.channel
        conv = self._proc(su.to_sr_cmd(self.raw_path, self.samplerate, sr, name), "convert")

        def done(code, _status):
            if code == 0 and sr.exists():
                self.raw_path.unlink(missing_ok=True)
                self.log.emit(f"(saved raw capture: {sr})")
                self._finish(sr_path=str(sr))
            else:
                self.log.emit(f"(could not convert; raw samples kept in {self.raw_path})")
                self._finish()
        conv.finished.connect(done)
        conv.start()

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
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("sigrok UART console")
        self.settings = QSettings("sigrok-uart-gui", "sigrok-uart-gui")
        self.session: Session | None = None
        self.job: Job | None = None
        self.pending: list[su.Event] = []
        self.all_events: list[su.Event] = []
        self.rate_for_ts = 1
        self.devices: list[su.Device] = []
        self.last_sr: str | None = None
        self.log_file = None
        self.started_at = 0.0
        self.got_new = False

        self._build_ui()
        self._load_settings()
        self._source_changed()
        self.clear()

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
    def _build_ui(self) -> None:
        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(8, 8, 8, 4)
        top = QHBoxLayout()
        outer.addLayout(top)

        # Source
        g = QGroupBox("Source")
        f = QFormLayout(g)
        self.source = QComboBox()
        self.source.addItems([SRC_DEVICE, SRC_FILE, SRC_DEMO])
        self.source.currentTextChanged.connect(self._source_changed)
        f.addRow("Read from", self.source)

        self.device = QComboBox()
        self.device.setMinimumWidth(220)
        self.device.currentIndexChanged.connect(self._device_changed)
        self.scan_btn = QToolButton(text="Scan")
        self.scan_btn.clicked.connect(self.scan)
        row = QHBoxLayout()
        row.addWidget(self.device, 1)
        row.addWidget(self.scan_btn)
        self.device_label = QLabel("Analyzer")
        f.addRow(self.device_label, row)

        self.path = QLineEdit()
        self.path.editingFinished.connect(self._path_changed)
        browse = QToolButton(text="…")
        browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.path, 1)
        row.addWidget(browse)
        self.path_label = QLabel("File")
        self.path_row = QWidget()
        self.path_row.setLayout(row)
        row.setContentsMargins(0, 0, 0, 0)
        f.addRow(self.path_label, self.path_row)

        self.samplerate = QComboBox()
        self.samplerate.setEditable(True)
        self.samplerate.addItems(su.FX2_SAMPLERATES)
        self.samplerate.setToolTip("At least 8x the baud rate: 1m is plenty for 115200.")
        self.samplerate_label = QLabel("Sample rate")
        f.addRow(self.samplerate_label, self.samplerate)

        self.record_raw = QCheckBox("Save raw samples (.sr, opens in PulseView)")
        f.addRow("", self.record_raw)
        top.addWidget(g, 3)

        # UART
        g = QGroupBox("UART")
        f = QFormLayout(g)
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
        self.data_bits = QComboBox()
        self.data_bits.addItems(su.DATA_BITS)
        self.parity = QComboBox()
        self.parity.addItems(su.PARITIES)
        self.stop_bits = QComboBox()
        self.stop_bits.addItems(su.STOP_BITS)
        for w, tip in ((self.data_bits, "Data bits"), (self.parity, "Parity"),
                       (self.stop_bits, "Stop bits")):
            w.setToolTip(tip)
            frame.addWidget(w)
        f.addRow("Frame", frame)
        self.invert = QCheckBox("Inverted (line idles low)")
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
        top.addWidget(g, 3)

        # Display
        g = QGroupBox("Display")
        v = QVBoxLayout(g)
        self.show_ts = QCheckBox("Timestamps")
        self.show_ts.toggled.connect(self._rerender)
        self.show_err = QCheckBox("Show decode errors inline")
        self.show_err.toggled.connect(self._rerender)
        self.autoscroll = QCheckBox("Auto-scroll")
        self.save_log = QCheckBox("Log text to logs/")
        for w in (self.show_ts, self.show_err, self.autoscroll, self.save_log):
            v.addWidget(w)
        v.addStretch(1)
        top.addWidget(g, 2)

        # buttons
        bar = QHBoxLayout()
        self.start_btn = QPushButton("Start")
        self.start_btn.setMinimumWidth(110)
        self.start_btn.setDefault(True)
        self.start_btn.setShortcut(QKeySequence("F5"))
        self.start_btn.setToolTip("Start / stop (F5)")
        self.start_btn.clicked.connect(self.toggle)
        clear = QPushButton("Clear")
        clear.setShortcut(QKeySequence("Ctrl+L"))
        clear.clicked.connect(self.clear)
        save = QPushButton("Save text…")
        save.clicked.connect(self.save_text)
        self.pv_btn = QPushButton("Open in PulseView")
        self.pv_btn.setEnabled(False)
        self.pv_btn.clicked.connect(self.open_pulseview)
        self.status_line = QLabel()
        self.warn_label = QLabel()
        self.warn_label.setStyleSheet("color: #c0392b; font-weight: bold;")
        for w in (self.start_btn, clear, save, self.pv_btn):
            bar.addWidget(w)
        bar.addSpacing(12)
        bar.addWidget(self.warn_label, 1)
        outer.addLayout(bar)

        # views
        self.tabs = QTabWidget()
        self.console = self._text_view()
        self.hexview = self._text_view()
        self.siglog = QPlainTextEdit(readOnly=True)
        self.siglog.setFont(fixed_font())
        self.siglog.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.hl = ConsoleHighlighter(self.console.document())
        self.hex_hl = ConsoleHighlighter(self.hexview.document(), hex_mode=True)

        console_page = QWidget()
        cv = QVBoxLayout(console_page)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(2)
        cv.addWidget(self.console, 1)
        find = QHBoxLayout()
        find.setContentsMargins(4, 0, 4, 2)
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
        find.addWidget(self.find_edit, 1)
        find.addWidget(prev_b)
        find.addWidget(next_b)
        find.addWidget(self.find_count)
        cv.addLayout(find)

        self.tabs.addTab(console_page, "Console")
        self.tabs.addTab(self.hexview, "Hex")
        self.tabs.addTab(self.siglog, "sigrok-cli")
        outer.addWidget(self.tabs, 1)
        self.setCentralWidget(central)
        self.statusBar().addPermanentWidget(self.status_line)

        QShortcut(QKeySequence.Find, self, lambda: (self.tabs.setCurrentIndex(0),
                                                     self.find_edit.setFocus(),
                                                     self.find_edit.selectAll()))
        QShortcut(QKeySequence("F3"), self, lambda: self.find(False))
        QShortcut(QKeySequence("Shift+F3"), self, lambda: self.find(True))
        QShortcut(QKeySequence.Save, self, self.save_text)

        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self._update_status)
        self.status_timer.start(500)

    def _text_view(self) -> QPlainTextEdit:
        v = QPlainTextEdit(readOnly=True)
        v.setFont(fixed_font())
        v.setStyleSheet(CONSOLE_STYLE)
        v.setMaximumBlockCount(500_000)
        v.setUndoRedoEnabled(False)
        v.setLineWrapMode(QPlainTextEdit.NoWrap)
        return v

    # ---------------------------------------------------------- settings
    def _load_settings(self) -> None:
        s = self.settings
        self.source.setCurrentText(s.value("source", SRC_DEVICE))
        self.samplerate.setCurrentText(s.value("samplerate", "1m"))
        self.channel.setCurrentText(s.value("channel", "D0"))
        self.baud.setCurrentText(str(s.value("baud", 115200)))
        self.invert.setChecked(s.value("invert", True, type=bool))
        self.data_bits.setCurrentText(s.value("data_bits", "8"))
        self.parity.setCurrentText(s.value("parity", "none"))
        self.stop_bits.setCurrentText(s.value("stop_bits", "1.0"))
        self.show_ts.setChecked(s.value("timestamps", True, type=bool))
        self.show_err.setChecked(s.value("inline_errors", True, type=bool))
        self.autoscroll.setChecked(s.value("autoscroll", True, type=bool))
        self.save_log.setChecked(s.value("save_log", True, type=bool))
        self.record_raw.setChecked(s.value("record_raw", False, type=bool))
        self.detect_secs.setValue(int(s.value("detect_secs", 5)))
        self.file_path = s.value("file_path", "")
        self.demo_path = s.value("demo_path", str(DEFAULT_DEMO_TEXT))
        geo = s.value("geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        else:
            self.resize(1150, 780)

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
            ("timestamps", self.show_ts.isChecked()),
            ("inline_errors", self.show_err.isChecked()),
            ("autoscroll", self.autoscroll.isChecked()),
            ("save_log", self.save_log.isChecked()),
            ("record_raw", self.record_raw.isChecked()),
            ("detect_secs", self.detect_secs.value()),
            ("file_path", self.file_path),
            ("demo_path", self.demo_path),
            ("geometry", self.saveGeometry()),
        ):
            s.setValue(key, val)

    def closeEvent(self, e) -> None:
        if self.session:
            self.session.stop()
        self._save_settings()
        super().closeEvent(e)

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
        for w in (self.device, self.scan_btn, self.device_label):
            w.setVisible(dev)
        for w in (self.path_row, self.path_label):
            w.setVisible(not dev)
        self.path_label.setText("Capture" if fil else "Text to replay")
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
            self.start_btn.setEnabled(False)
            self.start_btn.setText("Stopping…")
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

        self.session = Session(src, cfg, rate, driver=driver, path=path,
                               raw_path=raw_path, parent=self)
        self.session.events.connect(self._on_events)
        self.session.log.connect(self._log)
        self.session.finished.connect(self._on_finished)
        self.started_at = time.monotonic()
        self.session.start()
        self.start_btn.setText("Stop")
        self._set_running(True)
        what = {SRC_DEVICE: "Capturing from the analyzer — power the box on now",
                SRC_FILE: f"Decoding {Path(path).name}",
                SRC_DEMO: "Replaying the demo signal"}[src]
        self.statusBar().showMessage(what)

    def _set_running(self, running: bool) -> None:
        for w in (self.source, self.device, self.scan_btn, self.path_row,
                  self.samplerate, self.record_raw, self.channel, self.baud,
                  self.data_bits, self.parity, self.stop_bits, self.invert,
                  self.detect_btn):
            w.setEnabled(not running)
        if not running:
            self._source_changed()

    def _on_finished(self, info: dict) -> None:
        self._render_pending()
        for row in self.hexer.flush():
            self.hexview.appendPlainText(row)
        if self.log_file:
            self.log_file.close()
            self.log_file = None
        self.session.deleteLater()
        self.session = None
        self.start_btn.setEnabled(True)
        self.start_btn.setText("Start")
        self._set_running(False)
        if info.get("sr_path"):
            self.last_sr = info["sr_path"]
        self.pv_btn.setEnabled(bool(self.last_sr and shutil.which("pulseview")))
        self.pv_btn.setToolTip(self.last_sr or "" if shutil.which("pulseview")
                               else "PulseView is not installed (./install.sh --gui)")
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
        self.all_events.clear()
        self.console.clear()
        self.hexview.clear()
        self.asm = su.TextAssembler(self.show_ts.isChecked(), self.show_err.isChecked())
        self.hexer = su.HexDumper(gap_samples=getattr(self, "bit_samples", 9) * 30)
        self._reset_stats()
        self.warn_label.clear()
        self._update_status()

    def _on_events(self, evs: list) -> None:
        self.pending.extend(evs)
        if self.log_file:
            data = bytes(e.value & 0xFF for e in evs if e.kind == "data")
            if data:
                self.log_file.write(data)
                self.log_file.flush()

    def _append(self, view: QPlainTextEdit, text: str) -> None:
        sb = view.verticalScrollBar()
        at_bottom = sb.value() >= sb.maximum() - 4
        cur = QTextCursor(view.document())
        cur.movePosition(QTextCursor.End)
        cur.insertText(text)
        if self.autoscroll.isChecked() and at_bottom:
            sb.setValue(sb.maximum())

    def _render_pending(self) -> None:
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

    def _rerender(self, *_):
        """Rebuild the console from the stored events (timestamps toggled)."""
        if not hasattr(self, "asm"):
            return
        self.asm = su.TextAssembler(self.show_ts.isChecked(), self.show_err.isChecked())
        rate = self.rate_for_ts
        text = "".join(self.asm.feed(e, e.start / rate) for e in self.all_events)
        self.console.setPlainText(text)
        if self.autoscroll.isChecked():
            self.console.verticalScrollBar().setValue(self.console.verticalScrollBar().maximum())

    def _check_errors(self) -> None:
        n = self.stats["data"]
        bad = self.stats["frame_error"] + self.stats["parity_error"]
        if n + bad >= 40 and bad > 0.05 * (n + bad):
            self.warn_label.setText(f"{bad / (n + bad):.0%} of frames have errors: "
                                    "wrong baud rate or polarity? Try Auto-detect.")
        else:
            self.warn_label.clear()

    def _update_status(self) -> None:
        s = self.stats
        parts = [f"{s['data']:,} bytes", f"{s['lines']:,} lines"]
        errs = s["frame_error"] + s["parity_error"]
        parts.append(f"{errs:,} errors" if errs else "no errors")
        if s["break"]:
            parts.append(f"{s['break']} breaks")
        if self.session:
            el = int(time.monotonic() - self.started_at)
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
        self.start_btn.setEnabled(False)
        self.detect_btn.setText("Detecting…")
        self.job = Job(work, self)
        self.job.result.connect(self._detected)
        self.job.failed.connect(self._detect_failed)
        self.job.start()

    def _detect_done(self) -> None:
        self.detect_btn.setEnabled(True)
        self.start_btn.setEnabled(True)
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
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # Ctrl-C in the terminal quits
    w = MainWindow()
    w.show()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
