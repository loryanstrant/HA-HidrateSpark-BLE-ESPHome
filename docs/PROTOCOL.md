# The bottle's Bluetooth protocol

What a HidrateSpark bottle sends, and what it accepts. Everything the
integration reads or writes is implemented in
`custom_components/hidratespark_bluetooth_proxy/protocol.py`, which imports
neither Home Assistant nor bleak, so every field and every command it uses is
covered by `tests/test_protocol.py` without a bottle present. One section below
(charge state) records bytes the integration does **not** read, and says so.

## Provenance

The sip-frame layout, the command bytes, the glow colours and the schedule row
shape are documented by [tech2urdoor/ha-hidrate-spark][t2u] (MIT), worked out
from a bottle and the Android app. This integration re-implements them against
the same facts, with attribution. Nothing here comes from Hidrate's own app:
no code, no text, no decompilation.

The weight characteristic and the cap-state behaviour on firmware 80.18 were
reverse-engineered here and in the upstream [MQTT bridge][bridge], and are
credited the other way round in tech2urdoor's own notes.

Earlier releases replayed a thirteen-step "handshake" inherited from
[HydroSync][hydrosync] (GPL-3.0). It was never a handshake — see
[ADR-0002](decisions/0002-correct-the-sip-frame-decode.md) — and it is gone.

[t2u]: https://github.com/tech2urdoor/ha-hidrate-spark
[bridge]: https://github.com/loryanstrant/HidrateSpark-MQTT-bridge
[hydrosync]: https://github.com/maxperron/HydroSync

## Characteristics

Bottle generations differ in which of these they expose, so the data path is
chosen from the GATT table the bottle actually presents rather than assumed.

| Name in `const.py` | UUID | Used for |
|---|---|---|
| `CHAR_USER_DATA` | `bf2d1ba1-…c642` | sip notifications, modern path |
| `CHAR_DATA_POINT` | `016e11b1-…3784` | sip notifications, legacy path |
| `CHAR_SET_POINT` | `b44b03f0-…618d` | the schedule rows, the clock, the goal glow |
| `CHAR_DEBUG` | `e3578b0d-…e044` | commands (totals, goal, calibrate, sip glow); also cap-state notifications |
| `CHAR_WEIGHT` | `1807a063-…7b94` | live weight, 16-bit big-endian |
| `CHAR_GLOW_NOW` | `a1d9a5bf-…0cb0` | make the bottle glow now ("Find bottle") |
| `CHAR_GLOW_COLOUR` | `b810e826-…e5d9` | glow colour on Nordic firmware (80–99) |
| `CHAR_SETTINGS` | `31fb5b6c-…bcb6` | glow colour on Steel firmware (50–59) |
| `CHAR_BATTERY_LEVEL` | `00002a19-…` | standard battery percentage, one byte, unscaled |

The modern notify path needs `USER_DATA` **and** either `SET_POINT` or
`DEBUG`. `USER_DATA` alone has never been seen to stream; requiring one of the
other two keeps a bottle with a different GATT layout on the legacy path it is
known to work on. That decision used to be made as a side effect of the
removed handshake.

### Never written to

| Name | UUID | Why |
|---|---|---|
| `CHAR_CAPACITY` | `316c4914-…674c` | holds the bottle's own idea of its size |
| `CHAR_RUNNING_TOTAL` | `6ac24e8b-…71e6` | writing it can clear the bottle's lifetime total |
| `CHAR_FIRMWARE_UPDATE` | `00060001-…c51b` | a firmware channel we have nothing to offer |
| `CHAR_FIRMWARE_UPDATE_SMP` | `da2e7828-…7c48` | the same, on newer bottles |

Every write goes through `BottleClient._write`, which refuses these four before
it even checks the connection, and the drain path re-checks the data
characteristic for the same reason. `tests/test_never_write.py` drives every
control there is and asserts the bytes only ever reached `GLOW_NOW`, `DEBUG`,
`SET_POINT` and `GLOW_COLOUR`.

## The sip frame

Sixteen bytes, little-endian. Firmware 90.11 sends twenty — the last four are
padding. A frame shorter than sixteen carries only the count of records still
waiting on the bottle.

```
offset  size  field
0       1     remaining      records still queued on the bottle
1       1     percent        how full the bottle is, 0-100, whole percent
2       2     unused         always non-zero on a real record; 0 on an empty one
4       4     seconds_ago    how long before this notification the sip happened
8       2     low            the bottle's calibrated EMPTY mark
10      2     high           the bottle's calibrated FULL mark
12      2     start          sensor level before the sip
14      2     stop           sensor level after the sip
```

`struct.unpack_from("<BxHiHHHH", data)` in `protocol.parse_packet`.

### A real frame, decoded

This is a logged frame from a 621 mL PRO on firmware 80.18:

```
01 19 ea 00 04 00 00 00 75 87 2a 8b d7 89 e7 88 00 00 00 00
```

| Field | Value |
|---|---|
| remaining | 1 more record waiting |
| percent | 0x19 = 25% |
| unused | 234 |
| seconds_ago | 4 |
| low (empty mark) | 34677 |
| high (full mark) | 35626 |
| start | 35287 |
| stop | 35047 |

The span between the marks is 35626 − 34677 = **949** raw units, which is the
whole bottle. 949 ÷ 100 = **9.49 raw units per percent** — and this repo's own
logs had already measured "9.5 to 10.5 raw units per percent" across every good
frame, while recording bytes 8–11 as a meaningless constant. That arithmetic is
what proved the layout.

Likewise 949 raw units ÷ 1.59 raw-per-mL (the figure learned from this bottle's
sips, issue #11) ≈ 597 mL, within measurement error of the 621 mL bottle.

## Turning a frame into millilitres

```python
share(level) = clamp((level - low) / (high - low), 0, 1)
amount_ml    = (share(start) - share(stop)) * size_ml
```

For the frame above: (610 − 370) ÷ 949 × 621 = **157.05 mL**. The same shares
would give how full the bottle was left (`share(stop) × size_ml` = 242.1 mL),
but the fill level is not taken from here: it comes from the live weight
readings, which keep moving between sips.

Three consequences worth stating plainly:

- **Resolution.** The old decode used the whole-percent byte, so every sip was a
  multiple of ~6.2 mL on a 621 mL bottle. The marks give ~0.65 mL — about nine
  times finer. The percent byte is kept as a cross-check and as the fallback.
- **A frame outside its own marks works out to nothing.** The corrupt frame of
  2026-09-03, which was recorded as a phantom 621 mL drink, has both of its
  levels below its own empty mark. Both shares clamp to 0, the amount is 0, and
  it never reaches the sip handler. No extra plausibility rule is needed for it.
- **A negative amount means the level rose** — the bottle was filled, not drunk
  from.

When `high > low >= 0` does not hold (`marks_usable` is False), or the frame is
too short to carry the marks, the integration falls back to
`percent / 100 * size_ml`. A firmware family that sends no marks still records
sips, at the old coarse resolution.

### Identity

Two records are the same record when `(low, high, start, stop)` match. That is
`Packet.raw_key`, and it is the duplicate check `state.add_sip` makes first,
because a replayed record carries those four bytes-for-byte while its "seconds
ago" has grown — which can walk the computed timestamp straight out of a
timestamp window. The window (5 s, 0.5 mL) is the fallback for frames that
carry no usable levels. The same key is what the re-drain loop guard counts
repeats on — but only on frames that carry marks and levels, since a firmware
that fills in neither sends `(0, 0, 0, 0)` on every record and would otherwise
look like one record repeating forever.

## Live weight

`CHAR_WEIGHT` streams a 16-bit **big-endian** value — the whole value is the
reading (`protocol.weight_reading`). An earlier assumption that the high byte
held an orientation flag was wrong: on legacy-firmware bottles the high byte
rises with the weight.

A reading is believed only when it sits inside the bottle's own marks, plus a
10% margin either side (`MARK_MARGIN`). Outside that the bottle is on the
charger, tilted, or mid-pour, and the reading is discarded rather than used to
move the fill level.

## Charge state

**Not read by this integration** — recorded here so the bytes are not lost, not
because anything uses them. The second byte of `CHAR_DEBUG` carries them: bit
`0x20` means charging, bit `0x10` means charged, neither means not charging.
There is no charging sensor, and adding one would be a new entity rather than a
fix, so nothing decodes this.

## Firmware families

The version string comes from the standard Device Information service and
decides almost everything else.

| Family | Major version | Notes |
|---|---|---|
| Steel | 50–59 | glow colour lives in `SETTINGS`; calibrate-empty is `0x40` |
| Nordic | 80–99 | glow colour lives in `GLOW_COLOUR`; the tested family (80.18) |
| Telink | 100–110 | acknowledges every sip; history byte is `0x55`; no colour support |
| Older | < 30 | acknowledges every sip; history byte is `0x55`; schedule rows use the legacy shape |

Calibration needs major ≥ 8. A firmware that cannot do something is refused in
the client rather than the bytes being sent hopefully: glow colour reports
unavailable, and the two calibrate buttons raise an error naming the firmware.
A version string that could not be parsed at all is attempted rather than
refused.

The acknowledge byte is sent on the two families that wait for it, before the
history byte that asks for the next record. Without it those bottles hold the
same record at the head of the queue and never hand over the ones behind it.
It follows a frame that actually carried a record, never the short "N pending"
announcement — acknowledging that would drop a record the bottle has not sent.

## Commands

All single-byte-prefixed, written to `DEBUG` ("commands") or `SET_POINT`
("schedule"). Multi-byte values are **high byte first**, which is the opposite
of the frame layout.

| Command | Bytes | Meaning |
|---|---|---|
| History | `0x57`, or `0x55` on Telink/pre-30 | send me your stored sips |
| Acknowledge | `0x33` | got that record, send the next (families that wait for it) |
| Find | one byte = a glow style | glow now |
| Calibrate empty | `0x40` (fw ≥ 50) / `0xA0` | the bottle is empty now |
| Calibrate full | `0x41` | the bottle is full now |
| Today's total | `0x21` + 2 bytes | hundredths of a 592 mL reference bottle (710 mL on fw ≤ 7) |
| Daily goal | `0x22` + 2 bytes | hundredths of **this** bottle's size |
| Goal glow on | `0x93 0x3D` | strobe when the goal is reached |
| Goal glow off | `0x92` | |
| Sip glow on/off | `0xB1` / `0xB0` | glow on every sip |
| Clock | `0x77 00 00 00` + 4-byte LE | seconds since midnight — the bottle has no clock of its own |

Calibrating does not immediately refresh the marks the integration holds; the
next sip frame carries the new ones.

### Glow styles and colours

Styles are a single byte: bright `0xB4`, medium `0xB0`, dim `0xAC`, pulse `0x00`,
pulse-white `0x01`, pulse effect `0x2C`, spin `0x30`, flash `0x34`.

A colour is a **pair** of 16-bit RGB565 values written little-endian (`<HH`):

| Name | Pair |
|---|---|
| rainbow | `0x0001 0x03BF` |
| blue | `0x077F 0x03BF` |
| red | `0xFC08 0xF800` |
| gold | `0xFE20 0xFFA0` |
| lime | `0xB7EB 0x2F8E` |
| aqua | `0x07FF 0x07E1` |
| purple | `0x841F 0xA81F` |
| white | `0xCE9B 0xFFFF` |

On Steel firmware the pair is the **last four** of the six `SETTINGS` bytes; the
first two are the size the bottle believes it is and are written back exactly as
read. A colour write is read back and verified; a colour that does not stick is
reported, not assumed. Every read of the bottle — these two, the battery, the
device information and the colour read on connect — is bounded by
`GATT_READ_TIMEOUT_S`. Bleak puts no deadline on a characteristic read, so a
bottle that holds the link open while answering nothing would otherwise leave
the read pending for ever; on the connect path that would wedge the session
before the keepalive and stale-session watchdogs ever start.

### The twelve schedule rows

The bottle holds twelve reminder slots. Each is eight bytes:

```
offset  size  field
0       1     slot number, 0-11
1       1     glow style (modern firmware) / 1 if the time has passed today (older)
2       2     how far behind pace counts as "remind me", in hundredths of the bottle
4       4     seconds since midnight, little-endian
```

A blank row is the slot number followed by seven zeros. `0xFFFF` in the pace
field means "remind me regardless of how much I have drunk".

Rows are spread across the waking day: with a wake time, a bedtime and an
interval, slot *n* sits at `wake + (n+1) * interval`, and its target share is
`goal * (n+1) / (slots+1)`. Unused slots are blanked, so turning the interval
down never leaves a stale reminder behind.

### The order of a reminder sync

`protocol.reminder_writes` returns the whole sequence as `(target, bytes)` pairs,
and the order matters:

1. today's total → commands
2. goal glow on/off → schedule
3. the daily goal → commands
4. the clock → schedule — **skipped** once the goal is met and the goal glow is
   on, so the bottle is left to its own strobe instead of being re-clocked into
   another reminder
5. twelve schedule rows → schedule
6. sip glow on/off → commands

Seventeen writes, sixteen when the clock is skipped. Consecutive writes are
spaced by `WRITE_INTERVAL_S` (50 ms) because the bottle drops writes sent back
to back.

The one-time wipe is the same machinery: twelve blank rows, goal glow off, sip
glow off — fourteen writes.

Reminder writes coalesce. If settings change while a sync is in flight, at most
one more sync is queued, however many changes arrive.
