# Changelog

## What's new in v0.4.0
Your bottle has been telling us exactly how much water left it, in every single message, and
this integration was throwing that away and estimating instead. Now it reads it. Water
amounts are about **nine times more precise**, "Current fill" is right from the first sip
instead of after days of learning your bottle, and sips land on the day they actually
happened.

The same work turned up something else. Every time the integration connected, it wrote
thirteen fixed commands to your bottle that it had inherited from another project. Those
commands are not a handshake and were never needed: they are **somebody else's drink
reminder schedule** — a stranger's daily target, a clock stuck at 15:18, and seven reminders
between 08:40 and 20:20. This release clears them off your bottle, once, and then leaves the
bottle alone unless you ask for reminders.

And since the integration now knows how to talk to the bottle properly, it can do more than
listen: find your bottle, change its glow colour, set your own drink reminders, and set its
empty and full marks.

### Added
- **Find bottle** — a button that makes the bottle light up, for when it is behind a cushion.
- **Glow colour** — pick from the bottle's eight colours. The integration writes the colour,
  reads it back, and tells you if it did not stick. A bottle that goes quiet part-way through
  gives up after a few seconds and says so, rather than leaving the control spinning. Not
  available on every firmware.
- **Drink reminders you control** — a daily target, how often to remind you, and the hours to
  do it between. Off by default; nothing is written to the bottle until you switch them on.
  The bottle has no clock of its own, so it is told the time whenever the schedule is written
  and again once a day, which keeps the reminders landing at the hours you picked.
- **Set empty mark / Set full mark** — tell the bottle it is empty, or full, right now. These
  are **hidden until you enable them** in the entity settings, because calibrating at the
  wrong moment makes every later measurement worse.
- `docs/PROTOCOL.md`, documenting the frame layout, the commands and the schedule rows in
  prose, plus two decision records
  ([ADR-0002](docs/decisions/0002-correct-the-sip-frame-decode.md),
  [ADR-0003](docs/decisions/0003-write-to-the-bottle.md)).

### Fixed
- **Sip amounts are about nine times more precise.** They were rounded to the nearest whole
  percent of the bottle — about 6 mL on a 621 mL bottle. They now come from the bottle's own
  calibrated empty and full marks, which it sends with every sip: about 0.65 mL.
- **"Current fill" is right immediately.** It used to need roughly 250 mL of sips before the
  integration trusted the scale it had learned for your bottle. The bottle's own marks are
  used instead, and the learned scale is kept only as a fallback for bottles whose messages
  do not carry them.
- **Sips are dated when they happened**, not when the bottle got round to telling us. A batch
  that syncs after the bottle has been away from home now lands on the right days. The value
  that was being read as a timestamp was not one — it was half of the empty mark.
- **Your bottle is no longer given a stranger's reminder schedule on every connect.** The
  thirteen inherited commands are gone, and the schedule they left behind is wiped once.
- **A corrupt frame can no longer be counted as a drink.** The frame that logged a phantom
  621 mL at one in the morning now works out to no water at all, because both of its
  readings sit below its own empty mark. The existing safety checks are all still in place.
- The documented sip de-duplication window was wrong: it is 5 seconds and 0.5 mL, not ±2 s.
- A setup message showed as a raw code (`name_unavailable`) when a bottle had not advertised
  its name yet. It now reads as a sentence.
- **A bottle that goes quiet while connected is given up on, instead of hanging.** Nothing
  the integration asks the bottle for now waits indefinitely for an answer, so a bottle that
  stays connected but stops replying is reconnected to as it always should have been.

### Internal
- Nothing you can see changes here: unused decode helpers were deleted rather than left
  looking live, and the four readings the bottle sends with every sip now go by the same names
  everywhere in the code. Saved state is read back unchanged.

### Upgrade notes
- **Nothing to do.** Existing bottles keep their device, entities and history.
- **Totals already recorded are not recalculated.** The better maths applies to new sips.
- **The one-time wipe happens on the first connect after upgrading** and clears any reminder
  schedule the bottle was holding — including one you set with the official phone app. Turn
  **Drink reminders** on if you want the bottle glowing at your times.
- **The calibrate buttons are hidden** until you enable them under the device's entity
  settings.
- Glow colour and calibration depend on your bottle's firmware family. Where a bottle cannot
  do one of them, the control shows as unavailable and the log says why, rather than
  pretending it worked.
- The glow, colour and calibrate commands have not yet been confirmed against every firmware.
  Please report your model, firmware and what happened.

## What's new in v0.3.0
Experimental PRO 2 support, better connection recovery and more reliable refill tracking.
Big thanks to **[kbaker827](https://github.com/kbaker827)** for
[pull request #12](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/pull/12)
and its regression tests. The original commit and authorship are preserved.

### Added
- **Experimental HidrateSpark PRO 2 support.** Address rotation and idle connection
  drops were reported by a PRO 2 owner; these changes are covered by simulated tests,
  but this release has not been verified on PRO 2 hardware. They target the permanent
  "disconnected" behaviour
  ([#10](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/issues/10)). Bottles
  are now identified by their advertised name (e.g. `h2o00003158`), and the integration
  follows the bottle to its new address without a reload or a duplicate device. Bottles
  that only advertise the newer data service are discovered too.
- **Connection keepalive.** While connected the bottle is checked once a minute, and a
  connection that has stopped answering, or sent nothing for 30 minutes, is rebuilt with
  a fresh handshake. This should also help bottles that "just stop sending data".
- **Model and firmware on the device page**, read from the bottle's Device Information
  service where it has one.
- **Fill and refills from the sip records themselves**
  ([#11](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/issues/11)). On
  firmware with usable before/after weight bytes, current fill now
  follows that, and a jump between one sip's "after" and the next sip's "before" counts as
  a refill. That catches refills the cap sensor missed, including ones made away from
  home and on bottles that don't report cap events reliably
  ([#5](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/issues/5)).
- **Per-bottle weight scale.** The raw-weight-per-mL figure differs between bottles (about
  1.31 on a 32oz, about 1.59 on a 21oz PRO), so it is now learned from your sips instead
  of assumed. Until about 250 mL of sips has been seen, the old figure is used.

### Fixed
- **Options ("Configure") no longer crashes** with `TypeError: HidrateSparkOptionsFlow()
  takes no arguments` on Home Assistant 2024.12 and later
  ([#9](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/issues/9)).
- **No more duplicate devices after an address change**
  ([#10](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/issues/10)).
- The integration no longer reloads every time its own stored data is updated; only a
  change of bottle size reloads it.
- Empty fill stays empty after a restart. Unusable or rejected sip-weight samples no
  longer alter fill/calibration, and refill deduplication survives a restart.
- Manually entering an existing bottle's address no longer creates a second entry
  after its identity has migrated to its advertised name.

### Upgrade notes
- Requires Home Assistant 2024.12 or later (already the HACS minimum).
- PRO 2 remains **experimental**. Real-bottle checks are still needed for PRO (v1)
  migration/history, PRO 2 address rotation/reconnects, and legacy 32oz sip weights.
- Existing bottles are migrated automatically and keep their device, entities and
  history. If an address rotation already created a duplicate "ghost" bottle, delete the
  one that is permanently unavailable after upgrading.
- The daily-zeroing and "last sip 8 years ago" reports in
  [#4](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/issues/4) were fixed
  in v0.2.0 (rollover keyed on the wall clock) and v0.2.1 (sips stamped on arrival). The
  reconnect fixes in this release cover the "stops reconnecting" part.

## What's new in v0.2.1
A corrupt Bluetooth frame could be recorded as an enormous drink you never took — one bottle
logged a phantom 621 mL at one in the morning, which then sat in the daily and lifetime
totals. This release teaches the integration to spot frames that can't describe a real drink
and throw them away. Decoding the frames properly to do that also turned up the reason
"last sip" time had always looked about two minutes late.

### Fixed
- **Impossible drinks are no longer counted.** A sip is now rejected if it claims the whole
  bottle in one go, if the bottle's running sip counter jumps backwards in a way a daily
  reset can't explain, or if the frame's own before-and-after weight readings show that far
  less water actually left the bottle. Rejected frames are logged as a warning with their raw
  data and never reach your daily total, sip count or lifetime total.
- **"Last sip" time is no longer about two minutes late.** Every sip was being backdated by a
  fixed 1 minute 57 seconds, because a value that isn't a timestamp was being read as one.
  Sips are now recorded when they arrive.
- **The bottle's running total is decoded correctly**, so the diagnostic logs show sensible
  numbers instead of values in the tens of thousands.

### Upgrade notes
- No action needed.
- New sips will be timestamped up to about two minutes later than you're used to seeing. That
  is the fix, not a regression — the old times were wrong.
- Totals already recorded are not recalculated. If a phantom drink is sitting in your history,
  it stays there; this release stops new ones appearing.

## What's new in v0.2.0
Legacy-firmware (e.g. 32oz) bottles now report weight/fill, plus several sip-accuracy
and resilience fixes. Big thanks to **[Huw Davies (@hadavies)](https://github.com/hadavies)**,
who contributed all of the changes in this release and verified them on real HidrateSpark
hardware.

### Added
- **Weight & fill on legacy-firmware bottles (e.g. 32oz)** — the weight characteristic is
  now decoded as a full 16-bit value with stability-based "settled" detection, instead of
  relying on a fixed orientation byte that legacy firmware doesn't send. Fill is measured up
  from the bottle's learned empty weight, and the full-weight anchor auto-calibrates from the
  first settled reading (no cap open/close needed). _(contributed by @hadavies)_

### Fixed
- **No more double-counting after a Home Assistant restart** — the recent-sip dedup window is
  now persisted, so buffered sips replayed when the bottle reconnects are recognised as
  duplicates instead of re-added to your totals. _(contributed by @hadavies)_
- **'Today' counters no longer reset to zero on reconnect** — daily rollover is keyed on the
  current local time rather than a replayed sip's old timestamp. _(contributed by @hadavies)_
- **'Last sip' time no longer jumps backwards** when old buffered frames are replayed — it
  only ever advances forward. _(contributed by @hadavies)_
- **Corrupt sip frames are dropped** (bogus >10-year-old timestamps) rather than being
  recorded as a sip "now", and the re-drain loop is bounded so a stuck record can't cause an
  unbounded write loop. _(contributed by @hadavies)_

### Upgrade notes
- On first run after upgrading, weight-equipped bottles re-establish their full-weight
  calibration automatically from the next settled reading; the previous weight anchor is not
  carried over. No action needed.
