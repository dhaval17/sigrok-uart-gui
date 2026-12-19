"""Tests for sigrok_uart.py. Run: python3 -m unittest discover -s tests

Tests marked 'needs sigrok-cli' push synthetic UART signals through the real
sigrok-cli and its uart decoder, so no analyzer is needed.
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sigrok_uart as su  # noqa: E402

TEXT = b"\r\nLZMA Decompression...ok\r\nHardware Initialize...\r\n" \
       b"[MAPI_MEMINFO] 64M MIU: System Memory Usage\r\nlogin: "
needs_sigrok = unittest.skipUnless(su.have_sigrok(), "needs sigrok-cli")


class Rates(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(su.parse_rate("1m"), 1_000_000)
        self.assertEqual(su.parse_rate("500k"), 500_000)
        self.assertEqual(su.parse_rate("24 MHz"), 24_000_000)
        self.assertEqual(su.parse_rate("2.5m"), 2_500_000)
        self.assertEqual(su.parse_rate(8000), 8000)
        with self.assertRaises(ValueError):
            su.parse_rate("fast")

    def test_format(self):
        self.assertEqual(su.format_rate(1_000_000), "1m")
        self.assertEqual(su.format_rate(250_000), "250k")
        self.assertEqual(su.format_rate(1234), "1234")

    def test_snap(self):
        self.assertEqual(su.snap_baud(115_201), 115200)
        self.assertEqual(su.snap_baud(9_700), 9600)
        self.assertIsNone(su.snap_baud(100_000))


class Parsing(unittest.TestCase):
    def test_annotations(self):
        ev = su.parse_annotation("2009-2079 uart-1: 0A")
        self.assertEqual((ev.start, ev.end, ev.kind, ev.value), (2009, 2079, "data", 10))
        self.assertEqual(su.parse_annotation("2095-2104 uart-1: Frame error").kind, "frame_error")
        self.assertEqual(su.parse_annotation("1-9 uart-1: Parity error").kind, "parity_error")
        self.assertEqual(su.parse_annotation("2017-2387 uart-1: Break condition").kind, "break")
        self.assertEqual(su.parse_annotation("5-6 uart-1: 1FF").value, 0x1FF)  # 9 data bits
        self.assertIsNone(su.parse_annotation("garbage"))

    def test_parser_split_lines(self):
        p = su.AnnotationParser()
        self.assertEqual(p.feed(b"1-2 uart-1: 4"), [])
        evs = p.feed(b"C\n3-4 uart-1: 5A\n5-6 ua")
        self.assertEqual([e.value for e in evs], [0x4C, 0x5A])
        self.assertEqual([e.value for e in p.feed(b"rt-1: 4D\n")], [0x4D])

    def test_scan(self):
        out = ("The following devices were found:\n"
               "demo - Demo device with 13 channels: D0 D1 D2 D3 D4 D5 D6 D7 A0 A1 A2 A3 A4\n"
               "fx2lafw:conn=1.7 - Saleae Logic with 8 channels: D0 D1 D2 D3 D4 D5 D6 D7\n")
        devs = su.parse_scan(out)
        self.assertEqual([d.spec for d in devs], ["demo", "fx2lafw:conn=1.7"])
        self.assertEqual(devs[1].driver, "fx2lafw")
        self.assertEqual(devs[1].description, "Saleae Logic")
        self.assertEqual(devs[1].channels[:2], ["D0", "D1"])


def data_events(data: bytes, spacing: int = 100):
    return [su.Event(i * spacing, i * spacing + 80, "data", b) for i, b in enumerate(data)]


class Text(unittest.TestCase):
    def render(self, data, **kw):
        asm = su.TextAssembler(**kw)
        return "".join(asm.feed(e, e.start / 1e6) for e in data_events(data))

    def test_crlf_and_timestamps(self):
        out = self.render(b"ab\r\ncd\r\n", timestamps=True)
        self.assertEqual(out, "[    0.000000] ab\n[    0.000400] cd\n")

    def test_delta_timestamps(self):
        out = self.render(b"ab\ncd\nef\n", timestamps="delta")
        self.assertEqual(out, "[   +0.000000] ab\n[   +0.000300] cd\n[   +0.000300] ef\n")
        with self.assertRaises(ValueError):
            su.TextAssembler("sometimes")

    def test_ansi_and_control(self):
        out = self.render(b"\x1b[1;32mOK\x1b[0m\x07!", timestamps=False)
        self.assertEqual(out, "OK\u00b7!")

    def test_utf8(self):
        self.assertEqual(self.render("µs ✓".encode(), timestamps=False), "µs ✓")

    def test_errors_inline(self):
        asm = su.TextAssembler(timestamps=False)
        self.assertEqual(asm.feed(su.Event(0, 9, "frame_error"), 0), "\u27e8FE\u27e9")
        asm.inline_errors = False
        self.assertEqual(asm.feed(su.Event(0, 9, "frame_error"), 0), "")

    def test_hexdump_gaps(self):
        h = su.HexDumper(gap_samples=500)
        evs = data_events(b"0123456789ABCDEFxy")           # 16 -> full row, then 2
        evs.append(su.Event(10_000, 10_080, "data", ord("z")))  # after a gap
        rows = []
        for e in evs:
            rows += h.feed(e, e.start / 1e6)
        rows += h.flush()
        self.assertEqual(len(rows), 3)
        self.assertIn("|0123456789ABCDEF|", rows[0])
        self.assertIn("00000010  78 79", rows[1])
        self.assertIn("00000012  7A", rows[2])


class Signal(unittest.TestCase):
    def test_pacing(self):
        sig = su.UartSignal(b"hi", 1_000_000, lead_in=0)
        a = sig.read(10)
        self.assertEqual(len(a), 10)
        self.assertEqual(a[0], 1)              # inverted: start bit is high
        rest = sig.read(1000)
        self.assertEqual(len(rest), 1000)      # pads with idle
        self.assertTrue(sig.done)
        self.assertEqual(rest[-1], 0)          # inverted idle is low

    def test_run_lengths(self):
        self.assertEqual(su.run_lengths(b"\x00\x00\x01\x03\x02"), [(0, 2), (1, 2), (0, 1)])


class LineStarts(unittest.TestCase):
    def test_block_starts(self):
        asm = su.TextAssembler(timestamps=False)
        text = "".join(asm.feed(e, 0) for e in data_events(b"ab\n\ncd\n"))
        self.assertEqual(text.split("\n")[:3], ["ab", "", "cd"])
        # one start per output line: 'a' at 0, the empty line's \n at 300, 'c' at 400
        self.assertEqual(asm.block_starts, [0, 300, 400])

    def test_hex_row_starts(self):
        h = su.HexDumper(gap_samples=500, width=4)
        evs = data_events(b"abcdef")
        for e in evs:
            h.feed(e, 0)
        h.flush()
        self.assertEqual(h.row_starts, [0, 400])


class Raw(unittest.TestCase):
    def test_buffer_and_states(self):
        b = su.RawBuffer(cap=10_000)
        b.append(b"\x00" * 1000 + b"\x01" * 1000 + b"\x02\x03" * 500)  # bit 0 only
        self.assertEqual((b.start, b.end), (0, 3000))
        self.assertEqual(b.get(998, 1002), b"\x00\x00\x01\x01")
        st = b.column_states(0, 500, 6)
        self.assertEqual(list(st), [0, 0, 1, 1, 2, 2])
        st = b.column_states(0, 1500, 3)                # wide columns use the block summary
        self.assertEqual(list(st), [2, 2, 3])

    def test_cap_keeps_absolute_numbers(self):
        b = su.RawBuffer(cap=4096)
        b.append(b"\x00" * 4000)
        b.append(b"\x01" * 4000)
        self.assertLessEqual(len(b), 4096)
        self.assertTrue(b.dropped)
        self.assertEqual(b.end, 8000)
        self.assertEqual(b.get(7990, 8000), b"\x01" * 10)
        self.assertEqual(b.get(0, 10), b"")             # dropped

    def test_edges_and_pulses(self):
        b = su.RawBuffer()
        b.append(b"\x00" * 10 + b"\x01" * 9 + b"\x00" * 20)
        self.assertEqual(su.edges(b.get(0, 39)), [10, 19])
        self.assertEqual(b.nearest_edge(12, 5), 10)
        self.assertEqual(b.nearest_edge(17, 5), 19)
        self.assertIsNone(b.nearest_edge(30, 3))
        self.assertEqual(b.pulse_at(14, 100), (10, 19))
        self.assertIsNone(b.pulse_at(14, 3))            # edges outside the window

    def test_baud_from_span(self):
        rate = 1_000_000
        sig = su.UartSignal(TEXT, rate, lead_in=0.001).read_all()
        b = su.RawBuffer()
        b.append(sig)
        es = su.edges(b.get(0, len(sig)))
        # first edge is a start bit; the start bit of the next byte is 10 bits on
        first = es[0]
        nxt = min(e for e in es if e > first + 9.5 * rate / 115200)
        self.assertAlmostEqual(su.baud_from_span(1000, 1, rate), 1000)
        self.assertEqual(su.snap_baud(su.baud_from_span(nxt - first, 10, rate)), 115200)


def decode(samples: bytes, rate: int, cfg: su.UartConfig) -> bytes:
    cmd = [su.SIGROK_CLI, *su.stdin_args(rate), "-P", cfg.decoder_spec("0"),
           "-A", su.ANNOTATIONS, "--protocol-decoder-samplenum"]
    out = subprocess.run(cmd, input=samples, capture_output=True, check=True).stdout
    evs = su.AnnotationParser().feed(out + b"\n")
    return bytes(e.value for e in evs if e.kind == "data")


@needs_sigrok
class WithSigrok(unittest.TestCase):
    def test_roundtrip_inverted(self):
        rate = 1_000_000
        samples = su.UartSignal(TEXT, rate).read_all()
        self.assertEqual(decode(samples, rate, su.UartConfig(baud=115200, invert=True)), TEXT)

    def test_wrong_polarity_gives_errors(self):
        rate = 1_000_000
        samples = su.UartSignal(TEXT, rate).read_all()
        st = su.decode_stats(samples, rate, su.UartConfig(channel="0", invert=False))
        self.assertGreater(st["frame_errors"], 0)

    def test_detect(self):
        for baud, inv, rate in ((115200, True, 1_000_000), (115200, False, 2_000_000),
                                (9600, False, 200_000), (57600, True, 4_000_000),
                                (921600, False, 24_000_000)):
            with self.subTest(baud=baud, inverted=inv, rate=rate):
                samples = su.UartSignal(TEXT * 4, rate, baud=baud, invert=inv).read_all()
                res = su.detect(samples, rate)
                self.assertEqual(res.baud, baud, res.summary())
                self.assertEqual(res.invert, inv, res.summary())

    def test_detect_no_activity(self):
        res = su.detect(b"\x00" * 100_000, 1_000_000)
        self.assertFalse(res.ok)

    def test_simulate_and_file_decode(self):
        with tempfile.TemporaryDirectory() as d:
            text = Path(d) / "t.txt"
            text.write_bytes(TEXT)
            sr = Path(d) / "t.sr"
            self.assertEqual(su.main(["simulate", str(text), "-o", str(sr)]), 0)
            rate, chans = su.file_info(sr)
            self.assertEqual((rate, chans), (1_000_000, ["D0"]))
            samples = su.read_file_samples(sr, "D0")
            self.assertEqual(su.detect(samples, rate).baud, 115200)
            cmd = su.decode_cmd(su.file_args(sr), su.UartConfig())
            out = subprocess.run(cmd, capture_output=True, check=True).stdout
            evs = su.AnnotationParser().feed(out + b"\n")
            self.assertEqual(bytes(e.value for e in evs if e.kind == "data"), TEXT)


if __name__ == "__main__":
    unittest.main()
