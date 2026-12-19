# sigrok-uart-gui

A desktop console for reading a UART through a USB logic analyzer, built on
`sigrok-cli`. It is useful when a plain USB-serial adapter can't read the
line: an **inverted** TX, an unknown baud rate, or when you want timestamps
and the raw waveform as well as the text.

![Console with timestamps](docs/images/console.png)

## Features

- **Sources:** a live logic analyzer (any sigrok driver, e.g. fx2lafw
  "Saleae Logic" clones), a saved capture (`.sr`, `.vcd`, raw `.bin`), or a
  **demo replay** that needs no hardware.
- **Console** with a timestamp per line (from the sample position of the
  line's first byte), colour for errors/warnings/OK/hex numbers, find
  (Ctrl+F), auto-scroll, and decode errors shown inline (`⟨FE⟩` frame error,
  `⟨PE⟩` parity error, `⟨BRK⟩` break).
- **Hex dump** that starts a new row when the line goes quiet, so bursts
  stay visible.
- **Auto-detect** of baud rate and polarity from the raw signal (see
  [SIGROK.md](SIGROK.md#detecting-baud-rate-and-polarity)). It warns when
  many frames fail to decode.
- **Save raw samples** as `.sr` while decoding live, and open them in
  PulseView.
- **sigrok-cli tab** showing every command the app runs, so you can copy
  them into a terminal.
- Text log of every session in `logs/`.

| Hex view | Wrong polarity: errors flagged |
|---|---|
| ![Hex view](docs/images/hex.png) | ![Wrong polarity](docs/images/wrong-polarity.png) |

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
   device print something (e.g. power it on) during the capture.
4. **Start** (F5), then power the device on.

No hardware? Choose **Demo replay** and press Start. Or choose
**Capture file** and open `examples/boot-inverted-115200.sr`.

Keys: F5 start/stop, Ctrl+F find, F3 / Shift+F3 next/previous, Ctrl+L
clear, Ctrl+S save the console text.

## Command line

`sigrok_uart.py` is the GUI's backend and also works on its own:

```bash
./sigrok_uart.py scan                                   # list analyzers
./sigrok_uart.py detect --seconds 5                     # live: guess baud + polarity
./sigrok_uart.py detect -f examples/boot-inverted-115200.sr
./sigrok_uart.py decode examples/boot-inverted-115200.sr -t        # text with timestamps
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
| `sigrok_uart.py` | sigrok-cli commands, output parsing, auto-detect, signal simulator; CLI |
| `SIGROK.md` | sigrok-cli recipes and gotchas for UART work |
| `examples/` | A boot log as text and as a 1 MS/s inverted-UART capture |
| `install.sh` | Installs the Debian/Ubuntu packages |
| `logs/` | Session logs and saved captures (not committed) |

## License

[MIT](LICENSE)
