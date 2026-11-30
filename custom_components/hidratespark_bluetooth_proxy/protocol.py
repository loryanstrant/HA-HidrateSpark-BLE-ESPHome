"""The bottle's bytes, and nothing else.

Pure Python: no Home Assistant and no Bluetooth imports, so every field and every
command can be tested without a bottle. Characteristic UUIDs live in ``const.py``
so this module stays about the payloads.

The sip frame layout, the command bytes, the glow colours and the schedule row
shape are ported from `tech2urdoor/ha-hidrate-spark`_ (MIT), which worked them
out from a bottle and the Android app. Their write-up is in that repo's
``docs/protocol.md``. This is a re-implementation against the same facts, with
attribution; it carries no code from Hidrate.

.. _tech2urdoor/ha-hidrate-spark: https://github.com/tech2urdoor/ha-hidrate-spark
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from typing import Final

# --------------------------------------------------------------------------- #
# Sip frames
# --------------------------------------------------------------------------- #

SIP_FRAME_LENGTH: Final = 16
SIP_FRAME_FORMAT: Final = "<BxHiHHHH"

#: How far outside the bottle's own empty/full marks a live weight reading may
#: sit and still be believed, as a fraction of the span between them.
MARK_MARGIN: Final = 0.1


@dataclass(frozen=True)
class Packet:
    """One sip notification, decoded.

    ``low`` and ``high`` are the bottle's own calibrated empty and full sensor
    marks, sent with every record. ``start`` and ``stop`` are the sensor level
    before and after the drink. The amount is the difference between the two
    shares of that span — which is why a frame whose levels fall outside the
    marks works out to nothing instead of to a phantom drink.
    """

    remaining: int
    complete: bool = False
    unused: int = 0
    seconds_ago: int = 0
    low: int = 0
    high: int = 0
    start: int = 0
    stop: int = 0
    data: bytes = field(default=b"", compare=False, repr=False)

    @property
    def raw_key(self) -> tuple[int, int, int, int]:
        """What makes two records the same record."""
        return (self.low, self.high, self.start, self.stop)


def parse_packet(data: bytes) -> Packet:
    """Decode a sip notification.

    A frame shorter than 16 bytes carries only the count still waiting on the
    bottle; anything longer (firmware 90.11 sends 20) has trailing padding.
    """
    data = bytes(data)
    if len(data) < SIP_FRAME_LENGTH:
        return Packet(remaining=data[0] if data else 0)
    remaining, unused, seconds_ago, low, high, start, stop = struct.unpack_from(
        SIP_FRAME_FORMAT, data
    )
    return Packet(remaining, True, unused, seconds_ago, low, high, start, stop, data)


def level_share(level: int, low: int, high: int) -> float:
    """Where a sensor level sits between the empty and full marks, 0.0 to 1.0."""
    span = max(0, high - min(high, low))
    if span == 0:
        return 0.0
    return max(0.0, min(1.0, (level - min(level, low)) / span))


def amount_ml(packet: Packet, size_ml: float) -> float:
    """How much was drunk, in millilitres. Negative means the level rose."""
    start = level_share(packet.start, packet.low, packet.high)
    stop = level_share(packet.stop, packet.low, packet.high)
    amount = (start - stop) * size_ml
    return 0.0 if math.isnan(amount) else amount


def fill_ml(packet: Packet, size_ml: float) -> float:
    """How much water the bottle was left holding after this sip."""
    return level_share(packet.stop, packet.low, packet.high) * size_ml


def is_empty_record(packet: Packet, size_ml: float) -> bool:
    """A record the bottle sends when it has nothing to hand over."""
    return amount_ml(packet, size_ml) == 0 and packet.unused == 0 and packet.seconds_ago == 0


def marks_usable(packet: Packet) -> bool:
    """Whether this frame's empty/full marks can be trusted as a scale."""
    return packet.complete and packet.high > packet.low >= 0


def marked_share(reading: int | None, empty: int | None, full: int | None) -> float | None:
    """How full the bottle is from a live weight reading and the bottle's marks.

    Returns ``None`` when the reading is too far outside the marks to believe —
    on the charger, tilted, or mid-pour.
    """
    if reading is None or empty is None or full is None or full <= empty:
        return None
    span = full - empty
    if not empty - span * MARK_MARGIN <= reading <= full + span * MARK_MARGIN:
        return None
    return max(0.0, min(1.0, (reading - empty) / span))


def weight_reading(data: bytes) -> int | None:
    """The live weight value: the first two bytes, big-endian."""
    data = bytes(data)
    return int.from_bytes(data[:2], "big") if len(data) >= 2 else None


# --------------------------------------------------------------------------- #
# Firmware
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Firmware:
    """The firmware version string, which decides most of the details below."""

    major: int
    minor: int
    raw: str

    @classmethod
    def parse(cls, value: bytes | bytearray | str) -> Firmware:
        if isinstance(value, (bytes, bytearray)):
            raw = bytes(value).split(b"\0", 1)[0].decode("ascii", "replace").strip()
        else:
            raw = value.split("\0", 1)[0].strip()
        parts = raw.split(".")
        try:
            return cls(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0, raw)
        except (ValueError, IndexError) as err:
            raise ValueError(f"Unreadable firmware version {raw!r}") from err

    @property
    def is_telink(self) -> bool:
        return 100 <= self.major < 111

    @property
    def is_nordic(self) -> bool:
        return 80 <= self.major < 100

    @property
    def is_steel(self) -> bool:
        return 50 <= self.major < 60

    @property
    def acknowledges_each_sip(self) -> bool:
        """Bottles that wait for 0x33 before sending the next record."""
        return self.is_telink or self.major < 30

    @property
    def can_set_colour(self) -> bool:
        """Steel bottles keep the colour in SETTINGS, Nordic ones in GLOW_COLOUR."""
        return self.is_steel or self.is_nordic

    @property
    def calibrates(self) -> bool:
        return self.major >= 8

    @property
    def modern_schedule(self) -> bool:
        """Whether a schedule row's second byte is the glow style or a flag."""
        return self.is_nordic or self.is_telink or self.minor > 7


def history_command(firmware: Firmware | None) -> bytes:
    """The one byte that asks the bottle for its stored sips."""
    if firmware is None:
        return b"\x57"
    old = firmware.major < 30 and not (firmware.major == 7 and firmware.minor >= 24)
    return b"\x55" if firmware.is_telink or old else b"\x57"


def acknowledge_command() -> bytes:
    """Sent after each saved sip on the firmwares that wait for it."""
    return b"\x33"


# --------------------------------------------------------------------------- #
# Charge state
# --------------------------------------------------------------------------- #

CHARGING_BIT: Final = 0x20
CHARGED_BIT: Final = 0x10


def charge_state(data: bytes) -> str | None:
    """"charging", "charged" or "not_charging" from the COMMANDS read."""
    data = bytes(data)
    if len(data) < 2:
        return None
    if data[1] & CHARGING_BIT:
        return "charging"
    if data[1] & CHARGED_BIT:
        return "charged"
    return "not_charging"


# --------------------------------------------------------------------------- #
# Glow
# --------------------------------------------------------------------------- #

#: Glow styles, by the byte written to GLOW_NOW or into a schedule row.
LIGHTS: Final[dict[str, int]] = {
    "high": 0xB4,
    "medium": 0xB0,
    "low": 0xAC,
    "pulse": 0x00,
    "pulse_white": 0x01,
    "effect_pulse": 0x2C,
    "effect_spin": 0x30,
    "effect_flash": 0x34,
}

#: Each colour is a pair of 16-bit RGB565 values, written little-endian.
GLOW_COLOURS: Final[dict[str, tuple[int, int]]] = {
    "rainbow": (0x0001, 0x03BF),
    "blue": (0x077F, 0x03BF),
    "red": (0xFC08, 0xF800),
    "gold": (0xFE20, 0xFFA0),
    "lime": (0xB7EB, 0x2F8E),
    "aqua": (0x07FF, 0x07E1),
    "purple": (0x841F, 0xA81F),
    "white": (0xCE9B, 0xFFFF),
}

SETTINGS_LENGTH: Final = 6
GLOW_COLOUR_LENGTH: Final = 4


def find_command(light: int) -> bytes:
    """Make the bottle glow now, in the chosen style."""
    return bytes((light & 0xFF,))


def colour_settings(current: bytes, colour: str) -> bytes:
    """Steel bottles: the six SETTINGS bytes with the colour pair replaced.

    The first two bytes are the size the bottle believes it is, and are kept
    exactly as read.
    """
    current = bytes(current)
    if len(current) != SETTINGS_LENGTH:
        raise ValueError(f"SETTINGS is {len(current)} bytes, expected {SETTINGS_LENGTH}")
    return current[:2] + struct.pack("<HH", *GLOW_COLOURS[colour])


def glow_colour_bytes(current: bytes, colour: str) -> bytes:
    """Nordic bottles: the four GLOW_COLOUR bytes, which are only the colour."""
    current = bytes(current)
    if len(current) != GLOW_COLOUR_LENGTH:
        raise ValueError(f"GLOW_COLOUR is {len(current)} bytes, expected {GLOW_COLOUR_LENGTH}")
    return struct.pack("<HH", *GLOW_COLOURS[colour])


def colour_name(data: bytes) -> str | None:
    """Which named colour the bottle is holding, if it is one of ours."""
    data = bytes(data)
    pair = data[-4:] if len(data) in (SETTINGS_LENGTH, GLOW_COLOUR_LENGTH) else b""
    if len(pair) != 4:
        return None
    values = struct.unpack("<HH", pair)
    for name, colours in GLOW_COLOURS.items():
        if colours == values:
            return name
    return None


# --------------------------------------------------------------------------- #
# Calibration
# --------------------------------------------------------------------------- #


def calibrate_empty_command(firmware: Firmware | None) -> bytes:
    """Tell the bottle it is empty now. 0xA0 on the older families."""
    return b"\x40" if firmware is not None and firmware.major >= 50 else b"\xa0"


def calibrate_full_command() -> bytes:
    """Tell the bottle it is full now."""
    return b"\x41"


# --------------------------------------------------------------------------- #
# Reminders: totals, goal, clock and the twelve schedule rows
# --------------------------------------------------------------------------- #

GOAL_STROBE: Final = 61
SCHEDULE_SLOTS: Final = 12
SCHEDULE_ROW_LENGTH: Final = 8
SECONDS_IN_DAY: Final = 86400

#: Where a reminder write goes. ble.py maps these onto the characteristics.
TARGET_COMMANDS: Final = "commands"
TARGET_SCHEDULE: Final = "schedule"


def _two_bytes(value: int) -> bytes:
    """A 16-bit value, high byte first, as the commands want it."""
    value = max(0, int(value))
    return bytes(((value // 256) % 256, value % 256))


def day_total_command(total_ml: float, firmware: Firmware | None) -> bytes:
    """Today's total, in hundredths of a reference bottle."""
    bottle = 710 if firmware is not None and firmware.major <= 7 else 592
    return b"\x21" + _two_bytes(total_ml * 100 / bottle)


def goal_command(goal_ml: float, size_ml: float) -> bytes:
    """The daily goal, in hundredths of this bottle's size."""
    if size_ml <= 0:
        raise ValueError("bottle size must be positive")
    return b"\x22" + _two_bytes(goal_ml * 100 / size_ml)


def goal_glow_command(enabled: bool) -> bytes:
    """Glow when the goal is reached: on, with its strobe value, or off."""
    return bytes((0x93, GOAL_STROBE)) if enabled else b"\x92"


def sip_glow_command(enabled: bool) -> bytes:
    """Glow on each sip: on or off."""
    return b"\xb1" if enabled else b"\xb0"


def clock_command(seconds_since_midnight: int) -> bytes:
    """The bottle has no clock of its own; this is the only time it gets."""
    return b"\x77\x00\x00\x00" + struct.pack("<I", int(seconds_since_midnight) % SECONDS_IN_DAY)


def schedule_row(slot: int, second: int, percent: float, light: int, modern: bool, now_s: int,
                 always: bool = False) -> bytes:
    """One schedule row: when to glow, and how far behind pace counts.

    A blank row is all zeros past the slot number.
    """
    modulus = 255 if modern else 256
    low = int(percent % modulus) & 0xFF
    high = int((percent / 256) % modulus) & 0xFF
    if always:
        low = high = 0xFF
    if second == 0:
        low = high = 0
    second_field = (light & 0xFF) if modern else (1 if now_s > second else 0)
    return bytes((slot & 0xFF, second_field, low, high)) + struct.pack("<I", second)


def blank_schedule_rows() -> list[bytes]:
    """Twelve empty rows — what clears whatever the bottle was holding."""
    return [bytes((slot, 0, 0, 0, 0, 0, 0, 0)) for slot in range(SCHEDULE_SLOTS)]


@dataclass(frozen=True)
class GlowSettings:
    """Everything the reminder writes need, from the controls in Home Assistant."""

    goal_ml: float
    wake_s: int
    sleep_s: int
    frequency_min: int = 60
    light: int = LIGHTS["high"]
    always: bool = False
    on_sip: bool = False
    on_goal: bool = True


def reminder_slot_count(glow: GlowSettings) -> int:
    """How many of the twelve rows the waking day actually fills."""
    interval = glow.frequency_min * 60
    if interval <= 0:
        return 0
    count = ((glow.sleep_s - glow.wake_s) % SECONDS_IN_DAY) // interval
    return min(count, SCHEDULE_SLOTS)


def schedule_rows(
    glow: GlowSettings, firmware: Firmware | None, size_ml: float, now_s: int
) -> list[bytes]:
    """The twelve rows: reminders spread across the waking day, then blanks."""
    interval = glow.frequency_min * 60
    count = reminder_slot_count(glow)
    modern = firmware is None or firmware.modern_schedule
    rows: list[bytes] = []
    for slot in range(SCHEDULE_SLOTS):
        if slot < count and size_ml > 0:
            percent = glow.goal_ml * (slot + 1) / (count + 1) / size_ml * 100
            second = (glow.wake_s + (slot + 1) * interval) % SECONDS_IN_DAY
        else:
            percent = 0.0
            second = 0
        rows.append(
            schedule_row(slot, second, percent, glow.light, modern, now_s, glow.always)
        )
    return rows


def reminder_writes(
    glow: GlowSettings,
    firmware: Firmware | None,
    size_ml: float,
    total_ml: float,
    now_s: int,
) -> list[tuple[str, bytes]]:
    """Every write a reminder sync makes, in order, as (target, bytes).

    Targets are ``TARGET_COMMANDS`` and ``TARGET_SCHEDULE`` — never anything in
    ``NEVER_WRITE``.
    """
    writes: list[tuple[str, bytes]] = [
        (TARGET_COMMANDS, day_total_command(total_ml, firmware)),
        (TARGET_SCHEDULE, goal_glow_command(glow.on_goal)),
        (TARGET_COMMANDS, goal_command(glow.goal_ml, size_ml)),
    ]
    # Once the goal is met and the goal glow is on, the bottle is left to its own
    # strobe rather than being re-clocked into another reminder.
    if not glow.on_goal or total_ml <= glow.goal_ml:
        writes.append((TARGET_SCHEDULE, clock_command(now_s)))
    writes.extend((TARGET_SCHEDULE, row) for row in schedule_rows(glow, firmware, size_ml, now_s))
    writes.append((TARGET_COMMANDS, sip_glow_command(glow.on_sip)))
    return writes


def clear_schedule_writes() -> list[tuple[str, bytes]]:
    """The one-time wipe: blank every row, and turn both glows off."""
    writes: list[tuple[str, bytes]] = [(TARGET_SCHEDULE, row) for row in blank_schedule_rows()]
    writes.append((TARGET_SCHEDULE, goal_glow_command(False)))
    writes.append((TARGET_COMMANDS, sip_glow_command(False)))
    return writes


def seconds_since_midnight(hour: int, minute: int, second: int = 0) -> int:
    """A wall-clock time as the bottle wants it."""
    return (hour * 3600 + minute * 60 + second) % SECONDS_IN_DAY
