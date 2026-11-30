"""The bottle's bytes: the sip frame layout and every command we send it.

protocol.py imports neither Home Assistant nor bleak, so this needs no stubs at
all — it is the one module that can be checked purely on its numbers.

The layout and the command bytes are documented by tech2urdoor/ha-hidrate-spark
(MIT); the expected values here are written out longhand so a change to the
module has to be deliberate.

Run: python3 tests/test_protocol.py
"""

import importlib.util
import os
import struct
import sys
import unittest


def _load():
    base = os.path.join(
        os.path.dirname(__file__), "..", "custom_components", "hidratespark_bluetooth_proxy"
    )
    spec = importlib.util.spec_from_file_location("protocol", os.path.join(base, "protocol.py"))
    module = importlib.util.module_from_spec(spec)
    # Registered before execution: the dataclasses in it need to find their own
    # module while they are being built.
    sys.modules["protocol"] = module
    spec.loader.exec_module(module)
    return module


protocol = _load()

# A real frame from the 621 mL bottle: remaining=1, byte 1 = 25%, 4 seconds ago,
# empty mark 34677, full mark 35626, level 35287 -> 35047.
REAL_FRAME = bytes.fromhex("0119ea000400000075872a8bd789e78800000000")


class SipFrameTest(unittest.TestCase):
    def test_a_real_frame_decodes_field_by_field(self):
        p = protocol.parse_packet(REAL_FRAME)
        self.assertTrue(p.complete)
        self.assertEqual(p.remaining, 1)
        self.assertEqual(p.unused, 234, "the running total is little-endian")
        self.assertEqual(p.seconds_ago, 4, "a signed little-endian i32, not 117")
        self.assertEqual((p.low, p.high), (34677, 35626), "the bottle's own marks")
        self.assertEqual((p.start, p.stop), (35287, 35047))

    def test_a_short_frame_carries_only_the_queue_length(self):
        p = protocol.parse_packet(bytes([3, 0]))
        self.assertFalse(p.complete)
        self.assertEqual(p.remaining, 3)
        self.assertEqual((p.low, p.high, p.start, p.stop), (0, 0, 0, 0))

    def test_an_empty_frame_is_harmless(self):
        self.assertEqual(protocol.parse_packet(b"").remaining, 0)

    def test_sixteen_bytes_is_enough(self):
        p = protocol.parse_packet(REAL_FRAME[: protocol.SIP_FRAME_LENGTH])
        self.assertTrue(p.complete)
        self.assertEqual((p.start, p.stop), (35287, 35047))

    def test_the_record_key_is_the_levels_and_the_marks(self):
        self.assertEqual(
            protocol.parse_packet(REAL_FRAME).raw_key, (34677, 35626, 35287, 35047)
        )

    def test_amount_is_the_drop_across_the_marks(self):
        p = protocol.parse_packet(REAL_FRAME)
        # (35287 - 35047) of a 949-unit span, times 621 mL.
        self.assertAlmostEqual(protocol.amount_ml(p, 621), 240 / 949 * 621, places=6)
        self.assertAlmostEqual(protocol.amount_ml(p, 621), 157.0495, places=4)

    def test_fill_is_where_the_level_stopped(self):
        p = protocol.parse_packet(REAL_FRAME)
        self.assertAlmostEqual(protocol.fill_ml(p, 621), 370 / 949 * 621, places=6)

    def test_a_level_that_rose_is_a_negative_amount(self):
        p = protocol.Packet(1, True, 0, 0, 34677, 35626, 35000, 35200)
        self.assertLess(protocol.amount_ml(p, 621), 0)

    def test_levels_outside_the_marks_clamp_to_the_marks(self):
        # Both levels below the empty mark: no water, not a phantom drink. This
        # is what makes the 2026-09-03 corrupt frame work out to nothing.
        p = protocol.Packet(1, True, 0, 0, 34677, 35626, 34646, 34615)
        self.assertEqual(protocol.amount_ml(p, 621), 0.0)

    def test_a_zero_span_never_divides_by_zero(self):
        for low, high in ((0, 0), (35626, 35626), (35626, 34677)):
            with self.subTest(low=low, high=high):
                p = protocol.Packet(1, True, 0, 0, low, high, 35000, 34900)
                self.assertEqual(protocol.amount_ml(p, 621), 0.0)
                self.assertFalse(protocol.marks_usable(p))

    def test_marks_are_usable_only_when_they_are_a_real_span(self):
        self.assertTrue(protocol.marks_usable(protocol.parse_packet(REAL_FRAME)))
        self.assertFalse(
            protocol.marks_usable(protocol.parse_packet(bytes([1, 0]))),
            "a short frame has no marks to use",
        )


class MarkedShareTest(unittest.TestCase):
    def test_a_reading_between_the_marks_is_a_share(self):
        # Half way up the 949-unit span between the marks.
        self.assertAlmostEqual(protocol.marked_share(35151, 34677, 35626), 0.5, places=2)
        self.assertAlmostEqual(protocol.marked_share(34914, 34677, 35626), 0.25, places=2)

    def test_the_marks_themselves_are_empty_and_full(self):
        self.assertEqual(protocol.marked_share(34677, 34677, 35626), 0.0)
        self.assertEqual(protocol.marked_share(35626, 34677, 35626), 1.0)

    def test_a_little_drift_outside_the_marks_is_still_believed(self):
        # The bottle drifts; logged frames sit a few percent outside their marks.
        inside = 34677 - int(949 * protocol.MARK_MARGIN / 2)
        self.assertEqual(protocol.marked_share(inside, 34677, 35626), 0.0)

    def test_a_reading_far_outside_the_marks_is_not_believed(self):
        # On the charger, tilted or mid-pour: no answer beats a wrong one.
        self.assertIsNone(protocol.marked_share(40000, 34677, 35626))
        self.assertIsNone(protocol.marked_share(30000, 34677, 35626))

    def test_missing_or_nonsense_marks_give_no_answer(self):
        self.assertIsNone(protocol.marked_share(35000, None, 35626))
        self.assertIsNone(protocol.marked_share(35000, 34677, None))
        self.assertIsNone(protocol.marked_share(None, 34677, 35626))
        self.assertIsNone(protocol.marked_share(35000, 35626, 34677))


class WeightReadingTest(unittest.TestCase):
    def test_the_live_reading_is_big_endian(self):
        self.assertEqual(protocol.weight_reading(bytes([0x89, 0xD7])), 0x89D7)

    def test_a_single_byte_is_not_a_reading(self):
        self.assertIsNone(protocol.weight_reading(bytes([0x89])))


class FirmwareTest(unittest.TestCase):
    def test_it_parses_what_the_bottle_actually_reports(self):
        for raw, major, minor in (
            (" 80.18 ", 80, 18),
            ("90.11", 90, 11),
            ("7.24", 7, 24),
            ("2.1.4", 2, 1),
            ("50", 50, 0),
        ):
            with self.subTest(raw):
                fw = protocol.Firmware.parse(raw)
                self.assertEqual((fw.major, fw.minor), (major, minor))

    def test_it_parses_a_nul_padded_read(self):
        self.assertEqual(protocol.Firmware.parse(b"80.18\x00\x00").raw, "80.18")

    def test_an_unreadable_version_is_refused_not_guessed(self):
        for raw in ("", "unknown", "v.x"):
            with self.subTest(raw):
                with self.assertRaises(ValueError):
                    protocol.Firmware.parse(raw)

    def test_the_families(self):
        telink = protocol.Firmware(104, 0, "104.0")
        nordic = protocol.Firmware(80, 18, "80.18")
        steel = protocol.Firmware(55, 2, "55.2")
        old = protocol.Firmware(7, 1, "7.1")
        self.assertTrue(telink.is_telink)
        self.assertTrue(nordic.is_nordic)
        self.assertTrue(steel.is_steel)
        self.assertEqual([f.can_set_colour for f in (steel, nordic, telink, old)],
                         [True, True, False, False])
        self.assertEqual([f.acknowledges_each_sip for f in (telink, nordic, old)],
                         [True, False, True])
        self.assertFalse(old.calibrates, "calibration arrived at major 8")
        self.assertTrue(nordic.calibrates)


class CommandTest(unittest.TestCase):
    def test_the_history_byte_is_chosen_by_family(self):
        self.assertEqual(protocol.history_command(None), b"\x57", "the safe default")
        self.assertEqual(protocol.history_command(protocol.Firmware(80, 18, "80.18")), b"\x57")
        self.assertEqual(protocol.history_command(protocol.Firmware(104, 0, "104.0")), b"\x55")
        self.assertEqual(protocol.history_command(protocol.Firmware(29, 0, "29.0")), b"\x55")
        self.assertEqual(
            protocol.history_command(protocol.Firmware(7, 24, "7.24")), b"\x57",
            "7.24 and up take the newer byte despite the low major",
        )

    def test_acknowledge(self):
        self.assertEqual(protocol.acknowledge_command(), b"\x33")

    def test_calibrate(self):
        self.assertEqual(protocol.calibrate_empty_command(None), b"\xa0")
        self.assertEqual(
            protocol.calibrate_empty_command(protocol.Firmware(80, 18, "80.18")), b"\x40",
            "the steel generation and up use a different empty byte",
        )
        self.assertEqual(protocol.calibrate_full_command(), b"\x41")

    def test_find_is_one_style_byte(self):
        self.assertEqual(protocol.find_command(protocol.LIGHTS["high"]), b"\xb4")
        self.assertEqual(protocol.find_command(protocol.LIGHTS["pulse"]), b"\x00")

    def test_todays_total_is_hundredths_of_a_reference_bottle(self):
        # 1000 mL of a 592 mL reference = 168 hundredths, high byte first.
        self.assertEqual(protocol.day_total_command(1000, None), b"\x21\x00\xa8")
        self.assertEqual(
            protocol.day_total_command(1000, protocol.Firmware(7, 24, "7.24")),
            b"\x21\x00\x8c",
            "the oldest firmwares measure against a 710 mL bottle",
        )

    def test_a_total_over_two_bottles_still_fits_in_two_bytes(self):
        # 3000 mL is 506 hundredths of the 592 mL reference, so the high byte
        # carries the overflow rather than wrapping.
        self.assertEqual(protocol.day_total_command(3000, None), b"\x21\x01\xfa")

    def test_the_goal_is_hundredths_of_this_bottle(self):
        # 2000 mL goal on a 621 mL bottle = 322 hundredths = 0x01 0x42.
        self.assertEqual(protocol.goal_command(2000, 621), b"\x22\x01\x42")

    def test_a_bottle_with_no_size_is_refused_not_divided_by(self):
        with self.assertRaises(ValueError):
            protocol.goal_command(2000, 0)

    def test_the_glows(self):
        self.assertEqual(protocol.goal_glow_command(True), bytes((0x93, 61)))
        self.assertEqual(protocol.goal_glow_command(False), b"\x92")
        self.assertEqual(protocol.sip_glow_command(True), b"\xb1")
        self.assertEqual(protocol.sip_glow_command(False), b"\xb0")

    def test_the_clock_is_seconds_since_midnight(self):
        self.assertEqual(protocol.clock_command(7 * 3600), b"\x77\x00\x00\x00\x70\x62\x00\x00")

    def test_the_clock_wraps_rather_than_overflowing(self):
        self.assertEqual(
            protocol.clock_command(protocol.SECONDS_IN_DAY + 60),
            protocol.clock_command(60),
        )

    def test_seconds_since_midnight(self):
        self.assertEqual(protocol.seconds_since_midnight(7, 30), 27000)
        self.assertEqual(protocol.seconds_since_midnight(0, 0, 0), 0)
        self.assertEqual(protocol.seconds_since_midnight(24, 0), 0, "midnight, not 86400")


class ColourTest(unittest.TestCase):
    def test_a_colour_is_two_little_endian_rgb565_values(self):
        self.assertEqual(
            protocol.glow_colour_bytes(bytes(4), "white"),
            struct.pack("<HH", 0xCE9B, 0xFFFF),
        )

    def test_a_steel_bottle_keeps_the_size_it_believes_it_is(self):
        current = bytes([0x11, 0x22, 0, 0, 0, 0])
        written = protocol.colour_settings(current, "white")
        self.assertEqual(written[:2], current[:2], "the first two bytes are its size")
        self.assertEqual(written[2:], struct.pack("<HH", 0xCE9B, 0xFFFF))

    def test_a_wrong_length_read_is_refused_rather_than_padded(self):
        with self.assertRaises(ValueError):
            protocol.colour_settings(bytes(4), "white")
        with self.assertRaises(ValueError):
            protocol.glow_colour_bytes(bytes(6), "white")

    def test_every_colour_round_trips_through_its_name(self):
        for name in protocol.GLOW_COLOURS:
            with self.subTest(name):
                self.assertEqual(
                    protocol.colour_name(protocol.glow_colour_bytes(bytes(4), name)), name
                )
                self.assertEqual(
                    protocol.colour_name(protocol.colour_settings(bytes(6), name)), name
                )

    def test_a_colour_we_did_not_set_has_no_name(self):
        self.assertIsNone(protocol.colour_name(struct.pack("<HH", 0x1234, 0x5678)))
        self.assertIsNone(protocol.colour_name(b"\x01\x02"))


class ChargeStateTest(unittest.TestCase):
    def test_the_bits(self):
        self.assertEqual(protocol.charge_state(b"\x00\x20"), "charging")
        self.assertEqual(protocol.charge_state(b"\x00\x10"), "charged")
        self.assertEqual(protocol.charge_state(b"\x00\x00"), "not_charging")

    def test_a_truncated_read_says_nothing(self):
        self.assertIsNone(protocol.charge_state(b"\x00"))


def glow(**kw):
    settings = dict(
        goal_ml=2000,
        wake_s=protocol.seconds_since_midnight(7, 0),
        sleep_s=protocol.seconds_since_midnight(22, 0),
        frequency_min=60,
    )
    settings.update(kw)
    return protocol.GlowSettings(**settings)


class ScheduleTest(unittest.TestCase):
    NOW = 8 * 3600

    def test_a_waking_day_fills_every_slot_it_can(self):
        self.assertEqual(protocol.reminder_slot_count(glow()), protocol.SCHEDULE_SLOTS)
        self.assertEqual(protocol.reminder_slot_count(glow(frequency_min=180)), 5)

    def test_reminders_turned_off_fill_no_slots(self):
        self.assertEqual(protocol.reminder_slot_count(glow(frequency_min=0)), 0)

    def test_there_are_always_twelve_rows(self):
        for freq in (0, 60, 180, 720):
            with self.subTest(freq):
                rows = protocol.schedule_rows(glow(frequency_min=freq), None, 621, self.NOW)
                self.assertEqual(len(rows), protocol.SCHEDULE_SLOTS)
                for row in rows:
                    self.assertEqual(len(row), protocol.SCHEDULE_ROW_LENGTH)

    def test_the_first_row_is_an_hour_after_waking(self):
        rows = protocol.schedule_rows(glow(), None, 621, self.NOW)
        slot, _, low, high, second = struct.unpack("<BBBBI", rows[0])
        self.assertEqual(slot, 0)
        self.assertEqual(second, 8 * 3600, "07:00 plus one hour")
        # A thirteenth of a 2000 mL goal is 24.8% of a 621 mL bottle.
        self.assertEqual((high, low), (0, 24))

    def test_unused_rows_are_blank_past_the_slot_number(self):
        rows = protocol.schedule_rows(glow(frequency_min=180), None, 621, self.NOW)
        for slot, row in enumerate(rows[5:], start=5):
            with self.subTest(slot):
                self.assertEqual(row[2:], bytes(6), "no percent and no time")
                self.assertEqual(row[0], slot)

    def test_a_modern_row_carries_the_glow_style(self):
        row = protocol.schedule_row(0, 3600, 50, protocol.LIGHTS["high"], True, 7200)
        self.assertEqual(row[1], protocol.LIGHTS["high"])

    def test_an_older_row_carries_a_past_or_future_flag_instead(self):
        past = protocol.schedule_row(0, 3600, 50, protocol.LIGHTS["high"], False, 7200)
        future = protocol.schedule_row(0, 7200, 50, protocol.LIGHTS["high"], False, 3600)
        self.assertEqual((past[1], future[1]), (1, 0))

    def test_remind_even_when_on_track_maxes_the_threshold(self):
        row = protocol.schedule_row(0, 3600, 50, protocol.LIGHTS["high"], True, 7200, True)
        self.assertEqual(row[2:4], b"\xff\xff")

    def test_blank_rows_are_all_zeros_past_the_slot(self):
        rows = protocol.blank_schedule_rows()
        self.assertEqual(len(rows), protocol.SCHEDULE_SLOTS)
        for slot, row in enumerate(rows):
            with self.subTest(slot):
                self.assertEqual(row, bytes([slot, 0, 0, 0, 0, 0, 0, 0]))


class ReminderWritesTest(unittest.TestCase):
    NOW = 8 * 3600

    def test_the_whole_sequence_in_order(self):
        writes = protocol.reminder_writes(glow(), None, 621, 500, self.NOW)
        self.assertEqual(len(writes), 17, "4 commands, the clock, and twelve rows")
        targets = [t for t, _ in writes]
        self.assertEqual(
            targets[:4],
            [
                protocol.TARGET_COMMANDS,   # today's total
                protocol.TARGET_SCHEDULE,   # glow on goal
                protocol.TARGET_COMMANDS,   # the goal
                protocol.TARGET_SCHEDULE,   # the clock
            ],
        )
        self.assertEqual(targets[-1], protocol.TARGET_COMMANDS, "glow on sip, last")

    def test_nothing_is_ever_written_anywhere_else(self):
        every = (
            protocol.reminder_writes(glow(), None, 621, 500, self.NOW)
            + protocol.clear_schedule_writes()
        )
        self.assertEqual(
            {t for t, _ in every}, {protocol.TARGET_COMMANDS, protocol.TARGET_SCHEDULE}
        )

    def test_the_clock_is_left_alone_once_the_goal_is_met(self):
        # Goal reached with the goal glow on: the bottle is left to its own
        # strobe rather than being re-clocked into another reminder.
        writes = protocol.reminder_writes(glow(goal_ml=400), None, 621, 500, self.NOW)
        clock = protocol.clock_command(self.NOW)
        self.assertNotIn(clock, [payload for _, payload in writes])
        self.assertEqual(len(writes), 16)

    def test_the_clock_is_sent_while_the_goal_is_still_out_of_reach(self):
        writes = protocol.reminder_writes(glow(), None, 621, 500, self.NOW)
        self.assertIn(protocol.clock_command(self.NOW), [p for _, p in writes])

    def test_clearing_blanks_every_row_and_turns_both_glows_off(self):
        writes = protocol.clear_schedule_writes()
        self.assertEqual(len(writes), protocol.SCHEDULE_SLOTS + 2)
        payloads = [p for _, p in writes]
        self.assertEqual(payloads[: protocol.SCHEDULE_SLOTS], protocol.blank_schedule_rows())
        self.assertEqual(payloads[-2], protocol.goal_glow_command(False))
        self.assertEqual(payloads[-1], protocol.sip_glow_command(False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
