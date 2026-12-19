# Reading a UART with sigrok-cli

Notes from working out how to get a UART console out of a cheap USB logic
analyzer with `sigrok-cli`, and how `uart_gui.py` and `sigrok_uart.py` use
it. Everything here was checked with sigrok-cli 0.7.2 / libsigrok 0.5.2 /
libsigrokdecode 0.5.3 (Ubuntu 26.04), mostly on synthetic signals and the
`demo` driver. The analyzer-specific notes come from an fx2lafw
"Saleae Logic" clone.

## The pipeline

```
analyzer ──USB──► libsigrok driver ──samples──► uart decoder ──► bytes / annotations
                  (-d fx2lafw)                  (-P uart:…)       (-B / -A)
```

sigrok-cli can run all three steps in one process, or you can split
capture and decoding into two processes joined by a pipe. Two processes let
you keep the raw samples while decoding them live.

## Recipes

Find the analyzer and see what it supports:

```bash
sigrok-cli --scan
sigrok-cli -d fx2lafw --show          # sample rates, channels, triggers
sigrok-cli -P uart --show             # every uart decoder option
```

### Live bytes, like a serial terminal

```bash
sigrok-cli -d fx2lafw -c samplerate=1m -C D0 --continuous \
  -P uart:rx=D0:baudrate=115200:invert_rx=yes -B uart=rx
```

`-B uart=rx` writes the decoded bytes as they are, so they can go straight to
a terminal, `tee` or a file.

### Bytes with timestamps and errors

```bash
sigrok-cli -d fx2lafw -c samplerate=1m -C D0 --continuous \
  -P uart:rx=D0:baudrate=115200:invert_rx=yes:format=hex \
  -A uart=rx-data:rx-parity-err:rx-warnings:rx-break \
  --protocol-decoder-samplenum
```

```
2009-2079 uart-1: 0A
2396-2466 uart-1: 4C
2095-2104 uart-1: Frame error
2017-2387 uart-1: Break condition
```

- `--protocol-decoder-samplenum` adds the first and last sample of each item.
  Time = sample ÷ sample rate, so `2396` at 1 MS/s is 2.396 ms. This is how
  the GUI gets a timestamp for every line.
- `format=hex` makes every byte two hex digits. The default `ascii` format
  prints non-printable bytes in forms you would have to parse back.
- `-A uart=a:b:c` picks annotation classes. Parity errors are their own class
  (`rx-parity-err`) and are not part of `rx-warnings`.
- The warning texts are `Frame error`, `Parity error` and `Break condition`.

`--protocol-decoder-jsontrace` prints the same data as Chrome trace events
(`{"ph":"B","ts":2009.0,…,"name":"0A"}`), which you can view in
`chrome://tracing` or Perfetto.

### Save a capture, decode it later

```bash
# capture 5 s (works with the demo driver; with fx2lafw, see the gotchas below)
sigrok-cli -d fx2lafw -c samplerate=1m -C D0 --time 5000 -o boot.sr

# decode it as often as you like, with any settings
sigrok-cli -i boot.sr -P uart:rx=D0:baudrate=115200:invert_rx=yes -B uart=rx
pulseview boot.sr
```

`.sr` files are compressed: 8.1 M samples (8 s at 1 MS/s) of this UART are
59 KB.

### Decode live and keep the raw samples

When `-P` is given, `-o` is ignored (no file is written). Split capture and
decoding into two processes instead:

```bash
sigrok-cli -d fx2lafw -c samplerate=1m -C D0 --continuous -O binary \
  | tee boot.bin \
  | sigrok-cli -i - -I binary:numchannels=1:samplerate=1000000 \
      -P uart:rx=0:baudrate=115200:invert_rx=yes -B uart=rx

# afterwards: turn the raw samples into a .sr, naming the channel D0 again
sigrok-cli -i boot.bin -I binary:numchannels=1:samplerate=1000000 -C 0=D0 -o boot.sr
```

- `-O binary` writes one byte per sample. The selected channels are packed
  into the low bits in the order given to `-C`, so with `-C D0` the line is
  bit 0.
- Raw input names its channels `0`, `1`, … rather than `D0`. Use `rx=0` in
  the decoder, and `-C 0=D0` to rename the channel when converting.
- At 1 MS/s the raw stream is 1 MB/s, about 3.6 GB per hour. Compress it to
  `.sr` when the capture ends.

The GUI always captures this way, with Python standing in for `tee`: the
raw samples feed the waveform view (the last 100 M samples are kept in
memory) and, with "Save raw samples", a `.bin` file that becomes a `.sr`.
Reading the capture and feeding the decoder run on their own threads, and
the decoder is fed from a queue. A slow decoder or a busy window then never
holds up the analyzer: the decoder catches up from memory.

## Gotchas

| Problem | What happens | What to do |
|---|---|---|
| `-I binary:samplerate=1m` | The input format takes **Hz only**. `1m` is read as **1 Hz** and the decode is garbage, with no error. | Write `samplerate=1000000`. (`-c samplerate=1m` on a device is fine.) |
| `--continuous -o file.sr`, stopped with Ctrl-C | sigrok-cli exits with code 0 but **writes no file**. | Use `--time`/`--samples`, or `-O binary` and convert as shown above. |
| `-o` together with `-P` | The file is silently not written. | Use two processes. |
| Output through a pipe | stdout is block-buffered (4 KB), so a slow console arrives in bursts. | `stdbuf -oL sigrok-cli …` |
| Stopping `--continuous` | It stops on a key press on a terminal. EOF on a piped stdin did not stop it (tested with the demo driver). | Send SIGINT (`kill -INT`). It flushes and exits cleanly. |
| fx2lafw `--time` / `--triggers` | Long or triggered captures stopped early ("Device only sent N samples"). | Use `--continuous` and stop it yourself. |
| Two programs on one analyzer | The second one does not find the device. | Close PulseView or other sigrok-cli instances first. |

## Choosing settings

- **Sample rate:** at least 8× the baud rate (≥ 1 MS/s for 115200). The
  decoder samples the middle of each bit, so below about 4× it misreads bits.
  More doesn't help a clean signal but costs USB bandwidth.
- **Polarity:** a normal TTL UART idles **high**. If the line idles low, use
  `invert_rx=yes`. A wrong polarity shows up as many `Frame error` and
  `Break condition` annotations and garbage such as `=====` turning into
  `aaaaa`.
- **Stop bits:** the decoder accepts 0.0, 0.5, 1.0 and 1.5 (not 2).
  It only *checks* stop bits, and `1.0` also decodes a 2-stop-bit signal.

## Detecting baud rate and polarity

`sigrok-cli` has no auto-baud, so `sigrok_uart.py detect` (and the GUI's
Auto-detect button) works it out from raw samples:

1. Capture a few seconds with `-O binary` while the device is talking (e.g.
   while it boots).
2. Measure how long the line stays at each level. Every pulse inside a frame
   is a whole number of bits long, so take the shortest common pulse as one
   bit, then refine it by averaging all pulses up to 10 bits long. At 1 MS/s,
   115200 baud measures as 8.68 samples per bit, i.e. 115,201 baud.
3. Snap to the nearest standard rate (within 4 %).
4. Polarity: the level that holds for longer than a whole frame is the idle
   level.
5. Check by decoding the samples with sigrok-cli at both polarities and
   keeping the one with fewer frame errors and more printable text.

```text
$ ./sigrok_uart.py detect -f examples/boot-inverted-115200.sr
8,105,799 samples at 1mSa/s (8.11 s), 69,422 edges
Line idles LOW (inverted UART)
Bit width 8.68 samples = 8.68 µs -> 115,201 baud
Nearest standard rate: 115200 baud
Decode with invert=no : 11702 bytes, 819 frame errors, 45% printable
Decode with invert=yes: 11702 bytes, 0 frame errors, 100% printable
Result: 115200 baud, inverted
```

The tests check this from 9600 to 921600 baud, at both polarities.

### By hand, from the waveform

The GUI's waveform pane does the same steps visibly. The step-by-step
guide with screenshots is [docs/BAUD-AND-POLARITY.md](docs/BAUD-AND-POLARITY.md).
In short:

- **Cursors:** put A and B on two edges and enter how many bit times lie
  between them; baud = bits × sample rate ÷ samples between the cursors.
  Each cursor sits within ±1 sample of the true edge, so the reading is good
  to about ±(100 ÷ samples spanned) %. One bit at 1 MS/s and 115200 baud is
  only 8.68 samples, so a single pulse reads as 8 or 9 samples (about ±12 %).
  Spanning a whole frame (start bit to the next start bit, 10 bits) or a
  run of bytes gets well under 1 %.
- **Histogram:** the pulse widths in view, with dotted lines at 1, 2, 3 …
  times the estimated bit width (step 2 above). If the bars sit on the
  lines, the estimate is right; bars between the lines mean noise or a
  non-UART signal.
- **Detect (view / all):** steps 2–5 on the visible samples or the whole
  capture.

## Not done yet

- **Both directions:** the decoder takes `rx` and `tx` together
  (`-P uart:rx=D0:tx=D1 -A uart=rx-data:tx-data`). The GUI decodes one line.
- **Sending:** a logic analyzer only listens. Typing into the console would
  need a USB-serial adapter (with an inverter, for an inverted line) on the
  device's RX.
