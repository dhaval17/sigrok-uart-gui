# Finding the baud rate and polarity from the waveform

This guide shows how to read a UART signal in the waveform pane. It covers
how to tell whether the line is **inverted**, and how to work out its
**baud rate**: by hand with the cursors, or automatically.

Every example uses the capture that ships with the app, so you can follow
along without hardware:

1. Start `./uart_gui.py`. Open `examples/boot-inverted-115200.sr` with
   **Open capture…** (Ctrl+O) or drop it on the window. It decodes straight
   away.
2. In the console, click the line `[    0.367648] MIU CLK = 0x10`. The
   waveform below jumps to that line and shows its bytes.

If the waveform is hidden, press **Ctrl+J** or click **Waveform** in the
toolbar.

Contents:

1. [What a UART byte looks like](#1-what-a-uart-byte-looks-like)
2. [Is the line inverted?](#2-is-the-line-inverted)
3. [Measuring the baud rate by hand](#3-measuring-the-baud-rate-by-hand)
4. [Measuring the baud rate automatically](#4-measuring-the-baud-rate-automatically)
5. [Troubleshooting](#5-troubleshooting)
6. [Quick reference](#6-quick-reference)

---

## 1. What a UART byte looks like

A UART sends each byte as a **frame**:

```
 idle │start│ d0 │ d1 │ d2 │ d3 │ d4 │ d5 │ d6 │ d7 │stop│ idle, or the next start bit
──────┘     └────┴────┴────┴────┴────┴────┴────┴────┘    └─────
```

- **Idle:** with nothing to send, the line rests at one level, the idle
  level.
- **Start bit:** one bit at the *opposite* level. This edge tells the
  receiver that a byte is coming.
- **Data bits:** usually 8, **least significant bit first**.
- **Parity bit:** optional, and absent in the common "8N1" format.
- **Stop bit(s):** at the idle level. The next frame's start bit may
  follow at once, or the line stays idle.

Every bit lasts the same time, the **bit time** = 1 ÷ baud rate. At 115200
baud one bit takes 8.68 µs. One 8N1 frame is 10 bits, so 86.8 µs.

Two facts this guide relies on:

- **Every pulse is a whole number of bit times.** A run of equal bits makes
  one longer pulse, but it is always 1, 2, 3 … bit times long, never 1.5.
- **Inside a frame a level holds for at most 9 bits.** For example, the
  start bit plus eight data bits that all match it. So a level that lasts
  longer than about 10 bit times is the **idle** level (or a deliberate
  "break").

**Normal vs inverted.** In a normal TTL UART the idle level is **high**
(about 3.3 V) and a logical 1 is high. An **inverted** UART swaps both:
idle is **low** (about 0 V) and a logical 1 is low. The decoder must be told
which one it is. In the app that is the **Inverted (idles low)** box under
UART in the sidebar (sigrok-cli's `invert_rx=yes`).

### How the waveform shows a frame

![One frame, bit by bit](images/guide/frame-bits.png)

From top to bottom:

- The **trace** is the raw line as the analyzer saw it, so on an inverted
  line it idles low.
- The **bits row** shows each frame cut into its bits. **S** (green) is the
  start bit, then the data bits as **logical** values (inversion already
  undone), then **T** (purple), the stop bit. This row appears once each
  bit is at least 7 pixels wide, so zoom in if you don't see it.
- The **bytes row** shows the decoded byte, as hex and character.

Decoding the frame above by hand: the data bits read `1 0 1 1 0 0 1 0`,
least significant first. Reversed, that is `01001101` = `0x4D` = `'M'`,
the first character of `MIU CLK`. The line is inverted, so each logical
`1` is a **low** pulse on the trace.

---

## 2. Is the line inverted?

Do this first: the decode is garbage until the polarity is right.

### 2.1 Look at the idle level (the quickest test)

1. Find a moment when the device is **not** sending: the gap between two
   log lines, or the time just before it starts talking. An easy way: click
   a console line to jump to its first byte (the yellow marker), then roll
   the mouse wheel to zoom out until you see the flat stretch left of the
   marker. That is the idle gap before the line.
2. See which level the trace rests at during the gap.

| Idle level | Meaning | Set **Inverted (idles low)** to |
|---|---|---|
| **High** (the `1` line) | Normal UART | off |
| **Low** (the `0` line) | Inverted UART | on |

The example capture (inverted) rests low between lines:

![Inverted line: idles low, start bits go high](images/guide/inverted-idle.png)

The same text sent by a normal UART, for comparison:

![Normal line: idles high, start bits go low](images/guide/normal-idle.png)

Two things can fool you:

- **A powered-off or unconnected line also reads low.** Check while the
  device is on, between bursts of output, not before it is powered.
- **Decide from long stretches.** An idle gap usually lasts milliseconds:
  20 ms between lines in the example, against 87 µs per byte. Inside a
  frame neither level lasts more than 9 bit times, so any level that holds
  for more than a frame is idle.

### 2.2 Look at the start bits

The first edge after an idle gap is a start bit, and it always goes
*away* from idle:

| First edge after idle | Meaning |
|---|---|
| Falling (high → low) | Normal |
| Rising (low → high) | Inverted |

Once the polarity is set right, every frame in the bits row begins with a
green **S** cell, and that cell sits at the non-idle level.

### 2.3 Check with the decode

The decode shows it too. With the **wrong** polarity:

- The console fills with garbage and red **⟨FE⟩** (frame error) and
  **⟨BRK⟩** (break) marks.
- An amber banner appears above the console: *"N % of frames have errors:
  wrong baud rate or polarity? Try Auto-detect."*
- The status bar counts errors and breaks.

Decoding the example with the wrong polarity gives 819 frame errors and
338 breaks in 11,702 bytes, and less than half of them are printable. With
the right polarity it gives 0 errors and 100 % printable text.

A wrong polarity can still produce *some* readable characters and only a
few percent frame errors (7 % in the example). Don't judge by a few
letters: compare the error counts with **Inverted** on and off. Toggle it
and press **Start** again: for a capture file this decodes the file again;
for a live capture, start a new one.

![Wrong polarity: frame errors and breaks everywhere](images/wrong-polarity.png)

### 2.4 Let the app decide

**Detect (view)** and **Detect (all)** in the waveform's measuring panel
(section 4.2), and **Auto-detect** in the sidebar, settle the polarity for
you. They do two things:

1. **Idle-level rule:** whichever level holds for longer than a whole
   frame is the idle level.
2. **Test decode:** decode the samples both ways with sigrok-cli and keep
   the polarity with fewer frame errors and more printable text. If this
   disagrees with step 1, the test decode wins.

### 2.5 Without an analyzer: a multimeter

Measure TX against ground with the device on:

- About 3.3 V while idle: normal.
- About 0 V while idle, flickering during output: inverted.
- A negative voltage: RS-232 levels. Do **not** connect a logic analyzer
  or a 3.3 V adapter directly.

---

## 3. Measuring the baud rate by hand

### 3.1 The tools

| Action | How |
|---|---|
| Cursor **A** | Left-click on the waveform |
| Cursor **B** | Right-click |
| Measure one pulse | Double-click it. A and B jump to its two edges |
| Snap to edges | **Snap** in the waveform header (on by default): a cursor jumps to the nearest edge, so it lands exactly on an edge |
| Zoom / pan | Mouse wheel / drag. **Fit** shows everything |
| Remove cursors | **✕ Cursors** |

The **MANUAL: CURSORS** panel on the right shows:

- **A**, **B**: the cursor times.
- **Δ**: the time and number of samples between them.
- **Bits A→B**: how many bit times you say lie between the cursors.
- The result line: **baud = bits × sample rate ÷ samples between the
  cursors**, the nearest standard rate, how far off it is, and the reading's
  accuracy (±).
- **Use NNNN**: copies the rate into the sidebar's **Baud** field.

### 3.2 Step 1: a first estimate from the narrowest pulse

The narrowest pulses in a burst are single bits.

1. Zoom into a burst of data until single pulses are clearly separate.
2. **Double-click** one of the narrowest pulses. The start bit is a good
   choice: it is always exactly one bit.
3. With **Bits A→B** at 1, read the rate.

![Measuring a single bit](images/guide/measure-one-bit.png)

In the example, the start bit of `'M'` is 9 samples long, which reads as
**111,111 baud ≈ 115200 (±11 %)**. That is a good first guess, but only a
guess. At 1 MS/s one bit at 115200 baud is 8.68 samples. Any single pulse
measures as either 8 or 9 samples, so one pulse reads anywhere from
111,111 to 125,000 baud. The panel warns *"Span more bits for a closer
reading."*

### 3.3 Step 2: an accurate reading over many bits

Put the cursors on two **start-bit edges** several frames apart, in a burst
where the bytes follow each other with no idle gap between them.

1. Zoom so that the burst is visible. Start bits are the green **S** cells
   in the bits row. Byte boxes that touch each other mean back-to-back
   frames.
2. **Click** just at the left edge of one byte's **S** cell (cursor A).
   Snap puts it exactly on the edge.
3. Count N frames on and **right-click** at the left edge of that byte's
   **S** cell (cursor B).
4. Set **Bits A→B** to N × frame length: 10 bits per frame for 8N1, so
   100 for 10 frames.
5. Read the result, then click **Use NNNN** to put it in the settings.

![Measuring across 10 frames = 100 bits](images/guide/measure-100-bits.png)

In the example, from the start of `'M'` to the start of the 11th byte (the
`'0'` in `0x10`) is **868 samples for 100 bits = 115,207 baud ≈ 115200
(±0.1 %)**.

Two rules make this exact:

- **Only measure across back-to-back frames.** An idle gap between bytes
  isn't a whole number of bits and spoils the count. If you must cross a
  gap, put both cursors in the same burst instead.
- **Use start-bit edges.** Every frame starts with an edge, whatever the
  data. Other edges inside a frame move with the data bits.

If you don't know how many bits lie between two edges, use the estimate
from step 1: **N = Δ ÷ estimated bit time, rounded to a whole number.**
After a double-click the panel does this rounding for you, based on the
baud rate the capture was decoded at.

### 3.4 How accurate is it?

Each cursor sits on an edge to within about one sample, so:

**accuracy ≈ ± 100 % ÷ (samples between the cursors)**

| What you span (115200 baud, 1 MS/s) | Samples | Accuracy |
|---|---|---|
| 1 bit (a single pulse) | 8–9 | ±11 to ±12 % |
| 1 frame (10 bits) | 87 | ±1.1 % |
| 10 frames (100 bits) | 868 | ±0.12 % |
| a whole 15-byte line (140 bits) | 1215 | ±0.08 % |

A UART receiver copes with the two ends being a couple of percent apart. A
±1 % reading is enough to pick the right standard rate. To tell whether a
device's clock is a few percent off, span a few hundred samples or more.

Raising the sample rate helps too: at 8 MS/s one bit at 115200 baud is
about 69 samples, and a single pulse is already good to ±1.5 %.

### 3.5 Standard and non-standard rates

The result line names the nearest standard rate when the measurement is
within 4 % of one. Otherwise it says *"not a standard rate"*. Some devices
really do use odd rates: 74880 (the ESP8266 boot ROM), 250000, 1500000,
or a rate set by a sloppy RC oscillator. **Use** then puts the measured
rate in, rounded to a whole number.

### 3.6 Bonus: the frame format

The distance from one start bit to the next, in back-to-back frames, is
the frame length in bits:

| Frame length | Likely format |
|---|---|
| 9 bits | 7N1 |
| 10 bits | 8N1 (or 7E1 / 7O1) |
| 11 bits | 8E1, 8O1 or 8N2 |

So: measure one bit (step 1), then measure start-to-start across one frame,
and divide. Set **Frame** (data bits, parity, stop bits) in the sidebar to
match.

---

## 4. Measuring the baud rate automatically

### 4.1 The pulse-width histogram

The **AUTOMATIC: PULSE WIDTHS IN VIEW** panel shows how often each pulse
width occurs among the pulses currently in view. It updates as you zoom
and pan.

![Histogram and Detect on one log line](images/guide/automatic.png)

- Pulses are whole numbers of bits (section 1), so the bars **bunch** at 1,
  2, 3 … bit times.
- The app estimates one bit time from the first bunch and refines it by
  averaging every pulse up to 10 bits long.
- Dotted lines mark 1, 2, 3 … times that estimate. **If the bars sit on the
  dotted lines, the estimate is right.**
- The text below gives the estimate, e.g. *"1 bit ≈ 8.678 µs (8.68
  samples) → 115,236 baud ≈ 115200"*.

The example line `MIU CLK = 0x10` has 87 pulses. Their widths fall into
bunches: 8–9 samples (55 pulses = 1 bit), 17–18 (20 = 2 bits), 26 (3 bits),
34–35 (4), 43–44 (5) and 52 (6). Averaged, one bit is 8.678 samples, i.e.
115,236 baud.

The histogram is a sanity check as much as a measurement:

- **Bars between the dotted lines** mean noise, glitches, a wrong baud
  estimate, or a signal that isn't UART.
- **"Not enough pulses in view"** means the view shows mostly idle line.
  Zoom out or move to a burst: it needs at least 10 pulses.
- **"too few samples per bit"** means fewer than 4 samples per bit. Raise
  the sample rate.

### 4.2 Detect (view) and Detect (all)

These buttons run the complete detection:

1. Measure the bit width from the pulses (as the histogram does).
2. Snap to the nearest standard baud rate.
3. Take the idle level from the long stretches (section 2.1).
4. Decode the samples with sigrok-cli **both ways**, and keep the polarity
   with fewer frame errors and more printable text.

**Detect (view)** works on the visible samples (up to 20 M);
**Detect (all)** works on the start of the capture (up to 20 M samples).
The result appears under the buttons, e.g. **115200 baud, inverted**.
Hover over it to see the full report. **Apply** puts both the baud rate
and the polarity into the sidebar.

On the example line, the test decode gives 0 frame errors and 100 %
printable text inverted, against 2 frame errors and 20 % printable not
inverted.

For a reliable result, the samples should contain **real traffic and at
least one idle gap**. A view zoomed into the middle of one byte isn't
enough. A single log line, or a second of boot output, is plenty.

### 4.3 The other ways to auto-detect

- **Auto-detect** in the sidebar's UART section captures a few fresh
  seconds from the analyzer. Power-cycle the device, or make it print,
  during the capture. For a capture file or the demo it analyses that
  instead.
- From a terminal: `./sigrok_uart.py detect --seconds 5` (live) or
  `./sigrok_uart.py detect -f capture.sr`.

### 4.4 Which method when

| Situation | Use |
|---|---|
| Unknown device, first look | **Detect (all)**, then check the decode |
| Detect says "Too little activity" | Capture again while the device boots, or zoom to a burst and use **Detect (view)** |
| A rate that isn't standard, or you want to see why | Histogram, then cursors over many bits |
| Checking how far off a device's clock is | Cursors over hundreds of bits, at a high sample rate |
| Noisy or odd signal | Histogram first: bars off the dotted lines show the problem |

---

## 5. Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| Single pulses give rates 10 % apart | Too few samples per bit for one pulse | Span more bits (section 3.3) or raise the sample rate |
| Panel says "too few samples per bit" | Sample rate under 4× the baud rate | Use at least 8× (table below) |
| Right baud and polarity, still some ⟨FE⟩ | Noise, a loose ground, or the wrong frame format | Check GND; check the frame length (section 3.6) and parity |
| ⟨FE⟩ and ⟨BRK⟩ everywhere | Wrong polarity (or a baud rate far off) | Section 2 |
| Readable text, but a few wrong characters | Baud rate a few percent off | Measure over many bits; try the measured rate instead of the standard one |
| "Not a standard rate" | Odd rate, or a drifting clock | Use the measured rate (section 3.5) |
| Line flat for the whole capture | No output, wrong channel, or bad wiring | Power-cycle the device during the capture; check the channel and wires |
| No bits row under the trace | Zoomed out too far | Zoom in until a bit is at least 7 pixels wide |

---

## 6. Quick reference

**Polarity**

- Idle high, start bits go low: normal. Leave **Inverted** off.
- Idle low, start bits go high: inverted. Tick **Inverted (idles low)**.

**Baud rate**

1. Double-click a narrow pulse for an estimate.
2. Put A and B on start-bit edges N back-to-back frames apart and set
   Bits = 10 × N (8N1).
3. Baud = bits × sample rate ÷ samples. Accuracy ≈ ±100 % ÷ samples.
4. **Use** it, or let **Detect** / the histogram confirm it.

**Common rates**

| Baud | Bit time | Samples per bit at 1 MS/s | 8N1 frame | Lowest sample rate (8×) |
|---|---|---|---|---|
| 9600 | 104.2 µs | 104 | 1.04 ms | 100 kS/s |
| 19200 | 52.1 µs | 52 | 521 µs | 200 kS/s |
| 38400 | 26.0 µs | 26 | 260 µs | 500 kS/s |
| 57600 | 17.4 µs | 17.4 | 174 µs | 500 kS/s |
| 74880 | 13.4 µs | 13.4 | 134 µs | 1 MS/s |
| 115200 | 8.68 µs | 8.7 | 86.8 µs | 1 MS/s |
| 230400 | 4.34 µs | 4.3 | 43.4 µs | 2 MS/s |
| 460800 | 2.17 µs | 2.2 | 21.7 µs | 4 MS/s |
| 921600 | 1.09 µs | 1.1 | 10.9 µs | 8 MS/s |
| 1500000 | 0.67 µs | 0.7 | 6.7 µs | 12 MS/s |

The "lowest sample rate" column lists the nearest rate an fx2lafw analyzer
offers at or above 8× the baud rate.
