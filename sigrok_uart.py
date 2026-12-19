#!/usr/bin/env python3
"""Read a UART through a sigrok logic analyzer, using sigrok-cli.

This module is the backend of uart_gui.py and also a small command-line tool:

  ./sigrok_uart.py scan                         list analyzers sigrok-cli can see
  ./sigrok_uart.py detect --seconds 5           capture, then guess baud + polarity
  ./sigrok_uart.py detect --file boot.sr        the same, from a saved capture
  ./sigrok_uart.py decode boot.sr -t            decode a capture, with timestamps
  ./sigrok_uart.py simulate examples/boot-log.txt -o demo.sr   text -> test capture

It only needs Python 3 and sigrok-cli; nothing here imports Qt.
See SIGROK.md for the sigrok-cli commands these functions build.
"""

from __future__ import annotations

import argparse
import codecs
import dataclasses
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

SIGROK_CLI = os.environ.get("SIGROK_CLI", "sigrok-cli")

STANDARD_BAUDS = [
    300, 600, 1200, 2400, 4800, 9600, 14400, 19200, 28800, 38400, 57600,
    76800, 115200, 230400, 250000, 460800, 500000, 921600, 1000000,
    1500000, 2000000, 3000000,
]
# Sample rates offered by fx2lafw ("Saleae Logic" clones).
FX2_SAMPLERATES = [
    "20k", "25k", "50k", "100k", "200k", "250k", "500k",
    "1m", "2m", "3m", "4m", "6m", "8m", "12m", "16m", "24m",
]
PARITIES = ["none", "odd", "even", "zero", "one", "ignore"]
STOP_BITS = ["0.0", "0.5", "1.0", "1.5"]  # all the uart decoder accepts
DATA_BITS = ["5", "6", "7", "8", "9"]

# Annotation classes we ask the uart decoder for (-A). Data comes as hex
# (format=hex) so every value is unambiguous, warnings as text.
ANNOTATIONS = "uart=rx-data:rx-parity-err:rx-warnings:rx-break"

# What the demo replay simulates: a set-top box whose UART TX is inverted.
DEMO_BAUD = 115200
DEMO_INVERTED = True


# --------------------------------------------------------------------------
# small helpers

def parse_rate(text: str | int) -> int:
    """'1m' -> 1000000, '500k' -> 500000, '24 MHz' -> 24000000, 8000 -> 8000."""
    if isinstance(text, int):
        return text
    s = str(text).strip().lower().replace(" ", "")
    s = s.removesuffix("hz").removesuffix("sa/s").removesuffix("s/s")
    m = re.fullmatch(r"([0-9]*\.?[0-9]+)([kmg]?)", s)
    if not m:
        raise ValueError(f"not a sample rate: {text!r}")
    mult = {"": 1, "k": 1_000, "m": 1_000_000, "g": 1_000_000_000}[m.group(2)]
    return int(round(float(m.group(1)) * mult))


def format_rate(hz: int) -> str:
    """1000000 -> '1m', 500000 -> '500k' (the spelling sigrok-cli accepts)."""
    for div, suffix in ((1_000_000_000, "g"), (1_000_000, "m"), (1_000, "k")):
        if hz >= div and hz % div == 0:
            return f"{hz // div}{suffix}"
    return str(hz)


def shell_join(cmd: list[str]) -> str:
    return " ".join(shlex.quote(c) for c in cmd)


def have_sigrok() -> bool:
    return shutil.which(SIGROK_CLI) is not None


def line_buffered(cmd: list[str]) -> list[str]:
    """Run cmd with line-buffered stdout when piped, so decoded bytes arrive
    as they are decoded instead of in 4 KB blocks."""
    return (["stdbuf", "-oL"] + cmd) if shutil.which("stdbuf") else cmd


def busy_analyzer_users() -> list[str]:
    """Other programs that would hold the analyzer (only one can use it)."""
    found = []
    for name in ("sigrok-cli", "pulseview"):
        r = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True)
        if r.returncode == 0:
            found.append(name)
    return found


# --------------------------------------------------------------------------
# decoder settings and command lines

@dataclass
class UartConfig:
    channel: str = "D0"
    baud: int = 115200
    invert: bool = True
    data_bits: int = 8
    parity: str = "none"
    stop_bits: float = 1.0
    bit_order: str = "lsb-first"

    def decoder_spec(self, channel: str | None = None) -> str:
        """The -P argument for sigrok-cli's uart decoder."""
        opts = [
            f"rx={channel or self.channel}",
            f"baudrate={self.baud}",
            f"invert_rx={'yes' if self.invert else 'no'}",
            f"data_bits={self.data_bits}",
            f"parity={self.parity}",
            f"stop_bits={self.stop_bits:.1f}",
            f"bit_order={self.bit_order}",
            "format=hex",
        ]
        return "uart:" + ":".join(opts)


def device_args(driver: str, samplerate: int, channel: str) -> list[str]:
    """Input arguments for a live, continuous capture from an analyzer."""
    return ["-d", driver, "--config", f"samplerate={format_rate(samplerate)}",
            "--channels", channel, "--continuous"]


def stdin_args(samplerate: int) -> list[str]:
    """Input arguments for raw samples piped in on stdin (bit 0 = the line).
    The single channel is called '0'."""
    return ["-i", "-", "-I", f"binary:numchannels=1:samplerate={samplerate}"]


def file_args(path: str | Path, samplerate: int | None = None) -> list[str]:
    """Input arguments for a saved capture. .sr and .vcd carry their own
    sample rate; raw .bin needs one (channels are named 0..7)."""
    p = str(path)
    ext = Path(p).suffix.lower()
    if ext in (".bin", ".raw"):
        if not samplerate:
            raise ValueError("a raw .bin capture needs a sample rate")
        return ["-i", p, "-I", f"binary:numchannels=8:samplerate={samplerate}"]
    if ext == ".vcd":
        return ["-i", p, "-I", "vcd"]
    return ["-i", p]


def decode_cmd(input_args: list[str], cfg: UartConfig,
               channel: str | None = None) -> list[str]:
    """sigrok-cli command that prints one annotation per decoded byte or error,
    with sample numbers:  '2009-2079 uart-1: 0A'."""
    return line_buffered([
        SIGROK_CLI, *input_args,
        "-P", cfg.decoder_spec(channel),
        "-A", ANNOTATIONS,
        "--protocol-decoder-samplenum",
    ])


def raw_capture_cmd(driver: str, samplerate: int, channel: str) -> list[str]:
    """sigrok-cli command that streams raw samples (1 byte each, the channel
    in bit 0) to stdout until it gets SIGINT."""
    return [SIGROK_CLI, *device_args(driver, samplerate, channel), "-O", "binary"]


def to_sr_cmd(raw_path: str | Path, samplerate: int, out_path: str | Path,
              channel_name: str = "D0") -> list[str]:
    """Convert raw one-channel samples (a file, or '-' for stdin) into a .sr
    file PulseView can open, naming the channel like the analyzer does."""
    return [SIGROK_CLI, "-i", str(raw_path),
            "-I", f"binary:numchannels=1:samplerate={samplerate}",
            "-C", f"0={channel_name}", "-o", str(out_path)]


def file_samples_cmd(path: str | Path, channel: str,
                     samplerate: int | None = None) -> list[str]:
    """Dump one channel of a saved capture as raw samples (bit 0)."""
    return [SIGROK_CLI, *file_args(path, samplerate), "-C", channel, "-O", "binary"]


# --------------------------------------------------------------------------
# parsing decoder output

@dataclass
class Event:
    start: int          # first sample of the byte (or of the error)
    end: int
    kind: str           # 'data', 'frame_error', 'parity_error', 'break', 'other'
    value: int | None = None
    text: str = ""


_ANN_RE = re.compile(r"^(\d+)-(\d+) [^:]+: (.*)$")
_HEX_RE = re.compile(r"^[0-9A-Fa-f]{1,3}$")


def parse_annotation(line: str) -> Event | None:
    m = _ANN_RE.match(line.strip())
    if not m:
        return None
    start, end, text = int(m.group(1)), int(m.group(2)), m.group(3).strip()
    if _HEX_RE.match(text):
        return Event(start, end, "data", int(text, 16), text)
    low = text.lower()
    if low.startswith("frame"):
        return Event(start, end, "frame_error", None, text)
    if low.startswith("parity"):
        return Event(start, end, "parity_error", None, text)
    if low.startswith("break"):
        return Event(start, end, "break", None, text)
    return Event(start, end, "other", None, text)


class AnnotationParser:
    """Turns chunks of decoder stdout into Events (handles split lines)."""

    def __init__(self) -> None:
        self._buf = b""

    def feed(self, data: bytes) -> list[Event]:
        self._buf += data
        *lines, self._buf = self._buf.split(b"\n")
        out = []
        for raw in lines:
            ev = parse_annotation(raw.decode("ascii", "replace"))
            if ev:
                out.append(ev)
        return out

    def flush(self) -> list[Event]:
        rest, self._buf = self._buf, b""
        ev = parse_annotation(rest.decode("ascii", "replace")) if rest.strip() else None
        return [ev] if ev else []


class TextAssembler:
    """Turns data bytes into console text: UTF-8 decoding, CRLF handling,
    ANSI escape stripping, control characters made visible, and an optional
    timestamp at the start of every line.

    timestamps: "abs" (seconds since the capture started), "delta" (seconds
    since the previous line started), or "off". True/False mean abs/off."""

    MODES = ("off", "abs", "delta")

    def __init__(self, timestamps: bool | str = True, inline_errors: bool = True) -> None:
        if timestamps is True:
            timestamps = "abs"
        elif not timestamps:
            timestamps = "off"
        if timestamps not in self.MODES:
            raise ValueError(f"timestamp mode must be one of {self.MODES}")
        self.mode = timestamps
        self.inline_errors = inline_errors
        self.reset()

    @property
    def timestamps(self) -> bool:
        return self.mode != "off"

    def reset(self) -> None:
        self.at_line_start = True
        self._utf8 = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._esc = ""  # pending ANSI escape sequence
        self._prev_line: float | None = None
        # first sample of every line of output, so a line can be found in the signal
        self.block_starts: list[int] = []
        self._block_open = False

    def _emitted(self, text: str, sample: int) -> str:
        if text:
            if not self._block_open:
                self.block_starts.append(sample)
                self._block_open = True
            if text.endswith("\n"):
                self._block_open = False
        return text

    def stamp(self, seconds: float) -> str:
        if self.mode == "delta":
            prev, self._prev_line = self._prev_line, seconds
            delta = seconds - (prev if prev is not None else seconds)
            return f"[{'+' + format(delta, '.6f'):>12}] "
        return f"[{seconds:12.6f}] "

    def feed(self, ev: Event, seconds: float) -> str:
        out = []
        if ev.kind != "data":
            if not self.inline_errors:
                return ""
            if self.at_line_start and self.timestamps:
                out.append(self.stamp(seconds))
                self.at_line_start = False
            tag = {"frame_error": "FE", "parity_error": "PE", "break": "BRK"}.get(ev.kind, "?")
            out.append(f"\u27e8{tag}\u27e9")
            return self._emitted("".join(out), ev.start)
        for ch in self._utf8.decode(bytes([ev.value & 0xFF])):
            out.append(self._emitted(self._char(ch, seconds), ev.start))
        return "".join(out)

    def _char(self, ch: str, seconds: float) -> str:
        if self._esc:  # inside ESC [ ... final-byte
            self._esc += ch
            if len(self._esc) == 2 and ch != "[":
                self._esc = ""          # two-char escape, e.g. ESC c
            elif len(self._esc) > 2 and "@" <= ch <= "~":
                self._esc = ""
            elif len(self._esc) > 32:
                self._esc = ""          # not an escape after all
            return ""
        if ch == "\x1b":
            self._esc = ch
            return ""
        if ch == "\r":
            return ""
        if ch == "\n":
            self.at_line_start = True
            return "\n"
        prefix = ""
        if self.at_line_start:
            self.at_line_start = False
            if self.timestamps:
                prefix = self.stamp(seconds)
        if ch == "\t":
            return prefix + ch
        if ch < " " or ch == "\x7f":
            return prefix + "\u00b7"     # middle dot for other control chars
        return prefix + ch


class HexDumper:
    """Groups data bytes into hexdump rows. A row ends when it is full or
    when the line went quiet for `gap_samples`, so bursts stay visible."""

    def __init__(self, gap_samples: float, width: int = 16) -> None:
        self.gap_samples = gap_samples
        self.width = width
        self.reset()

    def reset(self) -> None:
        self.offset = 0
        self._row: list[int] = []
        self._row_seconds = 0.0
        self._row_sample = 0
        self._last_end: int | None = None
        self.row_starts: list[int] = []   # first sample of every emitted row

    def feed(self, ev: Event, seconds: float) -> list[str]:
        if ev.kind != "data":
            return []
        rows = []
        if self._row and self._last_end is not None and \
                ev.start - self._last_end > self.gap_samples:
            rows += self.flush()
        if not self._row:
            self._row_seconds = seconds
            self._row_sample = ev.start
        self._row.append(ev.value & 0xFF)
        self._last_end = ev.end
        if len(self._row) >= self.width:
            rows += self.flush()
        return rows

    def flush(self) -> list[str]:
        if not self._row:
            return []
        row, self._row = self._row, []
        hexpart = " ".join(f"{b:02X}" for b in row)
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
        line = (f"[{self._row_seconds:12.6f}]  {self.offset:08X}  "
                f"{hexpart:<{self.width * 3 - 1}}  |{asc}|")
        self.offset += len(row)
        self.row_starts.append(self._row_sample)
        return [line]


# --------------------------------------------------------------------------
# devices and files

@dataclass
class Device:
    spec: str              # what to pass to -d, e.g. 'fx2lafw' or 'fx2lafw:conn=1.7'
    description: str
    channels: list[str] = field(default_factory=list)

    @property
    def driver(self) -> str:
        return self.spec.split(":", 1)[0]


_SCAN_RE = re.compile(r"^(\S+) - (.*?)(?: with \d+ channels?: (.*))?$")


def parse_scan(output: str) -> list[Device]:
    devices = []
    for line in output.splitlines():
        m = _SCAN_RE.match(line.strip())
        if m and not line.startswith(("The following", " ")):
            devices.append(Device(m.group(1), m.group(2),
                                  (m.group(3) or "").split()))
    return devices


def scan_devices(timeout: float = 15) -> list[Device]:
    r = subprocess.run([SIGROK_CLI, "--scan"], capture_output=True, text=True,
                       timeout=timeout)
    return parse_scan(r.stdout)


def file_info(path: str | Path, samplerate: int | None = None,
              timeout: float = 30) -> tuple[int | None, list[str]]:
    """(sample rate, logic channel names) of a saved capture."""
    r = subprocess.run([SIGROK_CLI, *file_args(path, samplerate), "--show"],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or f"sigrok-cli could not read {path}")
    rate = None
    chans = []
    for line in r.stdout.splitlines():
        m = re.match(r"^Samplerate: (\d+)", line)
        if m:
            rate = int(m.group(1))
        m = re.match(r"^- (\S+): logic", line)
        if m:
            chans.append(m.group(1))
    return rate, chans


def read_file_samples(path: str | Path, channel: str, samplerate: int | None = None,
                      max_samples: int = 50_000_000) -> bytes:
    """Raw samples of one channel of a saved capture (first max_samples)."""
    with subprocess.Popen(file_samples_cmd(path, channel, samplerate),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
        data = p.stdout.read(max_samples)
        if p.poll() is None:
            p.kill()
        err = p.stderr.read().decode(errors="replace").strip()
        p.wait()
    if not data and err:
        raise RuntimeError(err)
    return data


def capture_samples(driver: str, samplerate: int, channel: str, seconds: float,
                    max_samples: int = 200_000_000) -> bytes:
    """Capture `seconds` of raw samples from an analyzer (continuous mode,
    stopped with SIGINT: fx2lafw's --time captures tend to stop early)."""
    p = subprocess.Popen(raw_capture_cmd(driver, samplerate, channel),
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    chunks: list[bytes] = []
    total = [0]

    def reader():
        while True:
            b = p.stdout.read1(1 << 20) if hasattr(p.stdout, "read1") else p.stdout.read(1 << 20)
            if not b:
                break
            if total[0] < max_samples:
                chunks.append(b)
                total[0] += len(b)

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        t.join(seconds)
    finally:
        if p.poll() is None:
            p.send_signal(signal.SIGINT)
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
        t.join(5)
    data = b"".join(chunks)
    if not data:
        raise RuntimeError(p.stderr.read().decode(errors="replace").strip()
                           or "the analyzer sent no samples")
    return data[:max_samples]


# --------------------------------------------------------------------------
# baud rate / polarity detection

_BIT0 = bytes(i & 1 for i in range(256))


@dataclass
class DetectResult:
    samplerate: int
    samples: int
    edges: int = 0
    idle_level: int | None = None       # 0 = idles low (inverted), 1 = idles high
    bit_samples: float | None = None    # measured samples per bit
    measured_baud: float | None = None
    baud: int | None = None             # snapped to a standard rate
    invert: bool | None = None
    checks: dict = field(default_factory=dict)  # (invert) -> decode stats
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.baud is not None and self.invert is not None

    def summary(self) -> str:
        lines = [f"{self.samples:,} samples at {format_rate(self.samplerate)}Sa/s "
                 f"({self.samples / self.samplerate:.2f} s), {self.edges:,} edges"]
        if self.idle_level is not None:
            lines.append(f"Line idles {'HIGH (normal UART)' if self.idle_level else 'LOW (inverted UART)'}")
        if self.bit_samples:
            lines.append(f"Bit width {self.bit_samples:.2f} samples = "
                         f"{self.bit_samples / self.samplerate * 1e6:.2f} µs "
                         f"-> {self.measured_baud:,.0f} baud")
        if self.baud:
            lines.append(f"Nearest standard rate: {self.baud} baud")
        for inv, st in sorted(self.checks.items()):
            lines.append(f"Decode with invert={'yes' if inv else 'no '}: "
                         f"{st['bytes']} bytes, {st['frame_errors']} frame errors, "
                         f"{st['printable'] * 100:.0f}% printable")
        if self.ok:
            lines.append(f"Result: {self.baud} baud, "
                         f"{'inverted' if self.invert else 'not inverted'}")
        lines += self.notes
        return "\n".join(lines)


def run_lengths(samples: bytes) -> list[tuple[int, int]]:
    """[(level, length), ...] of bit 0 of each sample."""
    bits = samples.translate(_BIT0)
    return [(m.group()[0], m.end() - m.start())
            for m in re.finditer(rb"\x00+|\x01+", bits)]


def estimate_bit_width(lengths: list[int]) -> float | None:
    """Samples per bit from the lengths of the pulses inside UART frames.
    Every pulse is a whole number of bits, so take the shortest common
    length, then refine it by averaging over all pulses up to 10 bits long."""
    if len(lengths) < 10:
        return None
    srt = sorted(lengths)
    # ignore glitches: the shortest 1 % of pulses
    unit = float(srt[len(srt) // 100])
    if unit < 1:
        return None
    for _ in range(3):
        tot_len = tot_bits = 0
        for n in lengths:
            k = round(n / unit)
            if 1 <= k <= 10 and abs(n - k * unit) <= 0.3 * unit + 0.5:
                tot_len += n
                tot_bits += k
        if not tot_bits:
            return None
        unit = tot_len / tot_bits
    return unit


def snap_baud(baud: float, tolerance: float = 0.04) -> int | None:
    best = min(STANDARD_BAUDS, key=lambda b: abs(b - baud) / b)
    return best if abs(best - baud) / best <= tolerance else None


def decode_stats(samples: bytes, samplerate: int, cfg: UartConfig,
                 timeout: float = 120) -> dict:
    """Decode raw samples with sigrok-cli and count bytes and errors."""
    cmd = [SIGROK_CLI, *stdin_args(samplerate), "-P", cfg.decoder_spec("0"),
           "-A", ANNOTATIONS, "--protocol-decoder-samplenum"]
    r = subprocess.run(cmd, input=samples, capture_output=True, timeout=timeout)
    events = AnnotationParser().feed(r.stdout + b"\n")
    data = [e.value for e in events if e.kind == "data"]
    printable = sum(1 for v in data if 32 <= v < 127 or v in (9, 10, 13))
    return {
        "bytes": len(data),
        "frame_errors": sum(e.kind == "frame_error" for e in events),
        "breaks": sum(e.kind == "break" for e in events),
        "printable": printable / len(data) if data else 0.0,
    }


def detect(samples: bytes, samplerate: int, verify: bool = True,
           max_verify_samples: int = 20_000_000) -> DetectResult:
    """Guess baud rate and polarity from raw samples (bit 0 = the line)."""
    res = DetectResult(samplerate, len(samples))
    runs = run_lengths(samples)
    res.edges = max(len(runs) - 1, 0)
    if len(runs) < 22:
        res.notes.append("Too little activity: power-cycle the box (or make it "
                         "print something) during the capture, and check the wiring.")
        return res
    inner = runs[1:-1]  # the first and last pulse are cut off by the capture
    unit = estimate_bit_width([n for _, n in inner])
    if not unit:
        res.notes.append("Could not measure a bit width.")
        return res
    res.bit_samples = unit
    res.measured_baud = samplerate / unit
    res.baud = snap_baud(res.measured_baud)
    if res.baud is None:
        res.baud = int(round(res.measured_baud))
        res.notes.append("The measured rate is not a standard baud rate; using it as is.")
    if unit < 4:
        res.notes.append(f"Only {unit:.1f} samples per bit: raise the sample rate "
                         f"to at least 8x the baud rate ({format_rate(res.baud * 8)}+).")

    # The idle level is the one that holds for longer than a whole frame.
    long_runs = [(lvl, n) for lvl, n in runs if n > 12 * unit]
    if long_runs:
        high = sum(n for lvl, n in long_runs if lvl)
        low = sum(n for lvl, n in long_runs if not lvl)
        res.idle_level = 1 if high >= low else 0
    else:
        res.idle_level = 1 if sum(n for lvl, n in runs if lvl) * 2 >= len(samples) else 0
        res.notes.append("No idle gaps seen; polarity guessed from the duty cycle.")
    res.invert = res.idle_level == 0

    if verify and have_sigrok():
        chunk = samples[:max_verify_samples]
        for inv in (False, True):
            cfg = UartConfig(channel="0", baud=res.baud, invert=inv)
            res.checks[inv] = decode_stats(chunk, samplerate, cfg)

        def badness(st):
            return st["frame_errors"] / max(st["bytes"], 1) - st["printable"]

        best = min(res.checks, key=lambda inv: badness(res.checks[inv]))
        if best != res.invert:
            res.notes.append("The test decode disagreed with the idle level; "
                             "going with the decode.")
            res.invert = best
        st = res.checks[res.invert]
        if st["bytes"] and st["frame_errors"] / st["bytes"] > 0.05:
            res.notes.append("Still many frame errors: the baud rate may be "
                             "non-standard or the signal noisy.")
    return res


# --------------------------------------------------------------------------
# raw samples in memory (for the waveform view) and measuring on them

def edges(bits: bytes, offset: int = 0) -> list[int]:
    """Sample numbers where the line changes level (bits: one 0/1 per byte)."""
    return [offset + m.start() for m in re.finditer(rb"\x00+|\x01+", bits)][1:]


def baud_from_span(span_samples: float, bits: int, samplerate: int) -> float:
    """Baud rate if `bits` bit times take `span_samples` samples."""
    return bits * samplerate / span_samples


class RawBuffer:
    """The raw samples of one line, one byte (0 or 1) per sample, kept in
    memory for the waveform view. Holds at most `cap` samples: beyond that
    the oldest are dropped, but sample numbers stay absolute (they match the
    decoder's). Thread-safe: a capture thread appends, the GUI reads."""

    BLOCK = 256  # summary granularity for drawing zoomed-out views

    def __init__(self, cap: int = 100_000_000) -> None:
        self.cap = cap
        self.lock = threading.Lock()
        self.clear()

    def clear(self) -> None:
        with self.lock:
            self.data = bytearray()
            self.blocks = bytearray()   # per BLOCK: 0 low, 1 high, 2 both
            self.base = 0               # sample number of data[0]
            self.dropped = False

    @property
    def start(self) -> int:
        return self.base

    @property
    def end(self) -> int:
        return self.base + len(self.data)

    def __len__(self) -> int:
        return len(self.data)

    def append(self, chunk: bytes) -> None:
        bits = chunk.translate(_BIT0)
        B = self.BLOCK
        with self.lock:
            self.data += bits
            for i in range(len(self.blocks), len(self.data) // B):
                seg = self.data[i * B:(i + 1) * B]
                self.blocks.append(2 if (0 in seg and 1 in seg) else seg[0])
            if len(self.data) > self.cap:
                drop = (len(self.data) - int(self.cap * 0.8)) // B * B
                del self.data[:drop]
                del self.blocks[:drop // B]
                self.base += drop
                self.dropped = True

    def get(self, s0: float, s1: float) -> bytes:
        """Samples [s0, s1), clipped to what is held."""
        with self.lock:
            a = max(int(s0), self.base) - self.base
            b = min(int(s1), self.base + len(self.data)) - self.base
            return bytes(self.data[a:b]) if b > a else b""

    def column_states(self, x0: float, spp: float, ncols: int) -> bytearray:
        """For drawing: per pixel column of `spp` samples starting at sample
        x0, 0 = all low, 1 = all high, 2 = both, 3 = no samples."""
        out = bytearray(ncols)
        B = self.BLOCK
        with self.lock:
            data, blocks, base = self.data, self.blocks, self.base
            n = len(data)
            for c in range(ncols):
                a = int(x0 + c * spp) - base
                b = max(int(x0 + (c + 1) * spp) - base, a + 1)
                if b <= 0 or a >= n:
                    out[c] = 3
                    continue
                a, b = max(a, 0), min(b, n)
                if b - a > 4 * B and b // B <= len(blocks):
                    seg = blocks[a // B:b // B]
                    out[c] = 2 if (2 in seg or (0 in seg and 1 in seg)) else seg[0]
                else:
                    seg = data[a:b]
                    out[c] = 2 if (0 in seg and 1 in seg) else seg[0]
        return out

    def nearest_edge(self, s: float, radius: float) -> int | None:
        a = max(self.start, int(s - radius))
        es = edges(self.get(a, s + radius + 1), a)
        return min(es, key=lambda e: abs(e - s)) if es else None

    def pulse_at(self, s: float, radius: float) -> tuple[int, int] | None:
        """(first, end) sample of the pulse (run of one level) containing s,
        or None if it is not wholly within s +- radius."""
        a = max(self.start, int(s - radius))
        bits = self.get(a, s + radius + 1)
        for m in re.finditer(rb"\x00+|\x01+", bits):
            if a + m.start() <= s < a + m.end():
                if m.start() == 0 or m.end() == len(bits):
                    return None   # cut off: the edge is beyond the search window
                return a + m.start(), a + m.end()
        return None


# --------------------------------------------------------------------------
# synthetic UART signal (demo replay and tests)

class UartSignal:
    """Encodes bytes as UART samples (one byte per sample, bit 0 = line),
    at real-time pace on request: read(n) always returns n samples, idle
    once the text runs out."""

    def __init__(self, data: bytes, samplerate: int, baud: int = DEMO_BAUD,
                 invert: bool = DEMO_INVERTED, line_gap: float = 0.02,
                 lead_in: float = 0.3, data_bits: int = 8) -> None:
        self.data = data
        self.samplerate = samplerate
        self.spb = samplerate / baud
        self.invert = invert
        self.data_bits = data_bits
        self.line_gap = line_gap
        self.pos = 0
        self._t = 0.0           # fractional sample position of the next edge
        self._emitted = 0       # whole samples handed out so far
        self._pending = bytearray()
        self._idle(lead_in * samplerate)

    @property
    def done(self) -> bool:
        return self.pos >= len(self.data)

    def _level(self, level: int, duration: float) -> None:
        end = self._t + duration
        n = int(round(end)) - int(round(self._t))
        self._pending += bytes([level ^ self.invert]) * n
        self._t = end

    def _idle(self, duration: float) -> None:
        self._level(1, duration)

    def _encode(self, b: int) -> None:
        self._level(0, self.spb)                       # start bit
        for i in range(self.data_bits):
            self._level((b >> i) & 1, self.spb)        # LSB first
        self._level(1, self.spb)                       # stop bit
        if b == 0x0A and self.line_gap:
            self._idle(self.line_gap * self.samplerate)

    def read(self, n: int) -> bytes:
        while len(self._pending) < n and not self.done:
            self._encode(self.data[self.pos])
            self.pos += 1
        if len(self._pending) < n:
            self._idle(n - len(self._pending))
        out = bytes(self._pending[:n])
        del self._pending[:n]
        self._emitted += n
        return out

    def read_all(self, tail: float = 0.01) -> bytes:
        while not self.done:
            self._encode(self.data[self.pos])
            self.pos += 1
        self._idle(tail * self.samplerate)
        out = bytes(self._pending)
        self._pending.clear()
        return out


# --------------------------------------------------------------------------
# command line

def _cfg_from_args(a) -> UartConfig:
    return UartConfig(channel=a.channel, baud=a.baud, invert=not a.normal,
                      data_bits=a.data_bits, parity=a.parity, stop_bits=a.stop_bits)


def cmd_scan(a) -> int:
    devs = scan_devices()
    if not devs:
        print("No analyzer found. Check the USB cable, permissions (REQUIREMENTS.md), "
              "or whether PulseView/sigrok-cli is already using it.")
        return 1
    for d in devs:
        print(f"{d.spec:24} {d.description}  [{' '.join(d.channels)}]")
    return 0


def cmd_detect(a) -> int:
    if a.file:
        rate = parse_rate(a.samplerate) if a.samplerate else None
        file_rate, chans = file_info(a.file, rate)
        rate = file_rate or rate
        if not rate:
            print("error: unknown sample rate, pass --samplerate", file=sys.stderr)
            return 2
        channel = a.channel if a.channel in chans else (chans[0] if chans else a.channel)
        if channel != a.channel:
            print(f"(channel {a.channel} not in file; using {channel})")
        samples = read_file_samples(a.file, channel, rate)
    else:
        rate = parse_rate(a.samplerate or "1m")
        print(f"Capturing {a.seconds:g} s from {a.driver} {a.channel} at "
              f"{format_rate(rate)}Sa/s - power-cycle the box now...", flush=True)
        samples = capture_samples(a.driver, rate, a.channel, a.seconds)
    res = detect(samples, rate)
    print(res.summary())
    if res.ok:
        flag = "" if res.invert else " -n"
        print(f"\nDecode with: ./sigrok_uart.py decode FILE -b {res.baud}{flag}")
    return 0 if res.ok else 1


def cmd_decode(a) -> int:
    rate = parse_rate(a.samplerate) if a.samplerate else None
    file_rate, chans = file_info(a.file, rate)
    rate = file_rate or rate
    cfg = _cfg_from_args(a)
    if chans and cfg.channel not in chans:
        cfg.channel = chans[0]
    cmd = decode_cmd(file_args(a.file, rate), cfg)
    if a.verbose:
        print("+ " + shell_join(cmd), file=sys.stderr)
    asm = TextAssembler("delta" if a.delta else "abs" if a.timestamps else "off")
    parser = AnnotationParser()
    counts = {"data": 0, "frame_error": 0, "parity_error": 0, "break": 0, "other": 0}
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as p:
        for chunk in iter(lambda: p.stdout.read1(65536), b""):
            for ev in parser.feed(chunk):
                counts[ev.kind] += 1
                sys.stdout.write(asm.feed(ev, ev.start / rate))
        for ev in parser.flush():
            counts[ev.kind] += 1
            sys.stdout.write(asm.feed(ev, ev.start / rate))
    sys.stdout.flush()
    print(f"\n-- {counts['data']} bytes, {counts['frame_error']} frame errors, "
          f"{counts['parity_error']} parity errors, {counts['break']} breaks",
          file=sys.stderr)
    return p.returncode


def cmd_simulate(a) -> int:
    rate = parse_rate(a.samplerate)
    data = Path(a.text).read_bytes()
    sig = UartSignal(data, rate, baud=a.baud, invert=not a.normal, line_gap=a.line_gap)
    raw = sig.read_all()
    out = Path(a.output)
    if out.suffix.lower() in (".bin", ".raw"):
        out.write_bytes(raw)
    else:
        r = subprocess.run(to_sr_cmd("-", rate, out, a.channel),
                           input=raw, capture_output=True)
        if r.returncode:
            print(r.stderr.decode(errors="replace"), file=sys.stderr)
            return r.returncode
    print(f"wrote {out}: {len(data)} bytes as {len(raw):,} samples at "
          f"{format_rate(rate)}Sa/s, {a.baud} baud, "
          f"{'normal' if a.normal else 'inverted'}, channel {a.channel}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("scan", help="list analyzers").set_defaults(func=cmd_scan)

    def uart_opts(p):
        p.add_argument("-c", "--channel", default="D0")
        p.add_argument("-r", "--samplerate", help="e.g. 1m (default: from the file, or 1m)")

    d = sub.add_parser("detect", help="guess baud rate and polarity")
    uart_opts(d)
    d.add_argument("-f", "--file", help="analyse a saved capture instead of the analyzer")
    d.add_argument("-d", "--driver", default="fx2lafw")
    d.add_argument("-s", "--seconds", type=float, default=5)
    d.set_defaults(func=cmd_detect)

    c = sub.add_parser("decode", help="decode a saved capture to text")
    c.add_argument("file")
    uart_opts(c)
    c.add_argument("-b", "--baud", type=int, default=115200)
    c.add_argument("-n", "--normal", action="store_true", help="signal is NOT inverted")
    c.add_argument("--data-bits", type=int, default=8)
    c.add_argument("--parity", default="none", choices=PARITIES)
    c.add_argument("--stop-bits", type=float, default=1.0)
    c.add_argument("-t", "--timestamps", action="store_true", help="seconds since the start")
    c.add_argument("-T", "--delta", action="store_true", help="seconds since the previous line")
    c.add_argument("-v", "--verbose", action="store_true", help="print the sigrok-cli command")
    c.set_defaults(func=cmd_decode)

    s = sub.add_parser("simulate", help="encode a text file as a UART capture")
    s.add_argument("text")
    s.add_argument("-o", "--output", required=True, help=".sr (default) or .bin")
    s.add_argument("-c", "--channel", default="D0")
    s.add_argument("-r", "--samplerate", default="1m")
    s.add_argument("-b", "--baud", type=int, default=DEMO_BAUD)
    s.add_argument("-n", "--normal", action="store_true", help="idle-high (not inverted)")
    s.add_argument("--line-gap", type=float, default=0.02, help="idle seconds after each newline")
    s.set_defaults(func=cmd_simulate)

    a = ap.parse_args(argv)
    if not have_sigrok() and a.cmd != "simulate":
        print("error: sigrok-cli not found (./install.sh)", file=sys.stderr)
        return 1
    try:
        return a.func(a)
    except (RuntimeError, ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
