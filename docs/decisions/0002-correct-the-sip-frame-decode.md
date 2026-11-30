# ADR-0002: Decode the sip frame against the bottle's own marks

Date: 2026-11-30
Status: Accepted for v0.4.0 (merge/publication pending approval)

## Decision

Replace the inherited sip-frame decode with a decode derived from the bottle's own
calibrated empty and full marks, which every frame carries. Delete the thirteen-step
"handshake", which was never a handshake. Keep every existing guard, every existing
entity and all existing history untouched; the new decode applies to new sips only.

The bytes move into a new `protocol.py` that imports neither Home Assistant nor bleak,
so every field is testable without a bottle. The frame layout is documented in prose in
[docs/PROTOCOL.md](../PROTOCOL.md).

## The three errors, and the arithmetic that proves them

All three came from [HydroSync](https://github.com/maxperron/HydroSync) (GPL-3.0) via the
upstream MQTT bridge. The corrected layout is documented by
[tech2urdoor/ha-hidrate-spark](https://github.com/tech2urdoor/ha-hidrate-spark) (MIT) and
is re-implemented here with attribution; no code or text from Hidrate's own app is used.

**1. Bytes 8–11 are not a constant.** This repo's own code recorded them as "the constant
`75 87 2a 8b`, identical in every frame", and separately measured "9.5 to 10.5 raw units
per percent across all twelve good frames". Read as two little-endian 16-bit values those
bytes are 34677 and 35626 — the bottle's calibrated empty and full marks, 949 raw units
apart. 949 ÷ 100 = 9.49 units per percent, inside the already-measured range. A second
cross-check: 949 ÷ 1.59 raw-per-mL (the per-bottle scale learned in issue #11) ≈ 597 mL,
within measurement error of the 621 mL bottle. The bottle has been sending its own scale
in every message, and the integration was logging it as noise and learning it the hard way
over days of drinking.

**2. The volume was taken from the whole-percent byte.** `round(size_ml * percent / 100)`
quantises every sip to ~6.2 mL on a 621 mL bottle. The marks give ~0.65 mL, about nine
times finer, from the same message.

**3. The sip timestamp was read at the wrong offset, in the wrong byte order.** Read as a
big-endian value at byte 5 it was always 117 — which is `0x75`, the low byte of the empty
mark. The field is a little-endian signed 32-bit at byte 4, and it is how many seconds
before the notification the sip happened. This is the same off-by-one that produced the
"last sip trails by one minute fifty-seven" bug fixed by workaround in v0.2.1.

## What the thirteen writes actually were

Every payload decoded cleanly against the command vocabulary: today's total set to 1237 mL
already drunk, the goal glow turned off, a daily target of 247% of bottle size, the clock
set to 15:18:10, and seven reminder rows 100 minutes apart from 08:40 to 20:20 in
effect-flash style. It was somebody else's reminder schedule, captured once from a phone
app and replayed onto every bottle on every connect. It was not required to start the
notify stream.

Removing it needed the stream's real precondition stated explicitly: the modern path needs
`USER_DATA` **plus** `SET_POINT` or `DEBUG`. The handshake used to make that choice as a
side effect of failing on bottles that lacked them.

## Compatibility and safety

A sip is one-shot: the bottle hands a record over once, so a decode bug loses it
permanently. The new decode is asserted against the stored frame corpus before it runs
against any bottle, and raw frame hex keeps being logged.

The existing plausibility guards stay — `MAX_SIP_PCT`, the fill-slack check, the
identical-frame re-drain cap. They caught the 2026-09-03 corruption and are not replaced.
That particular frame now self-rejects arithmetically: both its levels sit below its own
empty mark, so both shares clamp to zero, the amount is zero, and it never reaches the sip
handler.

A frame whose marks are unusable, or one too short to carry them, falls back to
`percent / 100 * size_ml`. A firmware family that sends no marks still records sips, at the
old resolution. The learned per-bottle scale and weight anchors are kept as that fallback
rather than deleted.

Duplicate detection prefers the frame's own `(low, high, start, stop)` key, which survives a
byte-for-byte replay; the timestamp window stays as a secondary check, widened to tolerate
fractional millilitres.

Totals already recorded are not recalculated and no history is rewritten.

## The one-time wipe

`STORAGE_VERSION` goes to 2. On the first connect after upgrading, the integration writes
twelve blank schedule rows, goal glow off and sip glow off, then records `schedule_cleared`
so it never repeats. It is guarded behind the schedule characteristic existing and fails
soft. Drink reminders then default to **off**: the bottle is left alone until the user turns
them on.

## Verification limits

The decode and the command builders are proven by tests and by arithmetic against a logged
corpus from one bottle — a 621 mL PRO on firmware 80.18. The layout is corroborated
independently by tech2urdoor's notes from a different bottle. Other firmware families are
covered by their branches in tests only. Real-bottle confirmation of the finer resolution
and the immediate fill reading remains a separate hardware gate.
