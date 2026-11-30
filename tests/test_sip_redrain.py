"""ble.py sip-notify decode and resilience.

Three things are held here:

* the inline re-drain is bounded, so a record the firmware never pops can't
  trap us in a write loop;
* a sip's amount is worked out from the bottle's own sensor levels measured
  against its own calibrated empty and full marks, which is about nine times
  finer than the whole-percent byte the old code used;
* a frame that cannot describe a real drink is rejected rather than counted.

The corpus replayed in RealFrameCorpusTest is the 13 frames actually logged by a
621 mL bottle between 2026-09-01 and 2026-09-03, one of which was corrupt and
was recorded as a 621 mL drink. Twelve must survive, each within one percent of
the bottle of the whole-percent figure the bottle itself reported — close enough
to prove the new maths measures the same water, fine enough to be worth having.
The thirteenth must contribute nothing.

Self-contained: stubs the HA + bleak surface ble.py imports and drives
_on_data_notify directly. Run: python3 tests/test_sip_redrain.py
"""

import asyncio
import importlib.util
import os
import struct
import sys
import time
import types
import unittest
from unittest.mock import AsyncMock


def _install_stubs():
    def mod(name):
        m = types.ModuleType(name)
        sys.modules[name] = m
        return m

    # Home Assistant surface (ble.py imports none directly, but const may be
    # pulled via the package; keep it minimal and safe).
    # bleak surface used only for type hints / establish_connection.
    bleak = mod("bleak")

    class BleakClient:  # stub
        ...

    bleak.BleakClient = BleakClient
    backends = mod("bleak.backends")
    device = mod("bleak.backends.device")

    class BLEDevice:  # stub
        ...

    device.BLEDevice = BLEDevice
    bleak.backends = backends
    backends.device = device

    brc = mod("bleak_retry_connector")

    class BleakClientWithServiceCache:  # stub
        ...

    async def establish_connection(*a, **k):  # stub
        raise RuntimeError("not used in unit tests")

    brc.BleakClientWithServiceCache = BleakClientWithServiceCache
    brc.establish_connection = establish_connection


def _load_ble():
    _install_stubs()
    base = os.path.join(
        os.path.dirname(__file__), "..", "custom_components", "hidratespark_bluetooth_proxy"
    )
    pkg = types.ModuleType("hsp")
    pkg.__path__ = [base]
    sys.modules["hsp"] = pkg

    def load(sub):
        spec = importlib.util.spec_from_file_location(f"hsp.{sub}", os.path.join(base, f"{sub}.py"))
        m = importlib.util.module_from_spec(spec)
        sys.modules[f"hsp.{sub}"] = m
        spec.loader.exec_module(m)
        return m

    load("const")
    return load("ble")


ble = _load_ble()
const = sys.modules["hsp.const"]
protocol = sys.modules["hsp.protocol"]
MAX = const.MAX_IDENTICAL_SIP_FRAMES


class FakeClient:
    """Counts re-drain writes and keeps the bytes; always reports connected."""

    def __init__(self):
        self.writes = 0
        self.is_connected = True
        self.payloads = []

    async def write_gatt_char(self, uuid=None, data=b"", response=True):
        self.writes += 1
        self.payloads.append(bytes(data))


def make_client(size_ml=946):
    c = ble.BottleClient(
        "AA:BB:CC:DD:EE:FF",
        "bottle",
        size_ml=size_ml,
        on_sip=AsyncMock(),
        on_battery=AsyncMock(),
        on_status=AsyncMock(),
        on_refill=AsyncMock(),
        on_weight=AsyncMock(),
        ble_device_provider=lambda: None,
        anchor_exists=lambda: False,
    )
    c._connected = True
    c._client = FakeClient()
    c._data_char = "data-char-uuid"
    return c


class ReDrainBoundTest(unittest.TestCase):
    def test_redrain_stops_after_max_identical_frames(self):
        c = make_client()
        frame = bytearray([1, 0])  # remaining=1, short (no sip parsed)

        async def go():
            for _ in range(MAX + 3):
                await c._on_data_notify(None, frame)

        asyncio.run(go())
        self.assertEqual(
            c._client.writes, MAX,
            f"re-drain must stop after {MAX} identical frames, got {c._client.writes}",
        )
        self.assertEqual(c._on_sip.await_count, 0, "short frames must not emit sips")


# A real bottle's own calibrated marks (defined below the corpus helpers too,
# but needed here for the re-send tests).
_LOW, _HIGH = 34677, 35626


class AcknowledgeTest(unittest.TestCase):
    """Telink and pre-30 bottles hold the record until 0x33 arrives.

    Without it they re-send the same sip forever and never hand over the ones
    queued behind it — every later sip lost, permanently.
    """

    def _send_one(self, firmware):
        c = make_client()
        if firmware is not None:
            c._firmware = protocol.Firmware.parse(firmware)
        asyncio.run(c._on_data_notify(None, frame(25, 25)))
        return c._client.payloads

    def test_a_telink_bottle_is_acknowledged_before_the_next_request(self):
        self.assertEqual(self._send_one("104.0"), [b"\x33", b"\x55"])

    def test_an_old_firmware_is_acknowledged_too(self):
        self.assertEqual(self._send_one("7.0"), [b"\x33", b"\x55"])

    def test_a_nordic_bottle_is_not_sent_a_byte_it_never_waits_for(self):
        self.assertEqual(self._send_one("80.18"), [b"\x57"])

    def test_an_unreadable_firmware_is_not_acknowledged(self):
        self.assertEqual(self._send_one(None), [const.DRAIN_BYTE])

    def test_the_short_pending_announcement_is_never_acknowledged(self):
        # It delivers no record. Telling a bottle that waits for the byte that
        # a record is safely stored, when it has not sent one, is how a sip
        # gets dropped off its queue and lost for good.
        c = make_client()
        c._firmware = protocol.Firmware.parse("104.0")
        asyncio.run(c._on_data_notify(None, bytearray([1, 0])))
        self.assertEqual(
            c._client.payloads, [b"\x55"], "only the request for the record"
        )


class ReSentRecordTest(unittest.TestCase):
    """A record the bottle never pops comes back with a larger "seconds ago".

    Its bytes therefore differ every time, so the loop guard counts repeats on
    the record's own identity — its marks and the levels either side of the
    drink — rather than on the raw frame.
    """

    def _resend(self, times):
        c = make_client(size_ml=BOTTLE_ML)
        frames = [
            frame(25, 25, start=_HIGH, stop=level(0.75), seconds_ago=4 + 30 * i)
            for i in range(times)
        ]
        drive(c, frames)
        return c

    def test_the_same_record_resent_is_recognised_as_a_repeat(self):
        c = self._resend(MAX + 3)
        self.assertEqual(
            c._client.writes, MAX,
            "the re-drain must stop once the bottle stops advancing its queue",
        )

    def test_different_records_never_look_like_a_repeat(self):
        c = make_client(size_ml=BOTTLE_ML)
        frames = [
            frame(10, 10 * i, start=level(1 - 0.1 * i), stop=level(0.9 - 0.1 * i))
            for i in range(1, MAX + 3)
        ]
        drive(c, frames)
        self.assertEqual(
            c._client.writes, len(frames),
            "every genuinely new record must still be asked after",
        )

    def test_a_firmware_that_sends_no_marks_is_not_read_as_one_record(self):
        # Those frames all carry (0, 0, 0, 0), so keying the repeat count on
        # the record identity would read five different sips as one record
        # repeating and stop draining the queue permanently. They fall back to
        # the raw bytes, which differ because the age does.
        c = make_client()
        frames = [
            frame(10, 10 * i, low=0, high=0, start=0, stop=0, seconds_ago=4 + 30 * i)
            for i in range(1, MAX + 3)
        ]
        drive(c, frames)
        self.assertEqual(
            c._client.writes, len(frames),
            "a bottle that sends no marks must still have its queue drained",
        )


# A real bottle's own calibrated marks, from every frame in the corpus: 949 raw
# sensor units span the whole bottle, which is why the levels resolve about nine
# times finer than the whole-percent byte.
LOW, HIGH = 34677, 35626
SPAN = HIGH - LOW


def level(share):
    """The sensor level at a given fraction of the bottle."""
    return int(round(LOW + share * SPAN))


def frame(
    pct,
    total_pct,
    *,
    start=None,
    stop=None,
    low=LOW,
    high=HIGH,
    seconds_ago=4,
    remaining=1,
    pad=4,
):
    """Build a sip frame: 16 bytes, plus firmware 90.11's 4 bytes of padding.

    By default the bottle goes from full to `pct` percent emptier, so a test
    that only cares about the size of the drink can just name a percentage.
    Byte 1 is set separately because the frame format treats it as padding —
    some firmwares put a whole percent there and others leave it unused.
    """
    if start is None:
        start = high
    if stop is None:
        stop = level(1 - pct / 100)
    body = bytearray(
        struct.pack(
            protocol.SIP_FRAME_FORMAT, remaining, total_pct, seconds_ago, low, high, start, stop
        )
    )
    body[1] = pct & 0xFF
    return body + bytearray(pad)


def drive(client, frames):
    """Feed frames in order; return the volumes emitted as genuine sips.

    Rejected frames are still handed to the sip callback, flagged, so they can
    reach the dedup window — they just aren't counted. `emitted_rejected` picks
    those out instead.
    """

    async def go():
        for f in frames:
            await client._on_data_notify(None, f)

    asyncio.run(go())
    return [c.args[1] for c in client._on_sip.await_args_list if not c.args[3]]


def emitted_rejected(client):
    return [c.args[1] for c in client._on_sip.await_args_list if c.args[3]]


# The real corpus, oldest first: (raw hex, expected volume in mL, or None if the
# frame must contribute nothing). The volumes come from each frame's own levels
# and marks; the bottle's coarser whole-percent figure is in the comment beside
# each one, and RealFrameCorpusTest holds every pair to within 6.21 mL — one
# percent of this 621 mL bottle, which is all the resolution byte 1 ever had.
CORPUS = [
    ("0119ea000400000075872a8bd789e78800000000", 157.05),  # bottle said 155.25
    ("011903010800000075872a8be788f28700000000", 160.32),  # 155.25
    ("01090c010100000075872a8bf2879b8700000000", 56.93),   # 55.89
    ("010d0d000400000075872a8bda8a5a8a00000000", 83.76),    # 80.73
    ("010916000400000075872a8b5a8a018a00000000", 58.24),    # 55.89
    ("012f45000400000075872a8b018a428800000000", 292.50),   # 291.87
    ("01094e000400000075872a8b7d891f8900000000", 61.51),    # 55.89
    ("011361000100000075872a8b1f896a8800000000", 118.44),   # 117.99
    ("010465000400000075872a8b6a88408800000000", 27.48),    # 24.84
    ("010e73000100000075872a8b4088b38700000000", 92.27),    # 86.94
    ("010679000400000075872a8bb387568700000000", 40.57),    # 37.26
    # 2026-09-03 00:57 — the corrupt one. Byte 1 carries 0x64, claiming a
    # 621 mL drink, while the frame's own levels (34646 -> 34615) are both
    # below its own empty mark of 34677: there was no water to drink.
    ("016464000400000075872a8b5687378700000000", None),
    ("0120f1000400000075872a8bd08a9d8900000000", 200.89),   # 198.72
]

BAD_FRAME_HEX = "016464000400000075872a8b5687378700000000"
BOTTLE_ML = 621
ONE_PERCENT_ML = BOTTLE_ML / 100


class RealFrameCorpusTest(unittest.TestCase):
    def test_corpus_replays_with_only_the_corrupt_frame_dropped(self):
        c = make_client(size_ml=BOTTLE_ML)
        emitted = drive(c, [bytearray.fromhex(h) for h, _ in CORPUS])
        expected = [v for _, v in CORPUS if v is not None]
        self.assertEqual(
            len(emitted), len(expected),
            "every genuine frame must survive, and only the corrupt one may be "
            "dropped",
        )
        for got, want in zip(emitted, expected):
            self.assertAlmostEqual(got, want, places=2)

    def test_every_amount_agrees_with_the_bottles_own_coarse_figure(self):
        """The finer maths must refine the bottle's own figure, not contradict it.

        If a decoded amount drifted further from byte 1 than byte 1's own
        quantisation, it would be measuring something other than water.
        """
        for hex_frame, expected in CORPUS:
            if expected is None:
                continue
            with self.subTest(hex_frame):
                coarse = bytes.fromhex(hex_frame)[1] / 100 * BOTTLE_ML
                self.assertLess(abs(expected - coarse), ONE_PERCENT_ML)

    def test_amounts_are_finer_than_a_whole_percent(self):
        # The whole point: 157.05 mL where the bottle could only say 155.25.
        c = make_client(size_ml=BOTTLE_ML)
        emitted = drive(c, [bytearray.fromhex(CORPUS[0][0])])
        self.assertAlmostEqual(emitted[0], 157.05, places=2)
        self.assertNotAlmostEqual(emitted[0], 155.25, places=2)

    def test_the_621ml_regression_frame_contributes_nothing(self):
        c = make_client(size_ml=BOTTLE_ML)
        self.assertEqual(drive(c, [bytearray.fromhex(BAD_FRAME_HEX)]), [])

    def test_the_corrupt_frame_is_not_a_sip_at_all_now(self):
        """It self-rejects on its own levels, before any guard is consulted.

        The old decode had to catch this frame with a plausibility rule. Under
        the level maths it works out to no water, so it never reaches the sip
        handler — and nothing can replay it as a drink later, because every
        replay decodes to nothing as well.
        """
        c = make_client(size_ml=BOTTLE_ML)
        drive(c, [bytearray.fromhex(BAD_FRAME_HEX)] * 3)
        self.assertEqual(c._on_sip.await_count, 0)


class PercentFallbackTest(unittest.TestCase):
    """A frame with no usable marks falls back to the whole-percent byte.

    Not every firmware family has been seen to send its marks. Without this,
    such a bottle would silently stop counting sips altogether; with it, it
    counts them at the old coarse resolution.
    """

    def test_no_marks_means_the_percent_byte_is_used(self):
        c = make_client()
        f = frame(25, 25, low=0, high=0, start=0, stop=0)
        self.assertAlmostEqual(drive(c, [f])[0], 236.5, places=2)

    def test_marks_that_are_the_wrong_way_round_are_not_trusted(self):
        c = make_client()
        f = frame(25, 25, low=HIGH, high=LOW, start=LOW, stop=LOW)
        self.assertAlmostEqual(drive(c, [f])[0], 236.5, places=2)


class PctGuardTest(unittest.TestCase):
    def test_full_bottle_in_one_sip_is_rejected(self):
        self.assertEqual(drive(make_client(), [frame(pct=100, total_pct=100)]), [])

    def test_large_but_possible_sip_is_accepted(self):
        emitted = drive(make_client(), [frame(pct=99, total_pct=99)])
        self.assertAlmostEqual(emitted[0], 937.03, places=2)


class MonotonicTotalTest(unittest.TestCase):
    def test_backwards_total_is_rejected(self):
        c = make_client()
        emitted = drive(c, [frame(pct=10, total_pct=200), frame(pct=10, total_pct=50)])
        self.assertEqual(len(emitted), 1, "a total that drops must be rejected")
        self.assertAlmostEqual(emitted[0], 94.70, places=2)

    def test_rejected_frame_still_reaches_the_dedup_window(self):
        # A rejected frame is handed over flagged, not dropped on the floor: the
        # dedup window is what stops the next drain replaying it as a drink.
        c = make_client()
        drive(c, [frame(pct=10, total_pct=200), frame(pct=10, total_pct=50)])
        self.assertEqual(len(emitted_rejected(c)), 1)

    def test_daily_reset_is_accepted(self):
        c = make_client()
        # After a reset the first record carries total == pct.
        emitted = drive(c, [frame(pct=47, total_pct=268), frame(pct=47, total_pct=47)])
        self.assertEqual(len(emitted), 2)
        for got in emitted:
            self.assertAlmostEqual(got, 444.59, places=2)

    def test_anchor_is_reset_after_a_rejection(self):
        c = make_client()
        # Without re-anchoring, the stale 200 would reject every later frame
        # for the rest of the day.
        emitted = drive(
            c,
            [
                frame(pct=10, total_pct=200),
                frame(pct=10, total_pct=50),  # rejected
                frame(pct=10, total_pct=60),  # must recover
            ],
        )
        self.assertEqual(len(emitted), 2)


class MarkProximityTest(unittest.TestCase):
    """A level far outside the frame's own marks is a corrupt byte, not water."""

    def test_level_far_outside_the_marks_is_rejected(self):
        c = make_client(size_ml=BOTTLE_ML)
        f = frame(50, 50, start=HIGH + SPAN, stop=level(0.5))
        self.assertEqual(drive(c, [f]), [])
        self.assertEqual(len(emitted_rejected(c)), 1)

    def test_a_level_slightly_outside_the_marks_is_still_believed(self):
        # The bottle drifts, and genuine logged frames sit ~3% outside their own
        # marks, so the allowance is MARK_MARGIN of the span.
        slack = int(SPAN * protocol.MARK_MARGIN / 2)
        for label, start, stop in (
            ("above full", HIGH + slack, level(0.5)),
            ("below empty", level(0.5), LOW - slack),
        ):
            with self.subTest(label):
                c = make_client()
                self.assertEqual(
                    len(drive(c, [frame(50, 50, start=start, stop=stop)])), 1,
                    "a little drift must not throw away a real drink",
                )

    def test_the_check_is_skipped_when_the_marks_are_unusable(self):
        c = make_client()
        f = frame(50, 50, low=0, high=0, start=60000, stop=1)
        self.assertEqual(len(drive(c, [f])), 1, "unusable marks must never reject a frame")


class DecodeTest(unittest.TestCase):
    def test_running_total_is_little_endian(self):
        c = make_client()
        asyncio.run(c._on_data_notify(None, bytearray.fromhex(CORPUS[3][0])))
        self.assertEqual(c._on_sip.await_args.args[2], 13, "0x000d LE, not 0x0d00 BE")

    def test_sip_is_backdated_by_the_bottles_own_seconds_ago(self):
        """Bytes 4-8 are a little-endian i32 of seconds since the sip.

        The old code read bytes 5-9 big-endian, which always came out as 117 —
        the 0x75 of the empty mark at byte 8 — so every sip was backdated by a
        fixed 1 min 57 s. That is the "last sip trails by about two minutes"
        users reported. This corpus frame says the drink was 4 seconds ago.
        """
        c = make_client(size_ml=BOTTLE_ML)
        before = time.time()
        asyncio.run(c._on_data_notify(None, bytearray.fromhex(CORPUS[0][0])))
        ts = c._on_sip.await_args.args[0]
        self.assertGreaterEqual(ts, before - 4)
        self.assertLessEqual(ts, time.time() - 4)

    def test_an_absurd_age_is_treated_as_just_now(self):
        for label, seconds_ago in (("negative", -5), ("a year", 365 * 24 * 3600)):
            with self.subTest(label):
                c = make_client()
                before = time.time()
                asyncio.run(
                    c._on_data_notify(None, frame(25, 25, seconds_ago=seconds_ago))
                )
                ts = c._on_sip.await_args.args[0]
                self.assertGreaterEqual(ts, before)
                self.assertLessEqual(ts, time.time())


if __name__ == "__main__":
    unittest.main(verbosity=2)
