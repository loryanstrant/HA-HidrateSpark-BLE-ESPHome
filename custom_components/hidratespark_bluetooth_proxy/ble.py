"""BLE transport for HidrateSpark bottles.

Subscribes to sip notifications and asks the bottle for its stored records with
a single history byte, chosen by firmware family. Earlier releases replayed a
13-step handshake inherited from HydroSync, which turned out to be a schedule of
somebody else's drink reminders rather than anything the notify stream needed;
it is gone, and v0.4.0 clears it off the bottle once. See
``docs/decisions/0002-correct-the-sip-frame-decode.md``.

The bytes themselves live in :mod:`protocol`, which imports neither Home
Assistant nor bleak, so every field and command is testable without a bottle.

Connection establishment is delegated to bleak-retry-connector, which means the
same code path works for both local Bluetooth adapters and Home Assistant's
ESPHome Bluetooth proxy transport.

Bottle generations differ in which characteristics they expose (the PRO 2 is
the newest seen), so the data path is chosen from the GATT table the bottle
actually presents instead of assuming one layout, and a session that goes
silent is torn down and re-established rather than trusted.

Nothing here ever writes to a characteristic in ``NEVER_WRITE``: every write
goes through :meth:`BottleClient._write`, which refuses those four outright.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Optional

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from . import protocol
from .const import (
    CHAR_BATTERY_LEVEL,
    CHAR_CAP,
    CHAR_DATA_POINT,
    CHAR_DEBUG,
    CHAR_GLOW_COLOUR,
    CHAR_GLOW_NOW,
    CHAR_SET_POINT,
    CHAR_SETTINGS,
    CHAR_USER_DATA,
    CHAR_WEIGHT,
    DEVICE_INFO_CHARS,
    DRAIN_BYTE,
    GATT_READ_TIMEOUT_S,
    KEEPALIVE_INTERVAL_S,
    KEEPALIVE_MAX_FAILURES,
    MAX_IDENTICAL_SIP_FRAMES,
    MAX_SIP_PCT,
    NEVER_WRITE,
    REFILL_MIN_DELTA_RAW,
    REFILL_SETTLE_TIMEOUT_S,
    REFILL_STABLE_SAMPLES,
    RAW_STABLE_TOLERANCE,
    SESSION_STALE_S,
    WRITE_INTERVAL_S,
)

_LOGGER = logging.getLogger(__name__)

# A record older than this is not believable — the bottle has been seen
# reporting single-digit seconds, and anything past a week is a corrupt field.
_MAX_SECONDS_AGO = 7 * 24 * 3600

# Where a reminder write goes, mapped from protocol's transport-free labels.
_WRITE_TARGETS: dict[str, str] = {
    protocol.TARGET_COMMANDS: CHAR_DEBUG,
    protocol.TARGET_SCHEDULE: CHAR_SET_POINT,
}

# Callback signatures
SipCallback = Callable[[float, float, int, bool, int, int, int, int], Awaitable[None]]
"""await on_sip(timestamp_unix_s, volume_ml, total_reported_pct, rejected,
level_start, level_stop, mark_empty, mark_full).

``level_start``/``level_stop`` are the bottle's sensor readings either side of
the drink; ``mark_empty``/``mark_full`` are its own calibrated empty and full
marks, which is the scale those levels are measured against. All four are 0 on
a frame too short to carry them."""

DeviceInfoCallback = Callable[[dict[str, str]], Awaitable[None]]
"""await on_device_info({"model": ..., "sw_version": ..., ...})."""

BatteryCallback = Callable[[int], Awaitable[None]]
StatusCallback = Callable[[bool, Optional[str]], Awaitable[None]]
RefillCallback = Callable[[str, Optional[int]], Awaitable[None]]
"""await on_refill(source, weight_full_raw_anchor)."""

WeightCallback = Callable[[int, int], Awaitable[None]]
"""await on_weight(raw_u16, low_byte_when_upright)."""


def _services(client: BleakClient):
    """The client's GATT table, or None if it isn't available (yet)."""
    try:
        return client.services
    except Exception:  # noqa: BLE001 — bleak raises before discovery
        return None


class BottleClient:
    """Maintains a single persistent connection to a HidrateSpark bottle."""

    def __init__(
        self,
        address: str,
        name: str,
        *,
        size_ml: int,
        on_sip: SipCallback,
        on_battery: BatteryCallback,
        on_status: StatusCallback,
        on_refill: RefillCallback,
        on_weight: WeightCallback,
        ble_device_provider: Callable[[], Optional[BLEDevice]],
        anchor_exists: Callable[[], bool],
        on_device_info: Optional[DeviceInfoCallback] = None,
        on_ready: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        self.address = address.upper().strip()
        self.name = name
        self.size_ml = max(1, int(size_ml))
        self._on_sip = on_sip
        self._on_battery = on_battery
        self._on_status = on_status
        self._on_refill = on_refill
        self._on_weight = on_weight
        self._ble_device_provider = ble_device_provider
        self._anchor_exists = anchor_exists
        self._on_device_info = on_device_info
        self._on_ready = on_ready
        self._device_info_read = False
        # Parsed from CHAR_FIRMWARE_REV. Decides the history byte, which
        # calibrate-empty byte, where the glow colour lives, and the schedule
        # row shape. None until the first successful read.
        self._firmware: Optional[protocol.Firmware] = None
        # Monotonic time of the last notification of any kind, for the stale-
        # session watchdog in run().
        self._last_rx = time.monotonic()

        self._client: Optional[BleakClient] = None
        self._stop = asyncio.Event()
        self._connected = False
        self._handshake_path: Optional[str] = None
        self._data_char: Optional[str] = None

        # Inline re-drain loop guard: track the last record's identity and how
        # many times it has repeated, so we stop acking a record the firmware
        # never pops instead of spinning in a write loop.
        self._last_frame_id: Optional[str] = None
        self._frame_repeat = 0
        # Highest running-total-percent seen so far, for the monotonic guard in
        # _on_data_notify. In-memory only: it is a corruption tripwire, not an
        # accounting figure, so starting fresh after a restart is fine.
        self._last_total_pct: Optional[int] = None

        # Refill detection state (16-bit raw weight values)
        self._weight_stable_raw: Optional[int] = None
        self._weight_stable_streak = 0
        self._weight_last_raw: Optional[int] = None
        self._pre_open_weight_raw: Optional[int] = None
        self._cap_open = False
        self._refill_check_task: Optional[asyncio.Task] = None

        # Wake/force-sync events for the run loop
        self._wake = asyncio.Event()
        self._force_sync = asyncio.Event()

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def handshake_path(self) -> Optional[str]:
        return self._handshake_path

    @property
    def firmware(self) -> Optional[protocol.Firmware]:
        """The bottle's firmware, once it has been read."""
        return self._firmware

    def request_force_sync(self) -> None:
        self._force_sync.set()
        self._wake.set()

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._refill_check_task and not self._refill_check_task.done():
            self._refill_check_task.cancel()
        client = self._client
        if client is not None and client.is_connected:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001 — best-effort teardown
                pass

    # ------------------------------------------------------------------ run loop

    async def run(self) -> None:
        """Hold a persistent connection, reconnecting with exponential backoff."""
        backoff = 1.0
        while not self._stop.is_set():
            device = self._ble_device_provider()
            if device is None:
                await self._on_status(False, "device not in range")
                await self._sleep_or_wake(backoff)
                backoff = min(backoff * 2, 60.0)
                continue

            try:
                client = await establish_connection(
                    BleakClientWithServiceCache,
                    device,
                    self.name,
                    disconnected_callback=self._on_disconnected,
                    use_services_cache=True,
                    max_attempts=3,
                    # Re-resolve between attempts: a rotating-address bottle
                    # may have moved, or a better proxy may have heard it.
                    ble_device_callback=self._fresh_device_or(device),
                )
            except Exception as err:  # noqa: BLE001 — log & retry
                _LOGGER.warning("connect to %s failed: %s", self.address, err)
                await self._on_status(False, str(err))
                await self._sleep_or_wake(backoff)
                backoff = min(backoff * 2, 60.0)
                continue

            self._client = client
            self._connected = True
            backoff = 1.0
            _LOGGER.info("connected to %s", self.address)
            await self._on_status(True, None)

            try:
                await self._after_connect(client)
                await self._on_status(True, None)
                await self._hold_session(client)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception("BLE session error: %s", err)
                await self._on_status(False, str(err))
            finally:
                self._connected = False
                self._client = None
                try:
                    if client.is_connected:
                        await client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                await self._on_status(False, None)

    def _fresh_device_or(self, fallback: BLEDevice) -> Callable[[], BLEDevice]:
        def _resolve() -> BLEDevice:
            return self._ble_device_provider() or fallback

        return _resolve

    async def _hold_session(self, client: BleakClient) -> None:
        """Service a live session until it drops, goes quiet, or we stop.

        A plain `is_connected` check is not enough: the PRO 2 has been seen to
        stop answering while the link still reports connected (issue #10), and
        older bottles occasionally stop notifying until their reset button is
        pressed. A periodic drain doubles as a liveness probe, and a session
        that has been silent for SESSION_STALE_S is rebuilt from scratch.
        """
        self._last_rx = time.monotonic()
        next_keepalive = time.monotonic() + KEEPALIVE_INTERVAL_S
        failures = 0
        while client.is_connected and not self._stop.is_set():
            now = time.monotonic()
            forced = self._force_sync.is_set()
            if forced or now >= next_keepalive:
                self._force_sync.clear()
                next_keepalive = now + KEEPALIVE_INTERVAL_S
                try:
                    await self._drain(client)
                    failures = 0
                except Exception as err:  # noqa: BLE001
                    failures += 1
                    _LOGGER.warning(
                        "%s drain failed (%d/%d): %s",
                        "forced" if forced else "keepalive",
                        failures, KEEPALIVE_MAX_FAILURES, err,
                    )
                    if failures >= KEEPALIVE_MAX_FAILURES:
                        _LOGGER.info("bottle stopped answering; reconnecting")
                        return
            if now - self._last_rx >= SESSION_STALE_S:
                _LOGGER.info(
                    "no data from bottle for %d min; reconnecting to re-handshake",
                    SESSION_STALE_S // 60,
                )
                return
            await self._sleep_or_wake(5.0)

    def _on_disconnected(self, _client: BleakClient) -> None:
        self._connected = False
        self._wake.set()

    async def _sleep_or_wake(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
        finally:
            self._wake.clear()

    # ------------------------------------------------------------ post-connect

    async def _after_connect(self, client: BleakClient) -> None:
        # Reset per-connection state so a previous connection's choices don't
        # leak in if the firmware behaviour changed (or the previous attempt
        # half-succeeded).
        self._handshake_path = None
        self._data_char = None
        self._device_info_read = False
        # Battery: read once, then subscribe for change notifications.
        try:
            data = await self._read_bounded(
                client, CHAR_BATTERY_LEVEL, "reading the battery level"
            )
            if data:
                pct = data[0]
                _LOGGER.debug("battery: %d%%", pct)
                await self._on_battery(pct)
            try:
                await client.start_notify(CHAR_BATTERY_LEVEL, self._on_battery_notify)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("battery notify unavailable: %s", err)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("battery read failed: %s", err)

        await self._read_device_info(client)
        self._log_gatt_table(client)

        # Try the modern USER_DATA notify path, then fall back to legacy.
        # Characteristics the bottle doesn't expose are skipped rather than
        # attempted, so a model with a different GATT layout still gets the
        # path it does support instead of failing on the first missing UUID.
        # USER_DATA on its own has never been seen to stream: the bottles that
        # push sips there also expose SET_POINT or DEBUG. Requiring one of them
        # keeps a bottle with a different GATT layout on the legacy path it is
        # known to work on, which is what the removed handshake used to decide.
        modern_ok = False
        if self._has_char(client, CHAR_USER_DATA) and (
            self._has_char(client, CHAR_SET_POINT) or self._has_char(client, CHAR_DEBUG)
        ):
            try:
                await client.start_notify(CHAR_USER_DATA, self._on_data_notify)
                self._data_char = CHAR_USER_DATA
                self._handshake_path = "modern"
                modern_ok = True
                _LOGGER.info("modern path active (USER_DATA notifications)")
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "USER_DATA notifications failed (%s); falling back to legacy", err
                )

        if not modern_ok:
            try:
                await client.start_notify(CHAR_DATA_POINT, self._on_data_notify)
                self._data_char = CHAR_DATA_POINT
                self._handshake_path = "legacy"
                _LOGGER.info("legacy path active (DATA_POINT notifications)")
            except Exception:
                self._handshake_path = None
                # Neither data characteristic worked. A stale service cache is
                # the usual cause after a firmware update, so drop it before the
                # next attempt, and dump what the bottle does offer so an
                # unsupported model can be diagnosed from a single log.
                await self._clear_service_cache(client)
                self._log_gatt_table(client, level=logging.WARNING)
                raise

        # Cap state notifications (shared UUID with DEBUG)
        try:
            await client.start_notify(CHAR_CAP, self._on_cap_notify)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("cap notify unavailable: %s", err)

        # Weight notifications
        try:
            await client.start_notify(CHAR_WEIGHT, self._on_weight_notify)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("weight notify unavailable: %s", err)

        # Initial drain so any buffered sips replay.
        try:
            await self._drain(client)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("initial drain failed: %s", err)

        # Anything the coordinator wants done once a session is live — the
        # one-time schedule wipe, and a reminder sync if reminders are on.
        if self._on_ready is not None:
            try:
                await self._on_ready()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("post-connect handler error: %s", err)

    # ---------------------------------------------------------------- writes

    async def _write(self, uuid: str, payload: bytes, *, response: bool = True) -> None:
        """The only way anything in this integration writes to the bottle.

        Refuses the four characteristics in ``NEVER_WRITE`` outright, so a
        future caller cannot reach the bottle's capacity, its running total or
        either firmware-update channel even by mistake. Held by
        ``tests/test_never_write.py``.
        """
        if uuid in NEVER_WRITE:
            raise ValueError(f"refusing to write to {uuid}: it is in NEVER_WRITE")
        client = self._client
        if client is None or not client.is_connected:
            raise RuntimeError("bottle is not connected")
        await client.write_gatt_char(uuid, payload, response=response)

    async def _write_sequence(self, writes: list[tuple[str, bytes]]) -> None:
        """Send a run of reminder writes, spaced out so none is dropped."""
        for target, payload in writes:
            uuid = _WRITE_TARGETS[target]
            if not self._has_char_now(uuid):
                _LOGGER.debug("skipping %s write: characteristic not exposed", target)
                continue
            await self._write(uuid, payload)
            await asyncio.sleep(WRITE_INTERVAL_S)

    def _has_char_now(self, uuid: str) -> bool:
        client = self._client
        return client is not None and self._has_char(client, uuid)

    async def async_find(self, light: int) -> None:
        """Make the bottle glow now, so it can be found."""
        await self._write(CHAR_GLOW_NOW, protocol.find_command(light))

    def _require_calibration(self) -> None:
        """Refuse calibration on a firmware that was never given it.

        A firmware we could not read is attempted rather than refused: the
        bytes are harmless on a bottle that ignores them, and refusing would
        lock out every bottle whose version string we failed to parse.
        """
        firmware = self._firmware
        if firmware is not None and not firmware.calibrates:
            raise RuntimeError(
                f"firmware {firmware.raw} cannot set its own empty and full marks"
            )

    async def async_calibrate_empty(self) -> None:
        """Tell the bottle it is empty now."""
        self._require_calibration()
        await self._write(CHAR_DEBUG, protocol.calibrate_empty_command(self._firmware))

    async def async_calibrate_full(self) -> None:
        """Tell the bottle it is full now."""
        self._require_calibration()
        await self._write(CHAR_DEBUG, protocol.calibrate_full_command())

    async def async_set_colour(self, colour: str) -> str:
        """Set the bottle's glow colour, read-verify-write-verify.

        Steel bottles (firmware 50-59) keep the colour in the last four of
        SETTINGS' six bytes, with the first two being the size the bottle
        believes it is — those are preserved exactly as read. Nordic bottles
        (80-99) keep the same pair in GLOW_COLOUR on its own. Any other
        firmware is refused rather than guessed at.
        """
        if colour not in protocol.GLOW_COLOURS:
            raise ValueError(f"unknown glow colour {colour!r}")
        firmware = self._firmware
        if firmware is None:
            raise RuntimeError("firmware version unknown; refusing to write a colour")
        if not firmware.can_set_colour:
            raise RuntimeError(
                f"firmware {firmware.raw} does not keep a glow colour we can set"
            )
        client = self._client
        if client is None or not client.is_connected:
            raise RuntimeError("bottle is not connected")

        uuid = CHAR_SETTINGS if firmware.is_steel else CHAR_GLOW_COLOUR
        build = protocol.colour_settings if firmware.is_steel else protocol.glow_colour_bytes
        current = await self._read_bounded(client, uuid, "reading the current colour")
        payload = build(current, colour)  # raises if the length is wrong
        await self._write(uuid, payload)
        readback = await self._read_bounded(client, uuid, "reading the colour back")
        if readback != payload:
            raise RuntimeError(
                f"the bottle did not keep the {colour} colour: wrote "
                f"{payload.hex()}, read back {readback.hex()}"
            )
        name = protocol.colour_name(readback)
        _LOGGER.info("glow colour set to %s", name or colour)
        return name or colour

    async def async_read_colour(self) -> Optional[str]:
        """Which named colour the bottle is holding, if we can tell."""
        firmware = self._firmware
        client = self._client
        if firmware is None or client is None or not client.is_connected:
            return None
        if not firmware.can_set_colour:
            return None
        uuid = CHAR_SETTINGS if firmware.is_steel else CHAR_GLOW_COLOUR
        if not self._has_char(client, uuid):
            return None
        try:
            return protocol.colour_name(
                await self._read_bounded(client, uuid, "reading the glow colour")
            )
        except Exception as err:  # noqa: BLE001 — a refused read is not a fault
            _LOGGER.debug("glow colour unreadable: %s", err)
            return None

    async def async_write_reminders(
        self, glow: protocol.GlowSettings, total_ml: float, now_s: int
    ) -> None:
        """Send today's total, the goal, the clock and the twelve rows."""
        await self._write_sequence(
            protocol.reminder_writes(glow, self._firmware, self.size_ml, total_ml, now_s)
        )
        _LOGGER.info(
            "reminders written: goal %d mL, every %d min, %02d:00-%02d:00",
            glow.goal_ml, glow.frequency_min,
            glow.wake_s // 3600, glow.sleep_s // 3600,
        )

    async def async_write_day_total(self, total_ml: float) -> None:
        """Tell the bottle how much has been drunk today — one write.

        The reminder schedule glows when the day's total is behind pace, so the
        total has to be kept current or the pace rows are measured against a
        stale figure. Sent after each counted sip, which is cheaper than
        resending the whole schedule.
        """
        await self._write_sequence(
            [(protocol.TARGET_COMMANDS, protocol.day_total_command(total_ml, self._firmware))]
        )

    async def async_clear_schedule(self) -> None:
        """Blank all twelve rows and turn both glows off."""
        await self._write_sequence(protocol.clear_schedule_writes())
        _LOGGER.info("cleared the glow schedule on the bottle")

    # ------------------------------------------------------------ GATT helpers

    @staticmethod
    async def _read_bounded(client: BleakClient, uuid: str, doing: str) -> bytes:
        """Every read from the bottle, with a deadline on it.

        Bleak puts no timeout on a characteristic read, so a bottle that holds
        the link open while answering nothing leaves the read pending for ever —
        and with it whatever is waiting on it. On the connect path that is the
        session itself: the keepalive and the stale-session watchdog only start
        once these reads are done, so a wedged read would stop the very recovery
        that is meant to rebuild the connection.
        """
        try:
            return bytes(
                await asyncio.wait_for(client.read_gatt_char(uuid), GATT_READ_TIMEOUT_S)
            )
        except asyncio.TimeoutError as err:
            raise RuntimeError(
                f"the bottle stopped answering while {doing} "
                f"(waited {GATT_READ_TIMEOUT_S:.0f}s)"
            ) from err

    @staticmethod
    def _has_char(client: BleakClient, uuid: str) -> bool:
        """True if the bottle exposes `uuid`, or if we can't tell.

        Fails open: when the service table isn't available we attempt the
        operation and let it fail, which is the old behaviour.
        """
        services = _services(client)
        if services is None:
            return True
        try:
            return services.get_characteristic(uuid) is not None
        except Exception:  # noqa: BLE001 — unresolved/odd backends
            return True

    @staticmethod
    def _log_gatt_table(client: BleakClient, level: int = logging.DEBUG) -> None:
        if not _LOGGER.isEnabledFor(level):
            return
        services = _services(client)
        if services is None:
            return
        try:
            for svc in services:
                _LOGGER.log(level, "GATT service %s", svc.uuid)
                for char in svc.characteristics:
                    _LOGGER.log(
                        level, "  char %s [%s]", char.uuid, ",".join(char.properties)
                    )
        except Exception as err:  # noqa: BLE001 — diagnostics only
            _LOGGER.debug("could not enumerate GATT table: %s", err)

    @staticmethod
    async def _clear_service_cache(client: BleakClient) -> None:
        clear = getattr(client, "clear_cache", None)
        if clear is None:
            return
        try:
            await clear()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("clearing service cache failed: %s", err)

    async def _read_device_info(self, client: BleakClient) -> None:
        """Read model/firmware once per connection, retrying transient failures."""
        if self._device_info_read or self._on_device_info is None:
            return
        info: dict[str, str] = {}
        for key, uuid in DEVICE_INFO_CHARS.items():
            if not self._has_char(client, uuid):
                continue
            try:
                raw = await self._read_bounded(client, uuid, f"reading its {key}")
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("device info %s unreadable: %s", key, err)
                continue
            value = bytes(raw).split(b"\x00", 1)[0].decode("utf-8", "replace").strip()
            if value:
                info[key] = value
        self._device_info_read = True
        if "sw_version" in info:
            try:
                self._firmware = protocol.Firmware.parse(info["sw_version"])
            except ValueError as err:
                _LOGGER.warning("could not read the firmware version: %s", err)
        if not info:
            return
        _LOGGER.info("bottle reports %s", info)
        try:
            await self._on_device_info(info)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("device info handler error: %s", err)

    async def _drain(self, client: BleakClient) -> None:
        """Ask the bottle for its stored sips.

        One byte, chosen by firmware family: 0x57 from major 30 up (and 7.24+),
        0x55 on the older families and on Telink. DRAIN_BYTE is the fallback
        when the firmware version could not be read.
        """
        if not self._data_char:
            return
        payload = protocol.history_command(self._firmware) if self._firmware else DRAIN_BYTE
        if self._data_char in NEVER_WRITE:
            raise ValueError(f"refusing to write to {self._data_char}: it is in NEVER_WRITE")
        await client.write_gatt_char(self._data_char, payload, response=True)

    async def _acknowledge(self) -> None:
        """Tell the bottle the record just delivered is safely stored.

        Telink bottles and the pre-30 firmwares hold the record at the head of
        their queue until this byte arrives; without it they re-send the same
        sip forever and never hand over the ones behind it. Families that do
        not wait for it are not sent it.
        """
        firmware = self._firmware
        if not self._data_char or firmware is None or not firmware.acknowledges_each_sip:
            return
        await self._write(self._data_char, protocol.acknowledge_command())

    # ------------------------------------------------------------- notify hooks

    async def _on_battery_notify(self, _char, data: bytearray) -> None:
        self._last_rx = time.monotonic()
        if not data:
            return
        await self._on_battery(data[0])

    async def _on_data_notify(self, _char, data: bytearray) -> None:
        self._last_rx = time.monotonic()
        # The sip frame is 16 bytes little-endian ("<BxHiHHHH"), with 4 bytes of
        # padding on firmware 90.11. parse_packet in protocol.py is the authority
        # on the layout; docs/PROTOCOL.md explains it in prose.
        #
        # Three fields this integration used to read wrongly, and what they are:
        #
        #   [4:8]   i32 SECONDS SINCE THE SIP — not "unknown". The old code read
        #           [5:9] big-endian, which always came out as 117 (the 0x75 at
        #           [8]), so every sip was backdated by a fixed 1 min 57 s. That
        #           is the "last sip trails by about two minutes" users reported.
        #   [8:12]  the bottle's own calibrated EMPTY and FULL sensor marks, two
        #           u16s — not "the constant 75 87 2a 8b". They are constant per
        #           calibration, which is why they looked like a constant.
        #   [1]     a whole percent of the bottle on some firmwares, and unused
        #           on others. The amount now comes from the levels and the
        #           marks, which is ~9x finer than a whole percent and is what
        #           made the 2026-09-03 phantom 621 mL frame self-reject.
        if not self._connected or self._stop.is_set():
            return
        if not data:
            return

        remaining = data[0]

        # An empty-queue announcement: nothing to parse, no need to re-drain.
        if remaining == 0:
            _LOGGER.debug("sip frame: queue empty")
            self._last_frame_id = None
            self._frame_repeat = 0
            return

        packet = protocol.parse_packet(data)

        # Track repeats so a record the firmware never pops can't trap us in an
        # unbounded re-drain (write) loop. The identity is the frame's own
        # (marks, levels) key, not its raw bytes: a re-sent record carries a
        # larger "seconds ago" each time, so comparing hex would never match.
        #
        # Only when that key actually distinguishes one record from another. A
        # firmware that fills in no marks and no levels sends (0, 0, 0, 0) on
        # every record, and keying on that would read five different sips as
        # one record repeating and stop draining the queue for good. Those
        # frames fall back to the raw bytes, which is the pre-v0.4.0 behaviour.
        if protocol.marks_usable(packet) and packet.start:
            identity = str(packet.raw_key)
        else:
            identity = data.hex()
        if identity == self._last_frame_id:
            self._frame_repeat += 1
        else:
            self._frame_repeat = 0
        self._last_frame_id = identity

        # Acknowledge, then re-drain, so the bottle pushes the next record. Some
        # firmwares first send a short "N pending" frame and only emit the real
        # record after the next history byte. Stop once the same record has come
        # back too many times — the bottle isn't advancing its queue.
        if self._frame_repeat >= MAX_IDENTICAL_SIP_FRAMES:
            _LOGGER.warning(
                "the bottle has sent the same record %d×; pausing re-drain to "
                "avoid a write loop: %s",
                self._frame_repeat + 1,
                data.hex(),
            )
        elif self._client and self._client.is_connected:
            try:
                # Only a frame that actually carried a record is acknowledged.
                # The short "N pending" announcement delivers nothing, and
                # acking it would tell a bottle that waits for the byte to drop
                # a record it has not handed over yet — a sip lost for good.
                if packet.complete:
                    await self._acknowledge()
                await self._drain(self._client)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("inline drain failed: %s", err)

        if not packet.complete:
            _LOGGER.debug("sip frame too short (%d): %s", len(data), data.hex())
            return

        pct = data[1]
        total_pct = packet.unused
        # The amount comes from the bottle's own sensor levels measured against
        # its own empty/full marks, which is ~9x finer than a whole percent.
        # A frame that carries no usable marks falls back to the percent byte,
        # so a firmware family that sends none still records its sips at the
        # old coarse resolution rather than silently recording nothing.
        if protocol.marks_usable(packet):
            volume_ml = protocol.amount_ml(packet, self.size_ml)
            measured = "levels"
        else:
            volume_ml = pct / 100 * self.size_ml
            measured = "percent byte"
        # The bottle has no clock, so it reports how long ago the sip happened.
        # Negative or absurd values are treated as "just now": a sip is handed
        # over once, so stamping it with the wrong time still keeps the water,
        # while dropping it would lose it for good. The log says when that
        # happened, because such a sip lands in today's total.
        seconds_ago = packet.seconds_ago
        if not 0 <= seconds_ago < _MAX_SECONDS_AGO:
            _LOGGER.warning(
                "sip frame says it happened %ds ago, which cannot be right; "
                "counting it as just now. raw=%s",
                seconds_ago, data.hex(),
            )
            seconds_ago = 0
        ts = time.time() - seconds_ago

        if volume_ml <= 0:
            # Either an empty-queue record, or the level rose, which is a refill
            # rather than a drink. Both are nothing to count.
            _LOGGER.debug(
                "skipping sip frame with no drink in it (%.2fml, levels %d->%d, "
                "marks %d/%d): %s",
                volume_ml, packet.start, packet.stop, packet.low, packet.high,
                data.hex(),
            )
            return

        # Diagnostic: log the whole decoded frame at INFO, raw hex included, so
        # the corpus keeps growing and any future decode question can be settled
        # from real traffic rather than guesswork.
        _LOGGER.info(
            "sip: %.1fml (from the %s) %ds ago (levels %d->%d of marks %d/%d, "
            "pct byte=%d, total_pct=%d, remaining=%d) raw=%s",
            volume_ml, measured, seconds_ago, packet.start, packet.stop,
            packet.low, packet.high, pct, total_pct, remaining, data.hex(),
        )

        rejected = not self._sip_frame_is_plausible(data, packet, pct, total_pct, volume_ml)

        # An implausible frame is still handed over, flagged. It contributes to
        # no total, but it has to reach the dedup window so the same record isn't
        # replayed as new on the next drain.
        try:
            await self._on_sip(
                float(ts),
                float(volume_ml),
                int(total_pct),
                rejected,
                int(packet.start),
                int(packet.stop),
                int(packet.low),
                int(packet.high),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("sip handler error: %s", err)

    def _sip_frame_is_plausible(
        self,
        data: bytearray,
        packet: protocol.Packet,
        pct: int,
        total_pct: int,
        volume_ml: float,
    ) -> bool:
        """Return False for a frame that cannot describe a real drink.

        The caller still passes the sip on, flagged, so it reaches the dedup
        window and isn't replayed as new later; it just contributes to no total.
        The frame has already been acked by the inline re-drain above, so the
        bottle's queue advances either way.
        """
        # 1. Implausible size. A single sip does not empty a full bottle. This
        # is measured on the decoded amount rather than on byte 1, which some
        # firmwares do not populate at all.
        share_pct = volume_ml / self.size_ml * 100
        if share_pct >= MAX_SIP_PCT:
            _LOGGER.warning(
                "rejecting sip frame: %.0fml is %.0f%% of the bottle, at or "
                "above the %d%% ceiling for one sip. raw=%s",
                volume_ml, share_pct, MAX_SIP_PCT, data.hex(),
            )
            return False

        # 2. The running-total counter must not go backwards. It resets daily,
        # and the first record after a reset always carries total == pct, so a
        # decrease to at or below this frame's own pct is legitimate.
        #
        # The anchor is updated even when we reject, deliberately: if a record
        # is ever missed right after a reset the decrease would look corrupt,
        # and holding on to the old high-water mark would then reject every
        # remaining sip of the day. Re-anchoring costs at most a single frame.
        last_total = self._last_total_pct
        self._last_total_pct = total_pct
        if last_total is not None and total_pct < last_total and total_pct > pct:
            _LOGGER.warning(
                "rejecting sip frame: running total went backwards %d -> %d "
                "without looking like a counter reset (pct=%d). raw=%s",
                last_total, total_pct, pct, data.hex(),
            )
            return False

        # 3. The frame's own levels must sit near its own calibrated marks. A
        # level a little below the empty mark is normal — the bottle drifts, and
        # genuine logged frames do it by ~3% — so the allowance is MARK_MARGIN.
        # A level wildly outside the marks is a corrupt byte, not water.
        if protocol.marks_usable(packet):
            span = packet.high - packet.low
            slack = span * protocol.MARK_MARGIN
            low, high = packet.low - slack, packet.high + slack
            for label, level in (("start", packet.start), ("stop", packet.stop)):
                if not low <= level <= high:
                    _LOGGER.warning(
                        "rejecting sip frame: %s level %d is outside the "
                        "bottle's own marks %d-%d. raw=%s",
                        label, level, packet.low, packet.high, data.hex(),
                    )
                    return False

        return True

    async def _on_cap_notify(self, _char, data: bytearray) -> None:
        self._last_rx = time.monotonic()
        _LOGGER.debug("cap frame raw=%s", data.hex() if data else "<empty>")
        if not self._connected or self._stop.is_set():
            return
        if not data:
            return
        # bit 0 of byte 0: 1 = open, 0 = closed
        is_open = bool(data[0] & 0x01)
        if is_open and not self._cap_open:
            self._cap_open = True
            self._pre_open_weight_raw = self._weight_stable_raw
            _LOGGER.debug("cap opened (pre=%s)", self._pre_open_weight_raw)
        elif not is_open and self._cap_open:
            self._cap_open = False
            _LOGGER.debug("cap closed; scheduling refill check")
            if self._refill_check_task and not self._refill_check_task.done():
                self._refill_check_task.cancel()
            self._refill_check_task = asyncio.create_task(self._check_refill_after_close())

    async def _on_weight_notify(self, _char, data: bytearray) -> None:
        self._last_rx = time.monotonic()
        if not self._connected or self._stop.is_set():
            return
        # The full 16-bit big-endian value is the weight; it rises as the bottle
        # fills. There is no reliable orientation flag, so a trustworthy "upright
        # & settled" reading is identified purely by stability: N consecutive
        # samples within tolerance. Frames emitted while the bottle is moved jump
        # around and never form a streak, so they are filtered out here. The
        # decode itself lives in protocol.py, which is where every other field
        # the bottle sends is decoded and tested.
        raw = protocol.weight_reading(data)
        if raw is None:
            return
        _LOGGER.debug("weight frame raw=%s (u16=%d)", data.hex(), raw)

        if (
            self._weight_last_raw is not None
            and abs(raw - self._weight_last_raw) <= RAW_STABLE_TOLERANCE
        ):
            self._weight_stable_streak += 1
        else:
            self._weight_stable_streak = 1
        self._weight_last_raw = raw

        if self._weight_stable_streak >= REFILL_STABLE_SAMPLES:
            self._weight_stable_raw = raw
            try:
                await self._on_weight(raw, raw)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("weight handler error: %s", err)

    # ------------------------------------------------------------- refill check

    async def _check_refill_after_close(self) -> None:
        """After cap closes, wait for a stable upright reading and compare."""
        if self._stop.is_set():
            return
        deadline = time.monotonic() + REFILL_SETTLE_TIMEOUT_S
        baseline = self._pre_open_weight_raw
        try:
            while time.monotonic() < deadline:
                await asyncio.sleep(1.0)
                if self._stop.is_set():
                    return
                post = self._weight_stable_raw
                if post is None:
                    continue
                if baseline is None or not self._anchor_exists():
                    # No usable baseline, or no full-weight anchor established
                    # yet, so adopt this settled reading as the calibration
                    # anchor (bottle assumed full) so subsequent fill maths work.
                    # Not counted as a refill.
                    _LOGGER.info(
                        "calibration: adopting %s as full-weight anchor", post
                    )
                    await self._on_refill("calibration", post)
                    return
                if post - baseline >= REFILL_MIN_DELTA_RAW:
                    _LOGGER.info(
                        "REFILL detected: pre=%s post=%s delta=%s",
                        baseline,
                        post,
                        post - baseline,
                    )
                    await self._on_refill("cap_close", post)
                    return
        except asyncio.CancelledError:
            return
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("refill check error: %s", err)
