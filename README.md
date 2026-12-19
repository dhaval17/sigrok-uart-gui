# sigrok-uart-gui

A desktop console for reading a UART through a USB logic analyzer, built on
`sigrok-cli`. It is useful when a plain USB-serial adapter can't read the
line: an **inverted** TX, an unknown baud rate, or when you want timestamps
and the raw waveform as well as the text.

![Console, with the waveform of the clicked line and a baud-rate measurement](docs/images/waveform.png)

## Features

- **Sources:** a live logic analyzer (any sigrok driver, e.g. fx2lafw
  "Saleae Logic" clones), a saved capture (`.sr`, `.vcd`, raw `.bin`), or a
  **demo replay** that needs no hardware.
- **Console** with a timestamp per line, taken from the sample position of
  the line's first byte: either time since the start, or the gap since the
  previous line (handy for seeing which boot step is slow). It colours
  errors, warnings, OK and hex numbers, and has find (Ctrl+F), auto-scroll,
  line wrap, font zoom, and decode errors shown inline (`⟨FE⟩` frame error,
  `⟨PE⟩` parity error, `⟨BRK⟩` break).
- **Hex dump** that starts a new row when the line goes quiet, so bursts
  stay visible.
- **Waveform** of the raw line under the console, with the decoded frames
  drawn below it: start bit, each data bit, stop bit, the byte and any
  errors. Wheel to zoom (down to single samples), drag to pan, **click a
  console or hex line to jump to it**, and Follow to watch a live capture.
- **Baud rate from the waveform, by hand:** click to place cursor A,
  right-click for B (they snap to edges), say how many bits lie between
  them, and read off the baud rate, the nearest standard rate and how
  accurate the reading is. Double-click a pulse to measure it. **Use** puts
  the result in the UART settings.
- **Baud rate from the waveform, automatically:** a histogram of the pulse
  widths in view shows the bunches at 1, 2, 3 … bit times and the bit
  width they give. **Detect (view)** / **Detect (all)** also work out the
  polarity and check the result by decoding with sigrok-cli; **Apply** uses
  it.

  **Step-by-step guide:** [docs/BAUD-AND-POLARITY.md](docs/BAUD-AND-POLARITY.md)
  covers how to tell an inverted line from a normal one and how to measure
  the baud rate by hand or automatically, with worked examples on the
  bundled capture. The **?** button in the waveform header opens it.
- **Auto-detect** of baud rate and polarity from the raw signal (see
  [SIGROK.md](SIGROK.md#detecting-baud-rate-and-polarity)). A banner warns
  when many frames fail to decode.
- **Save raw samples** as `.sr` while decoding live, and open them in
  PulseView.
- **sigrok-cli tab** showing every command the app runs, so you can copy
  them into a terminal.
- Text log of every session in `logs/`.
- Dark theme, a settings sidebar you can hide (Ctrl+B), live bytes/s in the
  status bar, and drag-and-drop: drop a `.sr` file on the window to decode
  it, or a text file to replay it as a demo signal. The window remembers
  its settings and layout.

| Down to the bits and samples | Wrong polarity: errors flagged |
|---|---|
| ![Waveform zoomed to single bits](docs/images/waveform-bits.png) | ![Wrong polarity](docs/images/wrong-polarity.png) |

| Live demo replay | Hex view |
|---|---|
| ![Console during the demo replay](docs/images/console.png) | ![Hex view](docs/images/hex.png) |

The screenshots show the demo replay and the example capture: a real
set-top-box boot log re-encoded as an inverted 115200-baud signal.

## Install

Debian/Ubuntu:

```bash
./install.sh              # sigrok-cli, fx2lafw firmware, PyQt5
./install.sh --pulseview  # also PulseView, to view saved captures
./install.sh --dry-run    # show what it would do
```

Or by hand: `sudo apt install sigrok-cli sigrok-firmware-fx2lafw python3-pyqt5`.
No pip packages are needed.

## Use

```bash
./uart_gui.py
```

1. Wire analyzer **GND → device GND** and **CH1 (sigrok `D0`) → device TX**.
   Leave VCC unconnected.
2. Choose **Logic analyzer** and press **Scan** if it isn't listed.
3. Set the baud rate and polarity, or press **Auto-detect** and make the
   device print something (e.g. power it on) during the capture. Don't
   know them? See [docs/BAUD-AND-POLARITY.md](docs/BAUD-AND-POLARITY.md).
4. **Start** (F5), then power the device on.

No hardware? Choose **Demo replay** and press Start, or drop
`examples/boot-inverted-115200.sr` on the window.

| Key | Does |
|---|---|
| F5 | Start / stop |
| Ctrl+O | Open and decode a capture |
| Ctrl+F, F3, Shift+F3 | Find, next, previous |
| Ctrl+B | Show / hide the settings sidebar |
| Ctrl+J | Show / hide the waveform |
| Ctrl+ + / Ctrl+ - / Ctrl+0 | Bigger / smaller / default font |
| Ctrl+L | Clear |
| Ctrl+S | Save the console text |

## Command line

`sigrok_uart.py` is the GUI's backend and also works on its own:

```bash
./sigrok_uart.py scan                                   # list analyzers
./sigrok_uart.py detect --seconds 5                     # live: guess baud + polarity
./sigrok_uart.py detect -f examples/boot-inverted-115200.sr
./sigrok_uart.py decode examples/boot-inverted-115200.sr -t        # text with timestamps
./sigrok_uart.py decode examples/boot-inverted-115200.sr -T        # ... gap since previous line
./sigrok_uart.py simulate examples/boot-log.txt -o test.sr -b 57600 -n   # make test captures
```

[SIGROK.md](SIGROK.md) lists the plain `sigrok-cli` commands behind all of
this, and the gotchas found along the way.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The tests encode text as UART signals and decode them with the real
`sigrok-cli`, so they need no analyzer. They cover several baud rates and
both polarities.

## Files

| File | What it is |
|---|---|
| `uart_gui.py` | The GUI (PyQt5) |
| `waveform.py` | The waveform pane: drawing, cursors, pulse-width histogram |
| `sigrok_uart.py` | sigrok-cli commands, output parsing, auto-detect, raw-sample buffer, signal simulator; CLI |
| `SIGROK.md` | sigrok-cli recipes and gotchas for UART work |
| `docs/BAUD-AND-POLARITY.md` | Guide: finding the baud rate and polarity from the waveform |
| `examples/` | A boot log as text and as a 1 MS/s inverted-UART capture |
| `assets/` | Images used by the GUI's theme |
| `install.sh` | Installs the Debian/Ubuntu packages |
| `logs/` | Session logs and saved captures (not committed) |

## License

[MIT](LICENSE)
