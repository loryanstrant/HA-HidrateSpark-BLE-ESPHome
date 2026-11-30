"""Persistent state for a HidrateSpark bottle.

Tracks sip dedup, daily/lifetime totals with day rollover, weight-anchored
fill level with auto-calibration on refill, and the sip-exceeds-fill auto
refill heuristic. Persisted via Home Assistant's Store API so values survive
restarts.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import protocol
from .const import (
    RAW_UNITS_PER_ML,
    REFILL_DEDUP_WINDOW_S,
    REFILL_MAX_BOTTLES,
    REFILL_MIN_DELTA_RAW,
    SCALE_MIN_ML_OBSERVED,
    SCALE_SAMPLE_MAX,
    SCALE_SAMPLE_MIN,
    SCALE_SUM_DECAY,
    SIP_DEDUP_TIMESTAMP_TOLERANCE_S,
    SIP_DEDUP_VOLUME_TOLERANCE_ML,
    SIP_DEDUP_WINDOW,
    SIP_FILL_SLACK_FRACTION,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
)

_LOGGER = logging.getLogger(__name__)


class BottleStore(Store):
    """The bottle's own store, with a migration that keeps everything.

    Version 2 adds the bottle's calibrated marks and the one-time
    schedule-cleared flag. Nothing from version 1 is dropped or rewritten —
    existing totals and history are left exactly as they are, and the new
    fields simply start unset. Without this method HA's Store refuses to load
    a version-1 file at all.
    """

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: dict[str, Any]
    ) -> dict[str, Any]:
        _LOGGER.info(
            "migrating bottle storage from version %s.%s to %s",
            old_major_version, old_minor_version, STORAGE_VERSION,
        )
        return old_data


@dataclass
class Sip:
    """A single sip event."""

    timestamp: float  # unix seconds
    # Fractional since v0.4.0: the amount comes from the bottle's own sensor
    # levels rather than from a whole-percent byte.
    volume_ml: float
    # A sip that failed a plausibility check. It is still kept in the dedup
    # window — and persisted there — so that when the bottle re-sends the same
    # record we recognise it instead of counting it as new. It contributes
    # nothing to any total and never becomes `last_sip`.
    rejected: bool = False
    # The frame's own identity: (empty mark, full mark, level before, level
    # after). A replayed record carries exactly these four again, so it is the
    # dependable duplicate check — the timestamp window below is the fallback
    # for frames that carry no usable levels. None when the frame had none.
    raw_key: Optional[tuple[int, int, int, int]] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "iso": datetime.fromtimestamp(self.timestamp, tz=timezone.utc).isoformat(),
            "timestamp": self.timestamp,
            "volume_ml": self.volume_ml,
            "rejected": self.rejected,
        }


class BottleState:
    """In-memory state with HA-Store-backed persistence."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        bottle_size_ml: int,
    ) -> None:
        self._hass = hass
        self._store: Store = BottleStore(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}_{entry_id}"
        )

        self.bottle_size_ml = bottle_size_ml
        self.current_fill_ml: int = bottle_size_ml
        self.lifetime_total_ml: float = 0.0
        self.last_refill_ts: Optional[float] = None
        self.last_seen: Optional[float] = None

        # Sip history (in-memory only, dedup window).
        self.sips: deque[Sip] = deque(maxlen=200)
        self.last_sip: Optional[Sip] = None

        # Daily total with day rollover.
        self._today_date: str = ""
        self._total_today_ml: float = 0.0
        self._sips_today: int = 0
        self._refills_today: int = 0

        # The bottle's OWN calibrated empty and full sensor marks, as sent with
        # every sip frame. When these are known they beat anything we can learn:
        # they are what the bottle measures its own levels against. Learned
        # anchors below stay as the fallback for bottles that never send a
        # usable pair.
        self.mark_empty_raw: Optional[int] = None
        self.mark_full_raw: Optional[int] = None

        # Weight calibration (16-bit raw values). "full" is the bootstrap/refill
        # anchor; "empty" is the learned tare (lightest settled reading), which
        # is the stable zero reference fill is measured up from.
        self.weight_full_raw: Optional[int] = None
        self.weight_empty_raw: Optional[int] = None
        self.weight_raw: Optional[int] = None  # most recent stable u16 reading

        # Set once the schedule HydroSync's handshake left on the bottle has
        # been wiped. Persisted, so it happens once per bottle and never again.
        self.schedule_cleared: bool = False

        # Set when drink reminders were switched off but the schedule could not
        # be taken off the bottle at the time — out of range, or the write was
        # refused. Persisted, so the wipe still happens on the next connection
        # instead of leaving the bottle glowing to a schedule nothing is
        # maintaining. Cleared as soon as the wipe lands.
        self.schedule_clear_pending: bool = False

        # Per-bottle raw-units-per-mL, learned from sip frames (issue #11).
        # Pooled as decaying sums of (raw weight drop, mL); see raw_per_ml.
        self._scale_raw_sum: float = 0.0
        self._scale_ml_sum: float = 0.0
        # The "stop" level of the last counted sip frame. The next frame's
        # "start" should equal it; a jump up means a refill in between.
        self._last_frame_level_stop: Optional[int] = None
        self._last_refill_source: Optional[str] = None

    # ----------------------------------------------------------- persistence

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.current_fill_ml = int(data.get("current_fill_ml", self.bottle_size_ml))
        self.lifetime_total_ml = float(data.get("lifetime_total_ml") or 0)
        self.last_refill_ts = data.get("last_refill_ts")
        self._today_date = str(data.get("today_date") or "")
        self._total_today_ml = float(data.get("total_today_ml") or 0)
        self._sips_today = int(data.get("sips_today") or 0)
        self._refills_today = int(data.get("refills_today") or 0)
        self.mark_empty_raw = data.get("mark_empty_raw")
        self.mark_full_raw = data.get("mark_full_raw")
        self.schedule_cleared = bool(data.get("schedule_cleared", False))
        self.schedule_clear_pending = bool(data.get("schedule_clear_pending", False))
        self.weight_full_raw = data.get("weight_full_raw")
        self.weight_empty_raw = data.get("weight_empty_raw")
        self._scale_raw_sum = float(data.get("scale_raw_sum") or 0.0)
        self._scale_ml_sum = float(data.get("scale_ml_sum") or 0.0)
        # The stored key keeps its original name so an existing bottle's saved
        # state is read back unchanged; only the attribute was renamed.
        self._last_frame_level_stop = data.get("last_frame_weight_after")
        self._last_refill_source = data.get("last_refill_source")

        # Restore the recent-sip dedup window. Without this, a HA restart
        # empties the dedup history, and the bottle's initial drain replays its
        # buffered sips as brand-new ones — double-counting into the persisted
        # lifetime/today totals.
        for raw in data.get("recent_sips") or []:
            try:
                key = raw.get("raw_key")
                self.sips.append(
                    Sip(
                        timestamp=float(raw["timestamp"]),
                        volume_ml=float(raw["volume_ml"]),
                        rejected=bool(raw.get("rejected", False)),
                        raw_key=tuple(int(v) for v in key) if key else None,
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        # Rejected sips are in the window purely to be recognised on replay, so
        # a phantom must not resurface as 'last sip' after a restart.
        counted = [s for s in self.sips if not s.rejected]
        if counted:
            self.last_sip = max(counted, key=lambda s: s.timestamp)
            self.last_seen = self.last_sip.timestamp

    async def async_save(self) -> None:
        await self._store.async_save(
            {
                "current_fill_ml": self.current_fill_ml,
                "lifetime_total_ml": self.lifetime_total_ml,
                "last_refill_ts": self.last_refill_ts,
                "today_date": self._today_date,
                "total_today_ml": self._total_today_ml,
                "sips_today": self._sips_today,
                "refills_today": self._refills_today,
                "mark_empty_raw": self.mark_empty_raw,
                "mark_full_raw": self.mark_full_raw,
                "schedule_cleared": self.schedule_cleared,
                "schedule_clear_pending": self.schedule_clear_pending,
                "weight_full_raw": self.weight_full_raw,
                "weight_empty_raw": self.weight_empty_raw,
                "scale_raw_sum": self._scale_raw_sum,
                "scale_ml_sum": self._scale_ml_sum,
                "last_frame_weight_after": self._last_frame_level_stop,
                "last_refill_source": self._last_refill_source,
                # Persist the dedup window so replays after a restart are
                # recognised as duplicates rather than re-counted.
                "recent_sips": [
                    {
                        "timestamp": s.timestamp,
                        "volume_ml": s.volume_ml,
                        "rejected": s.rejected,
                        "raw_key": list(s.raw_key) if s.raw_key else None,
                    }
                    for s in list(self.sips)[-SIP_DEDUP_WINDOW:]
                ],
            }
        )

    # --------------------------------------------------------------- mutations

    def set_bottle_size(self, size_ml: int) -> None:
        self.bottle_size_ml = size_ml
        if self.current_fill_ml > size_ml:
            self.current_fill_ml = size_ml

    def _local_date_str(self, ts: Optional[float] = None) -> str:
        """Return YYYY-MM-DD in HA's configured local timezone.

        Using HA's configured zone (Settings -> System -> General) keeps the
        'water today' counter and the new sip/refill counters in sync with
        what the user sees on the wall clock, including DST transitions.
        """
        if ts is None:
            return dt_util.now().strftime("%Y-%m-%d")
        return dt_util.as_local(
            datetime.fromtimestamp(ts, tz=timezone.utc)
        ).strftime("%Y-%m-%d")

    def _maybe_rollover(self, ts: Optional[float] = None) -> None:
        """Reset daily counters if `ts` (or now) falls on a new local date."""
        date_str = self._local_date_str(ts)
        if date_str != self._today_date:
            self._today_date = date_str
            self._total_today_ml = 0
            self._sips_today = 0
            self._refills_today = 0

    def refill(self, source: str, weight_full_raw: Optional[int]) -> None:
        now = time.time()
        if (
            source == "cap_close"
            and self._last_refill_source == "sip_frame"
            and self.last_refill_ts is not None
            and 0 <= now - self.last_refill_ts < REFILL_DEDUP_WINDOW_S
        ):
            # A sip frame already showed this refill, then the slower cap-close
            # check settled on it too. Take its anchor, but don't count it or
            # reset fill twice: a sip may have been drunk in between. (The other
            # order is handled by _last_frame_level_stop; consecutive sip-frame
            # refills are always distinct, e.g. several replayed after a trip.)
            if weight_full_raw is not None:
                self.weight_full_raw = max(
                    weight_full_raw, self.weight_full_raw or weight_full_raw
                )
                self._last_frame_level_stop = weight_full_raw
            _LOGGER.debug(
                "refill (%s) already counted %.0fs ago",
                source, now - self.last_refill_ts,
            )
            return
        self._maybe_rollover()
        self.current_fill_ml = self.bottle_size_ml
        self.last_refill_ts = now
        self._last_refill_source = source
        # A "calibration" is the one-time bootstrap that establishes the full-
        # weight anchor (bottle assumed full); it isn't a user refill, so it
        # doesn't bump the daily refill counter.
        if source != "calibration":
            self._refills_today += 1
        if weight_full_raw is not None:
            self.weight_full_raw = weight_full_raw
            # The next sip frame's "start" will be this refilled level, which
            # must not be mistaken for a second, unobserved refill.
            self._last_frame_level_stop = weight_full_raw
        _LOGGER.info(
            "REFILL (%s): fill=%dml anchor=%s refills_today=%d",
            source,
            self.current_fill_ml,
            self.weight_full_raw,
            self._refills_today,
        )

    @property
    def marks_known(self) -> bool:
        """Whether the bottle has told us its own empty and full marks."""
        return (
            self.mark_empty_raw is not None
            and self.mark_full_raw is not None
            and self.mark_full_raw > self.mark_empty_raw
        )

    def note_marks(self, mark_empty: int, mark_full: int) -> bool:
        """Record the calibrated marks a sip frame carried. True if they moved."""
        if not mark_full > mark_empty >= 0:
            return False
        if (mark_empty, mark_full) == (self.mark_empty_raw, self.mark_full_raw):
            return False
        _LOGGER.info(
            "bottle reports its own calibration marks: empty=%d full=%d "
            "(%.3f raw units per mL)",
            mark_empty, mark_full, (mark_full - mark_empty) / self.bottle_size_ml,
        )
        self.mark_empty_raw = mark_empty
        self.mark_full_raw = mark_full
        return True

    def update_fill_from_weight(self, raw: int) -> bool:
        """Recompute current fill from a stable upright 16-bit weight reading.

        The bottle's own calibrated marks are used when it has sent them: they
        are the scale its own sensor is measured against, so fill needs no
        learning at all. A reading further than MARK_MARGIN outside those marks
        is not believed (bottle on its charger, tilted, or mid-pour) and is
        ignored rather than clamped.

        Without marks this falls back to the learned anchors: fill is measured
        up from the bottle's empty weight (tare), not down from the "full"
        anchor, because the tare is stable per bottle whereas "full" varies with
        how full it was actually filled. The tare is learned as the lightest
        settled reading seen; until a real drain has been observed we estimate
        down from the full anchor so a freshly-set-up (full) bottle still reads
        sensibly. Returns True if current_fill_ml changed.
        """
        self.weight_raw = raw

        if self.marks_known:
            share = protocol.marked_share(raw, self.mark_empty_raw, self.mark_full_raw)
            if share is None:
                _LOGGER.debug(
                    "ignoring weight %d: outside the bottle's marks %d-%d",
                    raw, self.mark_empty_raw, self.mark_full_raw,
                )
                return False
            new_fill = max(0, min(self.bottle_size_ml, round(share * self.bottle_size_ml)))
            if new_fill != self.current_fill_ml:
                self.current_fill_ml = new_fill
                return True
            return False

        if self.weight_full_raw is None:
            # Bootstrap: the first settled reading establishes the full-weight
            # anchor (bottle assumed full at calibration). A real refill
            # (cap open/close + weight jump) re-anchors at the true full later.
            self.weight_full_raw = raw
            self.current_fill_ml = self.bottle_size_ml
            _LOGGER.info("weight calibration: adopted %s as full anchor", raw)
            return True

        scale = self.raw_per_ml
        full_span = scale * self.bottle_size_ml
        # Learn the empty floor (tare) as the lightest settled reading. Only
        # accept candidates that are plausibly below the full anchor but not more
        # than a bottle's worth below it (which would be the bottle lifted off
        # the puck rather than genuinely empty).
        if (
            self.weight_full_raw - 1.3 * full_span <= raw < self.weight_full_raw
            and (self.weight_empty_raw is None or raw < self.weight_empty_raw)
        ):
            self.weight_empty_raw = raw

        if (
            self.weight_empty_raw is not None
            and self.weight_full_raw - self.weight_empty_raw >= 0.6 * full_span
        ):
            # Enough range observed: measure up from the learned empty floor, so
            # empty reads 0 regardless of how full the last fill actually was.
            new_fill = round((raw - self.weight_empty_raw) / scale)
        else:
            # Not drained enough yet to trust the floor: estimate down from full.
            new_fill = self.bottle_size_ml - round(
                (self.weight_full_raw - raw) / scale
            )
        new_fill = max(0, min(self.bottle_size_ml, new_fill))
        if new_fill != self.current_fill_ml:
            self.current_fill_ml = new_fill
            return True
        return False

    @property
    def raw_per_ml(self) -> float:
        """Raw weight units per mL for this bottle.

        Taken straight from the bottle's own marks when it has sent them: the
        span between empty and full is the bottle's capacity, by definition.
        Otherwise learned from sip frames once enough volume has been observed,
        and otherwise the RAW_UNITS_PER_ML default — which was measured on a
        32oz bottle and is ~20% off on the 21oz PRO, which is why it is learned.
        """
        if self.marks_known and self.bottle_size_ml > 0:
            return (self.mark_full_raw - self.mark_empty_raw) / self.bottle_size_ml
        if self._scale_ml_sum >= SCALE_MIN_ML_OBSERVED and self._scale_raw_sum > 0:
            return self._scale_raw_sum / self._scale_ml_sum
        return RAW_UNITS_PER_ML

    def _learn_scale(self, volume_ml: float, level_drop: int) -> None:
        sample = level_drop / volume_ml
        if not SCALE_SAMPLE_MIN <= sample <= SCALE_SAMPLE_MAX:
            _LOGGER.debug(
                "ignoring scale sample %.2f raw/mL (%d raw for %dml)",
                sample, level_drop, volume_ml,
            )
            return
        self._scale_raw_sum = self._scale_raw_sum * SCALE_SUM_DECAY + level_drop
        self._scale_ml_sum = self._scale_ml_sum * SCALE_SUM_DECAY + volume_ml

    def _frame_levels_usable(
        self, sip: Sip, level_start: int, level_stop: int
    ) -> bool:
        """Validate a frame's sensor levels without changing bottle state.

        An unusable pair must fail open for sip accounting, just as it does in
        the BLE parser, but must not calibrate fill or create a refill.
        """
        if sip.volume_ml <= 0 or not 0 < level_stop < level_start <= 65535:
            return False
        sample = (level_start - level_stop) / sip.volume_ml
        if not SCALE_SAMPLE_MIN <= sample <= SCALE_SAMPLE_MAX:
            return False
        last_stop = self._last_frame_level_stop
        max_gain = REFILL_MAX_BOTTLES * self.raw_per_ml * self.bottle_size_ml
        if last_stop is not None and level_start - last_stop > max_gain:
            _LOGGER.warning(
                "ignoring implausible level jump %d -> %d between sip frames",
                last_stop, level_start,
            )
            return False
        return True

    def add_sip(
        self,
        sip: Sip,
        rejected: bool = False,
        level_start: int = 0,
        level_stop: int = 0,
        mark_empty: int = 0,
        mark_full: int = 0,
    ) -> bool:
        """Append a sip if it isn't a duplicate. Returns True if it was counted.

        `rejected` marks a frame the BLE layer already found implausible. A
        rejected sip is still recorded in the dedup window, so the caller should
        persist whenever `sip.rejected` ends up True even though this returns
        False — see the note on the rejection branch below.

        `level_start`/`level_stop` are the bottle's sensor levels either side of
        the drink, and `mark_empty`/`mark_full` its own calibrated marks — the
        same four fields `protocol.Packet` names. All four are 0 when the frame
        has none (short frames, some firmwares).
        """
        # The marks are the bottle's own scale, so record them before anything
        # else uses raw_per_ml — even if this sip turns out to be a duplicate.
        if mark_full or mark_empty:
            self.note_marks(mark_empty, mark_full)

        # The frame's own identity, when it carried one. Two records with the
        # same marks and the same levels either side are the same record.
        if sip.raw_key is None and mark_full > mark_empty >= 0 and level_start:
            sip.raw_key = (mark_empty, mark_full, level_start, level_stop)

        # Dedup, in order of how much the check can be trusted:
        #
        # 1. The frame's own identity. A record the bottle has not managed to
        #    pop off its queue comes back byte-for-byte except for how long ago
        #    it says the sip was — so the timestamp check below can miss it
        #    once that figure has drifted past the tolerance, but this cannot.
        # 2. Same volume at about the same moment, for frames carrying no
        #    usable levels (short frames, and firmwares that send none).
        window = list(self.sips)[-SIP_DEDUP_WINDOW:]
        if sip.raw_key is not None:
            for existing in window:
                if existing.raw_key == sip.raw_key:
                    _LOGGER.debug(
                        "skipping a record the bottle has sent before: %s", sip.raw_key
                    )
                    return False
        for existing in window:
            if (
                abs(existing.timestamp - sip.timestamp)
                < SIP_DEDUP_TIMESTAMP_TOLERANCE_S
                and abs(existing.volume_ml - sip.volume_ml) < SIP_DEDUP_VOLUME_TOLERANCE_ML
            ):
                return False

        has_levels = self._frame_levels_usable(sip, level_start, level_stop)
        frame_refill = (
            has_levels
            and self._last_frame_level_stop is not None
            and level_start - self._last_frame_level_stop >= REFILL_MIN_DELTA_RAW
        )
        # A plausible refill can make room for a genuine post-refill sip, but
        # no refill/scale mutation is committed until all sip guards pass.
        fill_before = self.bottle_size_ml if frame_refill else self.current_fill_ml

        # A sip cannot be bigger than the water that was in the bottle. Without a
        # weight anchor that condition means "refilled out of band" and is handled
        # below; with an anchor we know the fill directly, so it means the frame
        # was corrupt and must not reach any counter.
        #
        # The slack is there because `current_fill_ml` lags an out-of-band refill
        # by a weight reading or two, and dropping a genuine post-refill sip would
        # be worse than letting a marginal one through. This guard is the weakest
        # of the set — the frame-level checks in ble.py are what actually catch a
        # corrupt frame — so widen the slack rather than tighten it if field
        # reports show real sips being dropped.
        anchored = self.weight_full_raw is not None or self.marks_known
        if not rejected and anchored:
            slack_ml = self.bottle_size_ml * SIP_FILL_SLACK_FRACTION
            if sip.volume_ml > fill_before + slack_ml:
                _LOGGER.warning(
                    "rejecting %.0fml sip: bottle only held %dml (+%dml slack)",
                    sip.volume_ml,
                    self.current_fill_ml,
                    round(slack_ml),
                )
                rejected = True

        # A rejected sip is still appended to the dedup window, and persisted
        # there, so the bottle's next drain recognises the record instead of
        # replaying it as new. Backing a phantom out of the totals while dropping
        # it from the window would leave the correction silently undone on the
        # next reconnect. It contributes to nothing else: no total, no count, and
        # it never becomes `last_sip`.
        if rejected:
            sip.rejected = True
            self.sips.append(sip)
            return False

        if frame_refill:
            self.refill("sip_frame", level_start)
        # Nothing to learn once the bottle has told us its own marks: the amount
        # and the level drop come from the same span, so a "sample" would only
        # restate the marks. The learned scale stays for bottles that send none.
        if has_levels and not self.marks_known:
            self._learn_scale(sip.volume_ml, level_start - level_stop)

        # Day rollover is keyed on wall-clock *now* (in HA's configured local
        # timezone), never on the sip's own timestamp. Buffered sips replayed
        # on reconnect carry old timestamps; keying rollover off them would roll
        # 'today' backwards and zero the daily counters (issue #4).
        self._maybe_rollover()

        self.sips.append(sip)
        self.lifetime_total_ml += sip.volume_ml

        # Only count toward 'today' if the sip actually falls on today's local
        # date. Historical/replayed sips still contribute to the lifetime total.
        if self._local_date_str(sip.timestamp) == self._today_date:
            self._total_today_ml += sip.volume_ml
            self._sips_today += 1

        # 'Last sip' / 'last seen' advance forward only, so a replayed old frame
        # can't make the last-sip sensor jump backwards (issue #4).
        if self.last_sip is None or sip.timestamp >= self.last_sip.timestamp:
            self.last_sip = sip
            self.last_seen = sip.timestamp

        # Sip-exceeds-fill: bottle was clearly refilled out-of-band. Only used as
        # a fallback while we have no scale to track fill directly.
        if not anchored and sip.volume_ml > self.current_fill_ml:
            self.current_fill_ml = max(0, round(self.bottle_size_ml - sip.volume_ml))
            self.last_refill_ts = sip.timestamp
            _LOGGER.info(
                "REFILL (auto: sip exceeded fill) -> %dml after %.0fml sip",
                self.current_fill_ml,
                sip.volume_ml,
            )
        elif not anchored:
            # Sip-decrement fallback while we have no scale.
            self.current_fill_ml = max(0, round(self.current_fill_ml - sip.volume_ml))

        # The frame's "stop" level is the bottle's own reading right after this
        # sip, so fill can't drift from what was just drunk. Only once there is a
        # scale to read it against: before that, the first reading would be
        # adopted as "full", and a replayed sip from hours ago would then claim
        # the bottle is brim full.
        if has_levels:
            self._last_frame_level_stop = level_stop
            if anchored:
                self.update_fill_from_weight(level_stop)

        return True

    @property
    def total_today_ml(self) -> float:
        # Late-day rollover: if no sip has come in yet today, we still want
        # the sensor to read 0 once midnight has passed (in HA's local zone).
        if self._local_date_str() != self._today_date:
            return 0
        return self._total_today_ml

    @property
    def sips_today(self) -> int:
        if self._local_date_str() != self._today_date:
            return 0
        return self._sips_today

    @property
    def refills_today(self) -> int:
        if self._local_date_str() != self._today_date:
            return 0
        return self._refills_today

    @property
    def current_fill_pct(self) -> int:
        if self.bottle_size_ml <= 0:
            return 0
        return round(100 * self.current_fill_ml / self.bottle_size_ml)
