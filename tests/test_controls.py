"""The bottle controls, from the entity's point of view down to the write.

Every control is stored in the config entry's options and pushed to the bottle
by the coordinator; nothing writes to the bottle from an entity directly. What
this file holds:

  * a setting that hasn't been changed reads its default, and reminders are off
    until switched on;
  * changing a setting while reminders are off writes nothing to the bottle;
  * several changes in a row end in one schedule write, not five;
  * the leftover schedule the old handshake wrote is wiped once per bottle, and
    a failed wipe is retried on the next connection;
  * switching reminders off while the bottle is away does not throw, and the
    schedule is still taken off it on the next connection;
  * the schedule — and with it the bottle's clock — is re-sent once a day;
  * a control pressed while the bottle is away says so instead of failing
    silently.

Run: python3 tests/test_controls.py
"""

import asyncio
import sys
import unittest

import ha_full_stub as stub

stub.load_package()
coordinator = sys.modules["hsp.coordinator"]
const = sys.modules["hsp.const"]
protocol = sys.modules["hsp.protocol"]
HomeAssistantError = sys.modules["homeassistant.exceptions"].HomeAssistantError


class FakeClient:
    """Records what the coordinator asked the bottle to do."""

    def __init__(self, firmware="80.18", fail=None):
        self.connected = True
        self.firmware = protocol.Firmware.parse(firmware) if firmware else None
        self.calls = []
        self.reminders = []
        self.colour = "white"
        self.fail = fail
        self.address = "AA:BB:CC:DD:EE:FF"
        # Held open by a test to prove two rapid changes coalesce.
        self.gate = None

    def _record(self, name, *args):
        self.calls.append((name,) + args)
        if self.fail == name:
            raise RuntimeError("the bottle said no")

    async def async_clear_schedule(self):
        self._record("clear")

    async def async_read_colour(self):
        self._record("read_colour")
        return self.colour

    async def async_write_reminders(self, glow, total_ml, now_s):
        if self.gate is not None:
            await self.gate.wait()
        self._record("reminders", glow, total_ml, now_s)
        self.reminders.append(glow)

    async def async_write_day_total(self, total_ml):
        self._record("day_total", total_ml)

    async def async_find(self, light):
        self._record("find", light)

    async def async_calibrate_empty(self):
        self._record("calibrate_empty")

    async def async_calibrate_full(self):
        self._record("calibrate_full")

    async def async_set_colour(self, colour):
        self._record("set_colour", colour)
        return colour

    def request_force_sync(self):
        self._record("force_sync")


def make_coordinator(options=None, firmware="80.18", fail=None):
    entry = stub.ConfigEntry(entry_id="e1", title="h2o00003158", options=options)
    c = coordinator.HidrateSparkCoordinator(
        stub.FakeHass(), entry, "AA:BB:CC:DD:EE:FF", "h2o00003158", 621
    )
    c._client = FakeClient(firmware=firmware, fail=fail)
    return c


def names(client):
    return [call[0] for call in client.calls]


class DefaultsTest(unittest.TestCase):
    def test_an_unset_control_reads_its_default(self):
        c = make_coordinator()
        self.assertEqual(c.option(const.CONF_GOAL_ML), const.DEFAULT_GOAL_ML)
        self.assertEqual(c.option(const.CONF_WAKE), const.DEFAULT_WAKE)
        self.assertEqual(c.option(const.CONF_LIGHT), const.DEFAULT_LIGHT)

    def test_reminders_are_off_until_they_are_switched_on(self):
        self.assertFalse(make_coordinator().option(const.CONF_MANAGE_REMINDERS))

    def test_a_stored_setting_wins_over_the_default(self):
        c = make_coordinator(options={const.CONF_GOAL_ML: 2500})
        self.assertEqual(c.option(const.CONF_GOAL_ML), 2500)

    def test_an_unknown_key_is_simply_unset(self):
        self.assertIsNone(make_coordinator().option("not_a_control"))


class SetOptionTest(unittest.TestCase):
    def test_a_change_is_stored_in_the_entry(self):
        c = make_coordinator()
        asyncio.run(c.async_set_option(const.CONF_GOAL_ML, 2500))
        self.assertEqual(c.entry.options[const.CONF_GOAL_ML], 2500)
        self.assertEqual(c.option(const.CONF_GOAL_ML), 2500)

    def test_a_change_while_reminders_are_off_writes_nothing_to_the_bottle(self):
        c = make_coordinator()
        asyncio.run(c.async_set_option(const.CONF_GOAL_ML, 2500))
        self.assertEqual(names(c._client), [])

    def test_setting_the_same_value_again_does_nothing_at_all(self):
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})
        asyncio.run(c.async_set_option(const.CONF_MANAGE_REMINDERS, True))
        self.assertEqual(names(c._client), [])
        self.assertEqual(c.hass.config_entries.updates, [])

    def test_switching_reminders_on_writes_the_schedule(self):
        c = make_coordinator()
        asyncio.run(c.async_set_option(const.CONF_MANAGE_REMINDERS, True))
        self.assertEqual(names(c._client), ["reminders"])

    def test_switching_reminders_off_takes_the_schedule_back_off_the_bottle(self):
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})
        asyncio.run(c.async_set_option(const.CONF_MANAGE_REMINDERS, False))
        self.assertEqual(names(c._client), ["clear"], "and no reminder write after it")

    def test_a_change_while_reminders_are_on_resends_the_schedule(self):
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})
        asyncio.run(c.async_set_option(const.CONF_FREQUENCY_MIN, 90))
        self.assertEqual(names(c._client), ["reminders"])
        self.assertEqual(c._client.reminders[0].frequency_min, 90)

    def test_clearing_a_schedule_the_bottle_refuses_is_reported(self):
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True}, fail="clear")
        with self.assertRaises(HomeAssistantError):
            asyncio.run(c.async_set_option(const.CONF_MANAGE_REMINDERS, False))
        self.assertFalse(c.option(const.CONF_MANAGE_REMINDERS), "the setting still stuck")
        self.assertTrue(
            c.state.schedule_clear_pending, "and the wipe is still owed, so it is retried"
        )

    def test_switching_reminders_off_while_the_bottle_is_away_does_not_fail(self):
        # The switch is settable while the bottle is out of range, so switching
        # it off must not throw at whoever flipped it. The wipe is remembered.
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})
        c._client.connected = False
        asyncio.run(c.async_set_option(const.CONF_MANAGE_REMINDERS, False))
        self.assertFalse(c.option(const.CONF_MANAGE_REMINDERS))
        self.assertEqual(names(c._client), [], "nothing could be written")
        self.assertTrue(c.state.schedule_clear_pending)

    def test_the_owed_wipe_happens_on_the_next_connection(self):
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})
        c.state.schedule_cleared = True  # the once-ever wipe is long done
        c._client.connected = False
        asyncio.run(c.async_set_option(const.CONF_MANAGE_REMINDERS, False))
        c._client.connected = True
        asyncio.run(c._handle_ready())
        self.assertEqual(names(c._client), ["clear", "read_colour"])
        self.assertFalse(c.state.schedule_clear_pending)

    def test_switching_reminders_back_on_cancels_the_owed_wipe(self):
        # The schedule write overwrites every row anyway, so wiping first would
        # only undo what was just asked for. Cancelled on disk as well as in
        # memory: a restart before the next save would otherwise come back
        # still owing the wipe and take off the schedule just written.
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})
        c._client.connected = False
        asyncio.run(c.async_set_option(const.CONF_MANAGE_REMINDERS, False))
        asyncio.run(c.async_set_option(const.CONF_MANAGE_REMINDERS, True))
        self.assertFalse(c.state.schedule_clear_pending)
        self.assertFalse(c.state._store._data["schedule_clear_pending"])


class GlowSettingsTest(unittest.TestCase):
    def test_the_settings_are_read_from_the_options(self):
        c = make_coordinator(
            options={
                const.CONF_GOAL_ML: 2500,
                const.CONF_FREQUENCY_MIN: 90,
                const.CONF_WAKE: "06:30:00",
                const.CONF_SLEEP: "21:45:00",
                const.CONF_LIGHT: "pulse",
                const.CONF_GLOW_ALWAYS: True,
            }
        )
        glow = c._glow_settings()
        self.assertEqual(glow.goal_ml, 2500)
        self.assertEqual(glow.frequency_min, 90)
        self.assertEqual(glow.wake_s, 6 * 3600 + 1800)
        self.assertEqual(glow.sleep_s, 21 * 3600 + 2700)
        self.assertEqual(glow.light, protocol.LIGHTS["pulse"])
        self.assertTrue(glow.always)

    def test_glow_on_every_sip_is_never_asked_for(self):
        # It has never been seen working on a PRO, so it is not offered.
        self.assertFalse(make_coordinator()._glow_settings().on_sip)

    def test_an_unreadable_time_falls_back_to_the_default(self):
        c = make_coordinator(options={const.CONF_WAKE: "not a time"})
        self.assertEqual(c._glow_settings().wake_s, 7 * 3600)

    def test_an_unknown_light_style_falls_back_to_the_default(self):
        c = make_coordinator(options={const.CONF_LIGHT: "disco"})
        self.assertEqual(
            c._glow_settings().light, protocol.LIGHTS[const.DEFAULT_LIGHT]
        )

    def test_the_clock_sent_is_local_time(self):
        # The stubbed local clock is 12:00.
        self.assertEqual(make_coordinator()._now_seconds(), 12 * 3600)


class ReadyTest(unittest.TestCase):
    def test_the_leftover_schedule_is_wiped_on_the_first_connection(self):
        c = make_coordinator()
        asyncio.run(c._handle_ready())
        self.assertEqual(names(c._client), ["clear", "read_colour"])
        self.assertTrue(c.state.schedule_cleared)

    def test_it_is_not_wiped_again_on_the_next_connection(self):
        c = make_coordinator()
        asyncio.run(c._handle_ready())
        c._client.calls.clear()
        asyncio.run(c._handle_ready())
        self.assertEqual(names(c._client), ["read_colour"])

    def test_a_wipe_the_bottle_refused_is_retried_next_time(self):
        c = make_coordinator(fail="clear")
        asyncio.run(c._handle_ready())
        self.assertFalse(c.state.schedule_cleared, "so the next connection tries again")

    def test_reminders_are_synced_once_the_bottle_is_answering(self):
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})
        asyncio.run(c._handle_ready())
        self.assertEqual(names(c._client), ["clear", "read_colour", "reminders"])

    def test_nothing_is_scheduled_when_reminders_are_off(self):
        c = make_coordinator()
        asyncio.run(c._handle_ready())
        self.assertNotIn("reminders", names(c._client))

    def test_the_colour_the_bottle_is_holding_is_read_back(self):
        c = make_coordinator()
        asyncio.run(c._handle_ready())
        self.assertEqual(c.colour, "white")


class CoalesceTest(unittest.TestCase):
    def test_changes_made_while_a_write_is_in_flight_become_one_more_write(self):
        # Four settings changed in quick succession is one schedule write for the
        # first, and exactly one more covering the other three — seventeen writes
        # per schedule is slow enough that four of them back to back would be
        # minutes of the bottle dropping writes.
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})

        async def go():
            c._client.gate = asyncio.Event()
            tasks = [asyncio.create_task(c.async_sync_reminders()) for _ in range(4)]
            await asyncio.sleep(0)  # let the first reach the blocked write
            c._client.gate.set()
            await asyncio.gather(*tasks)

        asyncio.run(go())
        self.assertEqual(names(c._client), ["reminders", "reminders"])

    def test_a_later_change_still_gets_its_own_write(self):
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})
        asyncio.run(c.async_sync_reminders())
        asyncio.run(c.async_sync_reminders())
        self.assertEqual(names(c._client), ["reminders", "reminders"])

    def test_syncing_with_the_bottle_away_is_left_to_the_next_connection(self):
        c = make_coordinator()
        c._client.connected = False
        asyncio.run(c.async_sync_reminders())
        self.assertEqual(names(c._client), [])

    def test_a_refused_schedule_write_does_not_raise_at_the_user(self):
        # Nobody pressed anything: this runs on connect and after a sip.
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True}, fail="reminders")
        asyncio.run(c.async_sync_reminders())  # must not raise
        self.assertEqual(names(c._client), ["reminders"])


class PressedControlTest(unittest.TestCase):
    def test_find_uses_the_chosen_style(self):
        c = make_coordinator(options={const.CONF_LIGHT: "pulse"})
        asyncio.run(c.async_find())
        self.assertEqual(c._client.calls, [("find", protocol.LIGHTS["pulse"])])

    def test_both_calibrate_buttons_reach_the_bottle(self):
        c = make_coordinator()
        asyncio.run(c.async_calibrate_empty())
        asyncio.run(c.async_calibrate_full())
        self.assertEqual(names(c._client), ["calibrate_empty", "calibrate_full"])

    def test_the_colour_set_is_the_one_read_back(self):
        c = make_coordinator()
        asyncio.run(c.async_set_colour("white"))
        self.assertEqual(c.colour, "white")

    def test_every_control_says_so_when_the_bottle_is_away(self):
        for action in ("async_find", "async_calibrate_empty", "async_calibrate_full"):
            with self.subTest(action):
                c = make_coordinator()
                c._client.connected = False
                with self.assertRaises(HomeAssistantError):
                    asyncio.run(getattr(c, action)())
        c = make_coordinator()
        c._client.connected = False
        with self.assertRaises(HomeAssistantError):
            asyncio.run(c.async_set_colour("white"))

    def test_a_control_with_no_bottle_at_all_says_so_too(self):
        c = make_coordinator()
        c._client = None
        with self.assertRaises(HomeAssistantError):
            asyncio.run(c.async_find())

    def test_a_refused_press_says_what_failed(self):
        c = make_coordinator(fail="calibrate_empty")
        with self.assertRaises(HomeAssistantError) as caught:
            asyncio.run(c.async_calibrate_empty())
        self.assertIn("empty mark", str(caught.exception))

    def test_a_refused_colour_says_what_failed(self):
        c = make_coordinator(fail="set_colour")
        with self.assertRaises(HomeAssistantError) as caught:
            asyncio.run(c.async_set_colour("white"))
        self.assertIn("glow colour", str(caught.exception))

    def test_whether_this_bottle_can_take_a_colour_comes_from_its_firmware(self):
        self.assertTrue(make_coordinator(firmware="80.18").can_set_colour)
        self.assertFalse(make_coordinator(firmware="104.0").can_set_colour)
        self.assertFalse(make_coordinator(firmware=None).can_set_colour)

    def test_whether_this_bottle_can_be_calibrated_comes_from_its_firmware(self):
        self.assertTrue(make_coordinator(firmware="80.18").can_calibrate)
        self.assertFalse(make_coordinator(firmware="7.24").can_calibrate)
        # A version string we could not read is attempted, not refused, which
        # is what the BLE layer does: the bytes are harmless on a bottle that
        # ignores them, and refusing would lock out every unparsed firmware.
        self.assertTrue(make_coordinator(firmware=None).can_calibrate)


class DailyResyncTest(unittest.TestCase):
    """The bottle has no clock, so the one we set it drifts (README, reminders)."""

    def test_the_resync_runs_once_a_day(self):
        self.assertEqual(coordinator.CLOCK_RESYNC_INTERVAL.total_seconds(), 24 * 3600)

    def test_the_resync_rewrites_the_schedule_which_carries_the_clock(self):
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})
        asyncio.run(c._async_daily_resync())
        self.assertEqual(names(c._client), ["reminders"])

    def test_nothing_is_resent_while_reminders_are_off(self):
        c = make_coordinator()
        asyncio.run(c._async_daily_resync())
        self.assertEqual(names(c._client), [])

    def test_a_resync_with_the_bottle_away_is_left_to_the_next_connection(self):
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})
        c._client.connected = False
        asyncio.run(c._async_daily_resync())  # must not raise
        self.assertEqual(names(c._client), [])


class DayTotalTest(unittest.TestCase):
    # A real logged sip, timestamped on the stubbed "today" so it counts.
    SIP = (
        stub.ha_stub.local_ts(2026, 6, 18, 11, 59), 157.05, 25, False,
        35287, 35047, 34677, 35626,
    )

    def test_the_bottle_is_told_the_days_total_after_a_counted_sip(self):
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})
        asyncio.run(c._handle_sip(*self.SIP))
        self.assertEqual(names(c._client), ["day_total"])
        self.assertAlmostEqual(c._client.calls[0][1], 157.05, places=2)

    def test_it_is_not_told_anything_when_reminders_are_off(self):
        c = make_coordinator()
        asyncio.run(c._handle_sip(*self.SIP))
        self.assertEqual(names(c._client), [])

    def test_a_rejected_sip_does_not_move_the_total(self):
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True})
        rejected = self.SIP[:3] + (True,) + self.SIP[4:]
        asyncio.run(c._handle_sip(*rejected))
        self.assertEqual(names(c._client), [])

    def test_a_refused_total_write_never_loses_the_sip(self):
        c = make_coordinator(options={const.CONF_MANAGE_REMINDERS: True}, fail="day_total")
        asyncio.run(c._handle_sip(*self.SIP))  # must not raise
        self.assertAlmostEqual(c.state.total_today_ml, 157.05, places=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
