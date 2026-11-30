# ADR-0003: Write to the bottle, within a held boundary

Date: 2026-11-30
Status: Accepted for v0.4.0 (merge/publication pending approval)

## Decision

v0.4.0 is the first release that sends anything of the user's to the bottle. Add four
capabilities — find, glow colour, drink reminders, calibrate empty/full — as ordinary
Home Assistant entities on the existing device page. Add no new read-only sensors: the
daily target ships as a control, and there is no goal-progress sensor.

Hold the write boundary with a test rather than with care: four characteristics are never
written to, every write goes through one guarded method, and a test drives every control
and asserts where the bytes went.

## What must never be written

`CAPACITY` and `RUNNING_TOTAL` hold the bottle's own idea of its size and its lifetime
total; writing either corrupts figures the user cannot restore. `FIRMWARE_UPDATE` and
`FIRMWARE_UPDATE_SMP` are the way into a firmware update this integration has nothing to
offer and could brick the bottle with.

`BottleClient._write` refuses all four **before** it checks whether it is connected, so the
guard cannot be stepped around by writing while disconnected. The drain path chooses its
characteristic from the bottle's own GATT table, so it re-checks separately.
`tests/test_never_write.py` drives find, both calibrations, the colour write, the colour
read-back, a reminder sync, a day-total write and the schedule wipe, and asserts the set of
characteristics written is exactly `{GLOW_NOW, DEBUG, SET_POINT, GLOW_COLOUR}`.

## Entities, and why these shapes

| Control | Platform | Reaches the bottle? |
|---|---|---|
| Find bottle | button | yes, immediately |
| Glow colour | select | yes, write then read back to verify |
| Glow style | select | no — feeds the schedule rows |
| Daily target | number | on the next reminder sync |
| Remind me every | number | on the next reminder sync |
| Reminders from / until | time ×2 | on the next reminder sync |
| Drink reminders | switch | master gate on every reminder write |
| Remind even when on track | switch | on the next reminder sync |
| Set empty mark / Set full mark | button | yes, immediately |

Settings live in the config entry's options, so they survive a restart and can be changed
while the bottle is out of range — a control that only stores a preference stays available
when the bottle is away, and a control that must reach the bottle reports unavailable
instead of silently doing nothing. That split is deliberate and is held by a contract test
against real Home Assistant.

Everything except Find carries `EntityCategory.CONFIG`, so Home Assistant groups it under
*Configuration* below the readings. Find is the one-click common path and sits with the
main controls.

The two calibrate buttons ship with `entity_registry_enabled_default=False`. Calibrating at
the wrong moment degrades every later measurement until it is redone, so they are hidden
until the user deliberately enables them.

## Connection model unchanged

This integration holds the connection open rather than polling every thirty minutes. A
reminder sync therefore fires on connect, on any setting change, and once daily at wake
time — not on a timer. Syncs coalesce: one write in flight plus at most one queued,
however many changes arrive while it runs, so dragging a slider cannot queue seventeen
writes per step.

Writes within a sequence are spaced 50 ms apart; the bottle drops writes sent back to back.

## Firmware gating and soft failure

Calibrate-empty differs below firmware 50, the history byte differs below 30, the schedule
row shape has a modern and a legacy branch, and colour lives in a different characteristic
per family — with no colour support at all on Telink. A firmware that cannot do something is
refused in the client and never gets the bytes sent hopefully: as an unavailable entity where
the firmware is known before the control is offered (glow colour), and as an error naming
what the bottle cannot do where the control is hidden by default and pressed deliberately
(the two calibrate buttons). A firmware version we could not read at all is attempted rather
than refused, so an unparsable version string does not lock the bottle out of its controls.

A write to a characteristic the bottle does not expose is skipped, not attempted.

## Risks accepted

The glow, colour and calibrate commands are unproven on this maintainer's firmware;
tech2urdoor's own notes say sip glow has never been seen working on a Pro. One or two
controls may exist and do nothing on a given bottle. Firmware gating and soft failure keep
that from breaking anything else, and the log says what happened.

The first connection after upgrading to v0.4.0 blanks the bottle's twelve schedule rows and
turns both glows off, whether or not drink reminders are ever switched on — it is gated only
on a persisted flag, so it happens once per bottle. That is the point: what those rows held
was written by this integration's own inherited handshake, not by the owner
([ADR-0002](0002-correct-the-sip-frame-decode.md)). A schedule set with the official phone
app is cleared too, which is why the release notes and `info.md` say so up front rather than
leaving it to be discovered. Turning drink reminders on afterwards replaces the rows again,
with the owner's own schedule.

## Verification limits

Standalone tests drive every control against a fake GATT table, including the never-write
boundary, firmware branches, colour read-back failure and write coalescing. Real Home
Assistant contract tests check that every control entity is created, that the calibrate
buttons are disabled by default, that the settings controls remain editable while the
bottle is away, and that the bottle-dependent ones report unavailable. No test proves the
bottle obeys. Real-bottle confirmation and published-release installation remain separate
gates.
