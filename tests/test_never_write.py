"""The four characteristics we must never write to, held by a test.

Writing the bottle's capacity or its running total corrupts the figures it
reports; writing either firmware-update channel can brick it. v0.4.0 is the
first release that writes to the bottle at all, so this file pins the boundary:
every write goes through ``BottleClient._write``, which refuses those four, and
no control on any platform reaches them.

Run: python3 tests/test_never_write.py
"""

import asyncio
import sys
import unittest
from unittest import mock
from unittest.mock import AsyncMock

import ha_full_stub as stub

stub.load_package()
ble = sys.modules["hsp.ble"]
const = sys.modules["hsp.const"]
protocol = sys.modules["hsp.protocol"]


class FakeServices:
    def __init__(self, uuids):
        self._uuids = {u.lower() for u in uuids}

    def get_characteristic(self, uuid):
        return object() if uuid.lower() in self._uuids else None

    def __iter__(self):
        return iter([])


class FakeGatt:
    """Exposes every characteristic, so nothing is skipped for being absent."""

    def __init__(self, reads=None):
        self.services = FakeServices(EVERY_CHAR)
        self.reads = reads or {}
        self.is_connected = True
        self.writes = []

    async def read_gatt_char(self, uuid):
        if uuid not in self.reads:
            raise RuntimeError("not readable")
        return bytearray(self.reads[uuid])

    async def write_gatt_char(self, uuid, data, response=True):
        self.writes.append((uuid, bytes(data)))
        # A colour write is read back to verify, so the fake remembers it.
        self.reads[uuid] = bytes(data)


EVERY_CHAR = [
    const.CHAR_USER_DATA, const.CHAR_SET_POINT, const.CHAR_DEBUG, const.CHAR_WEIGHT,
    const.CHAR_BATTERY_LEVEL, const.CHAR_DATA_POINT, const.CHAR_GLOW_NOW,
    const.CHAR_GLOW_COLOUR, const.CHAR_SETTINGS, const.CHAR_CAPACITY,
    const.CHAR_RUNNING_TOTAL, const.CHAR_FIRMWARE_UPDATE, const.CHAR_FIRMWARE_UPDATE_SMP,
]


def make_client(firmware="80.18"):
    c = ble.BottleClient(
        "AA:BB:CC:DD:EE:FF",
        "h2o00003158",
        size_ml=621,
        on_sip=AsyncMock(),
        on_battery=AsyncMock(),
        on_status=AsyncMock(),
        on_refill=AsyncMock(),
        on_weight=AsyncMock(),
        ble_device_provider=lambda: None,
        anchor_exists=lambda: False,
    )
    c._connected = True
    if firmware is not None:
        c._firmware = protocol.Firmware.parse(firmware)
    return c


def glow():
    return protocol.GlowSettings(
        goal_ml=2000,
        wake_s=protocol.seconds_since_midnight(7, 0),
        sleep_s=protocol.seconds_since_midnight(22, 0),
        frequency_min=60,
    )


class TheListItselfTest(unittest.TestCase):
    def test_it_is_exactly_the_four_dangerous_characteristics(self):
        self.assertEqual(
            const.NEVER_WRITE,
            frozenset(
                {
                    const.CHAR_CAPACITY,
                    const.CHAR_RUNNING_TOTAL,
                    const.CHAR_FIRMWARE_UPDATE,
                    const.CHAR_FIRMWARE_UPDATE_SMP,
                }
            ),
        )

    def test_no_write_target_is_on_the_list(self):
        for target, uuid in ble._WRITE_TARGETS.items():
            with self.subTest(target):
                self.assertNotIn(uuid, const.NEVER_WRITE)


class WriteGuardTest(unittest.TestCase):
    def test_every_forbidden_characteristic_is_refused(self):
        for uuid in sorted(const.NEVER_WRITE):
            with self.subTest(uuid=uuid):
                c, g = make_client(), FakeGatt()
                c._client = g
                with self.assertRaises(ValueError):
                    asyncio.run(c._write(uuid, b"\x01"))
                self.assertEqual(g.writes, [], "nothing reached the bottle")

    def test_it_is_refused_before_the_connection_is_even_checked(self):
        # No client at all: the refusal must still be the ValueError, so the
        # guard cannot be bypassed by writing while disconnected.
        c = make_client()
        with self.assertRaises(ValueError):
            asyncio.run(c._write(const.CHAR_CAPACITY, b"\x01"))

    def test_an_allowed_characteristic_goes_through(self):
        c, g = make_client(), FakeGatt()
        c._client = g
        asyncio.run(c._write(const.CHAR_DEBUG, b"\x33"))
        self.assertEqual(g.writes, [(const.CHAR_DEBUG, b"\x33")])

    def test_writing_while_disconnected_raises_rather_than_queueing(self):
        c, g = make_client(), FakeGatt()
        g.is_connected = False
        c._client = g
        with self.assertRaises(RuntimeError):
            asyncio.run(c._write(const.CHAR_DEBUG, b"\x33"))


class DrainGuardTest(unittest.TestCase):
    def test_a_drain_down_a_forbidden_characteristic_is_refused(self):
        # The data characteristic is chosen from the bottle's own GATT table, so
        # it is guarded separately from _write.
        c, g = make_client(), FakeGatt()
        c._client = g
        c._data_char = const.CHAR_RUNNING_TOTAL
        with self.assertRaises(ValueError):
            asyncio.run(c._drain(g))
        self.assertEqual(g.writes, [])

    def test_a_drain_down_the_normal_characteristic_is_the_history_byte(self):
        c, g = make_client(), FakeGatt()
        c._client = g
        c._data_char = const.CHAR_USER_DATA
        asyncio.run(c._drain(g))
        self.assertEqual(g.writes, [(const.CHAR_USER_DATA, b"\x57")])


class EveryControlTest(unittest.TestCase):
    """Drive every control there is and check where the bytes went."""

    def _drive_everything(self, client, gatt):
        async def go():
            await client.async_find(protocol.LIGHTS["high"])
            await client.async_calibrate_empty()
            await client.async_calibrate_full()
            await client.async_set_colour("white")
            await client.async_read_colour()
            await client.async_write_reminders(glow(), 500, 8 * 3600)
            await client.async_write_day_total(500)
            await client.async_clear_schedule()

        asyncio.run(go())
        return [uuid for uuid, _ in gatt.writes]

    def test_nothing_any_control_does_touches_a_forbidden_characteristic(self):
        c = make_client()
        g = FakeGatt(reads={const.CHAR_GLOW_COLOUR: bytes(4)})
        c._client = g
        written = set(self._drive_everything(c, g))
        self.assertTrue(written, "the controls did write something")
        self.assertEqual(written & const.NEVER_WRITE, set())

    def test_the_controls_only_use_the_four_characteristics_they_should(self):
        c = make_client()
        g = FakeGatt(reads={const.CHAR_GLOW_COLOUR: bytes(4)})
        c._client = g
        self.assertEqual(
            set(self._drive_everything(c, g)),
            {
                const.CHAR_GLOW_NOW,     # find
                const.CHAR_DEBUG,        # calibrate, totals, goal, sip glow
                const.CHAR_SET_POINT,    # the schedule rows, clock, goal glow
                const.CHAR_GLOW_COLOUR,  # the colour, on this firmware
            },
        )

    def test_a_steel_bottle_writes_its_colour_to_settings_not_elsewhere(self):
        c = make_client(firmware="55.2")
        g = FakeGatt(reads={const.CHAR_SETTINGS: bytes(6)})
        c._client = g
        asyncio.run(c.async_set_colour("white"))
        self.assertEqual([u for u, _ in g.writes], [const.CHAR_SETTINGS])

    def test_an_unknown_firmware_refuses_to_write_a_colour_at_all(self):
        c = make_client(firmware=None)
        g = FakeGatt(reads={const.CHAR_GLOW_COLOUR: bytes(4)})
        c._client = g
        with self.assertRaises(RuntimeError):
            asyncio.run(c.async_set_colour("white"))
        self.assertEqual(g.writes, [])

    def test_a_firmware_with_no_colour_support_refuses_too(self):
        c = make_client(firmware="104.0")
        g = FakeGatt(reads={const.CHAR_GLOW_COLOUR: bytes(4)})
        c._client = g
        with self.assertRaises(RuntimeError):
            asyncio.run(c.async_set_colour("white"))
        self.assertEqual(g.writes, [])

    def test_an_unknown_colour_name_is_refused(self):
        c = make_client()
        g = FakeGatt(reads={const.CHAR_GLOW_COLOUR: bytes(4)})
        c._client = g
        with self.assertRaises(ValueError):
            asyncio.run(c.async_set_colour("beige"))
        self.assertEqual(g.writes, [])

    def test_a_colour_that_does_not_stick_is_reported_not_assumed(self):
        c = make_client()
        g = FakeGatt(reads={const.CHAR_GLOW_COLOUR: bytes(4)})

        async def swallow(uuid, data, response=True):
            g.writes.append((uuid, bytes(data)))  # accepted, but not stored

        g.write_gatt_char = swallow
        c._client = g
        with self.assertRaises(RuntimeError):
            asyncio.run(c.async_set_colour("white"))

    def test_a_bottle_that_goes_quiet_mid_colour_gives_up(self):
        # Verifying the colour means reading it back. A bottle that takes the
        # write and then stops answering would leave that read pending with no
        # deadline, and the control would never come back at all.
        c = make_client()
        g = FakeGatt(reads={const.CHAR_GLOW_COLOUR: bytes(4)})
        reads = []

        async def go_quiet(uuid):
            reads.append(uuid)
            if len(reads) > 1:
                await asyncio.Event().wait()  # never answers
            return bytearray(g.reads[uuid])

        g.read_gatt_char = go_quiet
        c._client = g
        with mock.patch.object(ble, "GATT_READ_TIMEOUT_S", 0.01):
            with self.assertRaises(RuntimeError) as caught:
                asyncio.run(c.async_set_colour("white"))
        self.assertIn("stopped answering", str(caught.exception))

    def test_a_quiet_bottle_does_not_wedge_the_connection(self):
        # Reading the colour back runs on every connect, before the keepalive
        # and stale-session watchdogs start. An unbounded read there would hang
        # the session for good — the recovery that would rebuild it never runs.
        c = make_client()
        g = FakeGatt(reads={const.CHAR_GLOW_COLOUR: bytes(4)})

        async def never_answers(_uuid):
            await asyncio.Event().wait()

        g.read_gatt_char = never_answers
        c._client = g
        with mock.patch.object(ble, "GATT_READ_TIMEOUT_S", 0.01):
            self.assertIsNone(asyncio.run(c.async_read_colour()))

    def test_calibration_is_refused_on_a_firmware_that_never_had_it(self):
        # Calibration arrived at major 8. Below that the bytes mean something
        # else, so they are refused rather than sent hopefully.
        for action in ("async_calibrate_empty", "async_calibrate_full"):
            with self.subTest(action):
                c = make_client(firmware="7.24")
                g = FakeGatt()
                c._client = g
                with self.assertRaises(RuntimeError):
                    asyncio.run(getattr(c, action)())
                self.assertEqual(g.writes, [], "nothing reached the bottle")

    def test_calibration_is_attempted_when_the_firmware_is_unreadable(self):
        # Refusing here would lock out every bottle whose version string we
        # failed to parse, for a write that is harmless if ignored.
        c = make_client(firmware=None)
        g = FakeGatt()
        c._client = g
        asyncio.run(c.async_calibrate_empty())
        self.assertEqual(g.writes, [(const.CHAR_DEBUG, b"\xa0")])

    def test_a_write_to_a_characteristic_the_bottle_lacks_is_skipped(self):
        c = make_client()
        g = FakeGatt()
        g.services = FakeServices([const.CHAR_DEBUG])  # no SET_POINT
        c._client = g
        asyncio.run(c.async_clear_schedule())
        self.assertEqual(
            [u for u, _ in g.writes], [const.CHAR_DEBUG], "only the sip glow was sendable"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
