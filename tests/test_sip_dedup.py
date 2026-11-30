"""The sip dedup window survives a restart, so buffered sips replayed on
reconnect are not double-counted into the persisted totals."""

import asyncio
import unittest

from ha_stub import HomeAssistant, load_state, local_ts, set_now
import datetime as _dt
from ha_stub import TZ

state = load_state()
Sip = state.Sip


def new_bottle(size=946):
    return state.BottleState(HomeAssistant(), "entry", size)


def _restart(b1):
    """Persist b1, then return a fresh state that loaded the same store."""

    async def go():
        await b1.async_save()
        b2 = new_bottle()
        b2._store._data = b1._store._data
        await b2.async_load()
        return b2

    return asyncio.run(go())


class DedupPersistenceTest(unittest.TestCase):
    def setUp(self):
        set_now(_dt.datetime(2026, 6, 18, 12, 0, tzinfo=TZ))

    def test_replayed_sip_after_restart_is_deduped(self):
        b1 = new_bottle()
        self.assertTrue(b1.add_sip(Sip(timestamp=local_ts(2026, 6, 18, 11, 59), volume_ml=100)))
        self.assertEqual(b1.lifetime_total_ml, 100)

        b2 = _restart(b1)
        accepted = b2.add_sip(Sip(timestamp=local_ts(2026, 6, 18, 11, 59), volume_ml=100))
        self.assertFalse(accepted, "replayed buffered sip should be deduped after restart")
        self.assertEqual(b2.lifetime_total_ml, 100, "totals must not double-count on replay")

    def test_distinct_sip_after_restart_still_counts(self):
        b1 = new_bottle()
        b1.add_sip(Sip(timestamp=local_ts(2026, 6, 18, 11, 0), volume_ml=100))

        b2 = _restart(b1)
        self.assertTrue(
            b2.add_sip(Sip(timestamp=local_ts(2026, 6, 18, 11, 30), volume_ml=120)),
            "a genuinely new sip must still be accepted after restart",
        )
        self.assertEqual(b2.lifetime_total_ml, 220)

    def test_rejected_sip_survives_a_restart_in_the_window(self):
        # Prod's phantom entry was deliberately left in recent_sips when the
        # totals were corrected by hand, precisely so the next drain wouldn't
        # replay it. Persisting the rejection is what makes that work.
        b1 = new_bottle()
        b1.add_sip(Sip(timestamp=local_ts(2026, 6, 18, 11, 0), volume_ml=100))
        b1.add_sip(Sip(timestamp=local_ts(2026, 6, 18, 11, 30), volume_ml=946), rejected=True)
        self.assertEqual(b1.lifetime_total_ml, 100)

        b2 = _restart(b1)
        self.assertEqual(b2.lifetime_total_ml, 100, "the phantom must not be restored")
        self.assertFalse(
            b2.add_sip(Sip(timestamp=local_ts(2026, 6, 18, 11, 30), volume_ml=946)),
            "and its replay must still be recognised",
        )
        self.assertEqual(b2.lifetime_total_ml, 100)
        self.assertEqual(
            b2.last_sip.volume_ml, 100,
            "the phantom must not be the last sip after a restart",
        )

    def test_dedup_tolerates_the_jitter_in_a_replayed_timestamp(self):
        # A record is backdated by the "seconds ago" the bottle reports, counted
        # from whenever the frame arrived. A replay of the same record therefore
        # lands a second or two away from the original rather than exactly on it.
        b = new_bottle()
        ts = local_ts(2026, 6, 18, 11, 59)
        self.assertTrue(b.add_sip(Sip(timestamp=ts, volume_ml=100)))
        self.assertFalse(
            b.add_sip(Sip(timestamp=ts + 2, volume_ml=100)),
            "the same record re-notified moments later is a duplicate",
        )
        self.assertEqual(b.lifetime_total_ml, 100)

    def test_dedup_tolerates_a_rounding_error_in_a_fractional_amount(self):
        # Amounts are fractional since v0.4.0, so a replayed record works out to
        # within a rounding error of the original rather than to the same number.
        b = new_bottle()
        ts = local_ts(2026, 6, 18, 11, 59)
        self.assertTrue(b.add_sip(Sip(timestamp=ts, volume_ml=157.05)))
        self.assertFalse(
            b.add_sip(Sip(timestamp=ts + 1, volume_ml=157.2)),
            "the same record decoded again is a duplicate",
        )
        self.assertTrue(
            b.add_sip(Sip(timestamp=ts + 1, volume_ml=160.32)),
            "a genuinely different drink moments later is not",
        )


class FrameIdentityTest(unittest.TestCase):
    """The record's own identity is what the dedup leans on first.

    A bottle that never manages to pop a record off its queue re-sends it with
    a larger "seconds ago" each time, which walks the computed timestamp
    forward. Past the five-second window the timestamp check stops recognising
    it, and the same mouthful would be counted again and again.
    """

    MARKS = (34677, 35626)
    LEVELS = (35287, 35047)

    def _add(self, bottle, ts, volume=157.05):
        return bottle.add_sip(
            Sip(timestamp=ts, volume_ml=volume),
            weight_before=self.LEVELS[0],
            weight_after=self.LEVELS[1],
            mark_empty=self.MARKS[0],
            mark_full=self.MARKS[1],
        )

    def setUp(self):
        set_now(_dt.datetime(2026, 6, 18, 12, 0, tzinfo=TZ))

    def test_a_record_resent_much_later_is_still_the_same_record(self):
        b = new_bottle()
        ts = local_ts(2026, 6, 18, 11, 59)
        self.assertTrue(self._add(b, ts))
        self.assertFalse(
            self._add(b, ts + 600),
            "the same marks and the same levels are the same drink",
        )
        self.assertAlmostEqual(b.lifetime_total_ml, 157.05, places=2)

    def test_a_different_drink_is_not_caught_by_it(self):
        b = new_bottle()
        ts = local_ts(2026, 6, 18, 11, 59)
        self.assertTrue(self._add(b, ts))
        self.assertTrue(
            b.add_sip(
                Sip(timestamp=ts + 600, volume_ml=160.32),
                weight_before=35047, weight_after=34805,
                mark_empty=self.MARKS[0], mark_full=self.MARKS[1],
            )
        )

    def test_the_identity_survives_a_restart(self):
        b1 = new_bottle()
        ts = local_ts(2026, 6, 18, 11, 59)
        self._add(b1, ts)
        b2 = _restart(b1)
        self.assertFalse(
            self._add(b2, ts + 600),
            "a record replayed after a restart is still the same record",
        )
        self.assertAlmostEqual(b2.lifetime_total_ml, 157.05, places=2)

    def test_a_frame_with_no_levels_falls_back_to_the_timestamp_window(self):
        b = new_bottle()
        ts = local_ts(2026, 6, 18, 11, 59)
        self.assertTrue(b.add_sip(Sip(timestamp=ts, volume_ml=100)))
        self.assertFalse(b.add_sip(Sip(timestamp=ts + 2, volume_ml=100)))
        self.assertTrue(b.add_sip(Sip(timestamp=ts + 600, volume_ml=100)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
