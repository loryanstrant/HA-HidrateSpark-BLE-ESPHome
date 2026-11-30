"""Coordinator binding the BLE protocol to Home Assistant entities.

This is what makes ESPHome Bluetooth proxies work: we obtain the BLEDevice via
homeassistant.components.bluetooth.async_ble_device_from_address() — which
transparently returns a proxy-backed device when the bottle is in range of an
ESPHome proxy and not a local adapter — and feed it to bleak-retry-connector.
The same code path also drives a directly-attached USB/onboard adapter.

Address rotation: some bottles (seen on the PRO 2) advertise from a rotating
private address. HA never bonds with the bottle, so it can't resolve the
rotation, and a coordinator pinned to one address would sit "device not in
range" forever (issue #10). We therefore also watch for the bottle's stable
advertised name and follow it to whatever address it is currently using.

The bottle controls (find, glow colour, reminders, calibration) are also driven
from here. Their settings live in the config entry's options so they survive a
restart, and every one of them is written to the bottle by :mod:`ble`, never
from an entity directly.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, Optional

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import protocol
from .ble import BottleClient
from .const import (
    CONF_ADDRESS,
    CONF_DEVICE_KEY,
    CONF_FREQUENCY_MIN,
    CONF_GLOW_ALWAYS,
    CONF_GOAL_ML,
    CONF_LIGHT,
    CONF_LOCAL_NAME,
    CONF_MANAGE_REMINDERS,
    CONF_SLEEP,
    CONF_WAKE,
    DEFAULT_LIGHT,
    DEFAULT_NAME_PREFIX,
    DEFAULT_SLEEP,
    DEFAULT_WAKE,
    DOMAIN,
    OPTION_DEFAULTS,
)
from .state import BottleState, Sip

_LOGGER = logging.getLogger(__name__)

SIGNAL_UPDATE = f"{DOMAIN}_update_{{entry_id}}"

# The bottle has no clock of its own: it is told the time of day when the
# schedule is written, and from then on it counts on its own. A bottle that
# stays connected for weeks would drift, so the schedule — the clock with it —
# is re-sent once a day while reminders are switched on.
CLOCK_RESYNC_INTERVAL = timedelta(hours=24)


def _stable_name(*candidates: Optional[str]) -> Optional[str]:
    """First candidate that is a real advertised bottle name (h2o*)."""
    for name in candidates:
        if name and name.lower().startswith(DEFAULT_NAME_PREFIX):
            return name
    return None


def _seconds_of_day(value: Any, fallback: str) -> int:
    """A stored "HH:MM:SS" option as seconds since midnight.

    Parsed by hand rather than with a time helper so the same code runs under
    the lightweight test stubs.
    """
    for candidate in (str(value or ""), fallback):
        parts = candidate.split(":")
        try:
            hour, minute = int(parts[0]), int(parts[1])
            second = int(parts[2]) if len(parts) > 2 else 0
        except (IndexError, ValueError):
            continue
        return protocol.seconds_since_midnight(hour, minute, second)
    return 0


class HidrateSparkCoordinator:
    """Owns the BLE client, the persisted state, and broadcasts updates."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        address: str,
        name: str,
        size_ml: int,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.address = address.upper()
        self.name = name
        # Fixed key for the device and entity registries: the address the bottle
        # had when it was first added. It never follows a rotation.
        self.device_key: str = str(entry.data.get(CONF_DEVICE_KEY) or self.address)
        # Stable advertised name (e.g. h2o00003158), used to find the bottle
        # again after its address rotates. None if it was added by address only.
        self.local_name: Optional[str] = _stable_name(
            entry.data.get(CONF_LOCAL_NAME), entry.unique_id, entry.title
        )
        # Model / firmware read from the Device Information service.
        self.device_info: dict[str, str] = {}
        self._registry_info: dict[str, str] = {}
        self.state = BottleState(hass, entry.entry_id, size_ml)

        self._client: Optional[BottleClient] = None
        self._task: Optional[asyncio.Task] = None
        self._unsub_adverts: list[CALLBACK_TYPE] = []
        self._unsub_resync: Optional[CALLBACK_TYPE] = None
        self._battery_pct: Optional[int] = None
        self._connected = False
        self.last_error: Optional[str] = None

        # The glow colour the bottle is holding, read back after each connect
        # and after each successful write. None when it can't be read (older
        # firmware, or not connected yet).
        self._colour: Optional[str] = None
        # One reminder sync at a time, with at most one more queued: changing
        # several settings in a row should end in one schedule write, not five.
        self._reminder_lock = asyncio.Lock()
        self._reminder_queued = False

    @property
    def signal(self) -> str:
        return SIGNAL_UPDATE.format(entry_id=self.entry.entry_id)

    @property
    def battery_pct(self) -> Optional[int]:
        return self._battery_pct

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def colour(self) -> Optional[str]:
        """The bottle's glow colour, as last read from the bottle."""
        return self._colour

    @property
    def can_set_colour(self) -> bool:
        """Whether this bottle's firmware keeps a glow colour we can write."""
        firmware = self._client.firmware if self._client is not None else None
        return firmware is not None and firmware.can_set_colour

    @property
    def can_calibrate(self) -> bool:
        """Whether this bottle's firmware takes its empty and full marks.

        A firmware we could not read is treated as able, which is what
        :meth:`ble.BottleClient._require_calibration` does: the command is
        attempted rather than hidden behind a guess about an unparsed version.
        """
        firmware = self._client.firmware if self._client is not None else None
        return firmware is None or firmware.calibrates

    # ---------------------------------------------------------------- lifecycle

    async def async_start(self) -> None:
        await self.state.async_load()

        self._client = BottleClient(
            address=self.address,
            name=self.name,
            size_ml=self.state.bottle_size_ml,
            on_sip=self._handle_sip,
            on_battery=self._handle_battery,
            on_status=self._handle_status,
            on_refill=self._handle_refill,
            on_weight=self._handle_weight,
            on_device_info=self._handle_device_info,
            ble_device_provider=self._get_ble_device,
            anchor_exists=lambda: self.state.weight_full_raw is not None,
            on_ready=self._handle_ready,
        )

        # Wake the BLE loop whenever HA sees a fresh advertisement for the
        # bottle: by address, and by name so a rotated address is noticed too.
        matchers = [bluetooth.BluetoothCallbackMatcher(address=self.address)]
        if self.local_name:
            matchers.append(
                bluetooth.BluetoothCallbackMatcher(local_name=self.local_name)
            )
        for matcher in matchers:
            self._unsub_adverts.append(
                bluetooth.async_register_callback(
                    self.hass,
                    self._on_advertisement,
                    matcher,
                    bluetooth.BluetoothScanningMode.PASSIVE,
                )
            )

        self._unsub_resync = async_track_time_interval(
            self.hass, self._async_daily_resync, CLOCK_RESYNC_INTERVAL
        )

        self._task = self.hass.async_create_background_task(
            self._client.run(), name=f"hidratespark-{self.device_key}"
        )

    async def _async_daily_resync(self, _now: Optional[datetime] = None) -> None:
        """Re-send the schedule once a day, to reset the bottle's clock.

        Only while reminders are switched on — there is no schedule to keep
        accurate otherwise. A bottle that is away is skipped silently: the next
        connection writes the schedule with a fresh clock anyway.
        """
        if self.option(CONF_MANAGE_REMINDERS):
            await self.async_sync_reminders()

    async def async_stop(self) -> None:
        for unsub in self._unsub_adverts:
            unsub()
        self._unsub_adverts = []
        if self._unsub_resync is not None:
            self._unsub_resync()
            self._unsub_resync = None
        if self._client is not None:
            await self._client.stop()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        await self.state.async_save()

    def request_force_sync(self) -> None:
        if self._client is not None:
            self._client.request_force_sync()

    # ------------------------------------------------------- BLE device lookup

    def _get_ble_device(self):
        """Return the most current BLEDevice (proxy or local) for the bottle.

        Falls back to searching by advertised name when nothing is heard at the
        last known address, which is what a rotated address looks like.
        """
        device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if device is not None or not self.local_name:
            return device
        candidates = [
            info
            for info in bluetooth.async_discovered_service_info(
                self.hass, connectable=True
            )
            if info.name == self.local_name
        ]
        if not candidates:
            return None
        best = max(candidates, key=lambda i: i.rssi if i.rssi is not None else -999)
        self._follow_address(best.address)
        return best.device

    @callback
    def _follow_address(self, new_address: str) -> None:
        """Retarget the bottle at a new BLE address and remember it."""
        new_address = new_address.upper()
        if new_address == self.address:
            return
        _LOGGER.info(
            "%s: bottle moved from %s to %s (rotating address)",
            self.name, self.address, new_address,
        )
        self.address = new_address
        if self._client is not None:
            self._client.address = new_address
        # Persist so a restart starts from the right place. The entry update
        # listener ignores this change; it only reloads on a size change.
        if self.entry.data.get(CONF_ADDRESS) != new_address:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_ADDRESS: new_address}
            )

    @callback
    def _on_advertisement(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        # Never retarget mid-session: the current link is demonstrably fine,
        # and the advert may be a stale relay from a proxy.
        if self._connected:
            return
        if (
            self.local_name
            and service_info.name == self.local_name
            and service_info.connectable
        ):
            self._follow_address(service_info.address)
        # Nudge the run loop; the BLE client picks up the latest device on its
        # next iteration. We don't drive connect/disconnect from here.
        if self._client is not None:
            self._client.request_force_sync()

    # ---------------------------------------------------------- BLE callbacks

    async def _handle_sip(
        self,
        timestamp: float,
        volume_ml: float,
        _total_reported_pct: int,
        rejected: bool = False,
        level_start: int = 0,
        level_stop: int = 0,
        mark_empty: int = 0,
        mark_full: int = 0,
    ) -> None:
        """Store one sip the bottle handed over.

        ``level_start``/``level_stop`` are the bottle's own sensor readings
        either side of the drink and ``mark_empty``/``mark_full`` its calibrated
        empty and full marks — the scale those readings are measured against.
        All four are 0 on a frame that carried none.
        """
        sip = Sip(timestamp=timestamp, volume_ml=volume_ml)
        if self.state.add_sip(
            sip,
            rejected=rejected,
            level_start=level_start,
            level_stop=level_stop,
            mark_empty=mark_empty,
            mark_full=mark_full,
        ):
            await self.state.async_save()
            self._notify()
            # Keep the bottle's own idea of today's total current, so its pace
            # reminders are measured against the real figure. One write.
            if self.option(CONF_MANAGE_REMINDERS) and self._client is not None:
                try:
                    await self._client.async_write_day_total(self.state.total_today_ml)
                except Exception as err:  # noqa: BLE001 — a reminder is not a sip
                    _LOGGER.debug("could not send today's total to the bottle: %s", err)
        elif sip.rejected:
            # Counted for nothing, but it went into the dedup window, so the
            # window has to be persisted or the bottle replays it as new.
            await self.state.async_save()

    async def _handle_device_info(self, info: dict[str, str]) -> None:
        if not info:
            return
        self.device_info = info
        if info == self._registry_info:
            return
        registry = dr.async_get(self.hass)
        device = registry.async_get_device(identifiers={(DOMAIN, self.device_key)})
        if device is None:
            # Not registered yet (the first connect can beat entity setup).
            # _registry_info stays unset, so the next connection tries again.
            return
        registry.async_update_device(
            device.id,
            model=info.get("model") or device.model,
            sw_version=info.get("sw_version") or device.sw_version,
            hw_version=info.get("hw_version") or device.hw_version,
        )
        self._registry_info = info

    async def _handle_battery(self, pct: int) -> None:
        if pct == self._battery_pct:
            return
        self._battery_pct = pct
        self._notify()

    async def _handle_status(self, connected: bool, error: Optional[str]) -> None:
        if connected != self._connected:
            self._connected = connected
        self.last_error = error
        self._notify()

    async def _handle_refill(self, source: str, weight_full_raw: Optional[int]) -> None:
        self.state.refill(source, weight_full_raw)
        await self.state.async_save()
        self._notify()

    async def _handle_weight(self, raw: int, _low_byte: int) -> None:
        fill_changed = self.state.update_fill_from_weight(raw)
        if fill_changed:
            # Persist sparingly — fill changes happen often. Only on real change.
            await self.state.async_save()
        # Always notify so the live raw-weight reading refreshes even before a
        # calibration anchor exists (update_fill_from_weight returns False once
        # an anchor is set and fill is unchanged, but it still records the
        # latest stable raw reading).
        self._notify()

    async def _handle_ready(self) -> None:
        """Run once per connection, as soon as the bottle is answering.

        Three jobs: wipe the leftover glow schedule the old 13-step handshake
        wrote (once per bottle, ever), carry out a wipe that was owed from a
        time the bottle was away, and bring the bottle in line with the
        reminder settings if reminders are switched on.
        """
        client = self._client
        if client is None:
            return
        # One wipe covers both reasons for owing one: the never-yet-wiped
        # leftover, and a switch-off that happened while the bottle was away.
        first_wipe = not self.state.schedule_cleared
        if first_wipe or self.state.schedule_clear_pending:
            try:
                await client.async_clear_schedule()
            except Exception as err:  # noqa: BLE001 — stays owed, retried next time
                _LOGGER.warning("could not clear the bottle's glow schedule: %s", err)
            else:
                self.state.schedule_cleared = True
                self.state.schedule_clear_pending = False
                await self.state.async_save()
        self._colour = await client.async_read_colour()
        if self.option(CONF_MANAGE_REMINDERS):
            await self.async_sync_reminders()
        self._notify()

    # -------------------------------------------------------- bottle controls

    def option(self, key: str) -> Any:
        """A control's current setting, from the entry options."""
        return self.entry.options.get(key, OPTION_DEFAULTS.get(key))

    async def async_set_option(self, key: str, value: Any) -> None:
        """Store a control's setting and push the consequences to the bottle."""
        if self.option(key) == value:
            return
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, key: value}
        )
        self._notify()
        if key == CONF_MANAGE_REMINDERS:
            if not value:
                # Switched off: take our schedule back off the bottle rather
                # than leaving it glowing to a schedule nothing is maintaining.
                await self._async_clear_schedule()
                return
            # Switched on: whatever wipe was owed is about to be overwritten by
            # the schedule itself, so it is no longer owed. Saved straight away,
            # not left in memory — a restart before the next save would leave
            # the wipe owed and take off the schedule we are about to write.
            if self.state.schedule_clear_pending:
                self.state.schedule_clear_pending = False
                await self.state.async_save()
        if self.option(CONF_MANAGE_REMINDERS):
            await self.async_sync_reminders()

    async def _async_clear_schedule(self) -> None:
        """Take the reminder schedule off the bottle, now or on reconnect.

        The switch is settable while the bottle is out of range, so a wipe that
        cannot happen yet is remembered and carried out by ``_handle_ready`` on
        the next connection. Without that the switch would read off while the
        bottle carried on glowing to the schedule for good. A bottle that is
        present but refuses the write still raises, because somebody is
        standing there watching the switch.
        """
        client = self._client
        if client is None or not client.connected:
            self.state.schedule_clear_pending = True
            await self.state.async_save()
            _LOGGER.info(
                "%s is not connected; its glow schedule will be cleared on the "
                "next connection",
                self.name,
            )
            return
        try:
            await client.async_clear_schedule()
        except Exception as err:  # noqa: BLE001 — surfaced to whoever flipped it
            self.state.schedule_clear_pending = True
            await self.state.async_save()
            raise HomeAssistantError(
                f"could not clear the glow schedule: {err}"
            ) from err
        self.state.schedule_clear_pending = False
        await self.state.async_save()

    def _glow_settings(self) -> protocol.GlowSettings:
        light = protocol.LIGHTS.get(
            str(self.option(CONF_LIGHT)), protocol.LIGHTS[DEFAULT_LIGHT]
        )
        return protocol.GlowSettings(
            goal_ml=float(self.option(CONF_GOAL_ML) or 0),
            wake_s=_seconds_of_day(self.option(CONF_WAKE), DEFAULT_WAKE),
            sleep_s=_seconds_of_day(self.option(CONF_SLEEP), DEFAULT_SLEEP),
            frequency_min=int(self.option(CONF_FREQUENCY_MIN) or 0),
            light=light,
            always=bool(self.option(CONF_GLOW_ALWAYS)),
            # Glow on every sip is left off: it is the one setting of theirs that
            # has never been seen working on a PRO, so it is not offered.
            on_sip=False,
            on_goal=True,
        )

    @staticmethod
    def _now_seconds() -> int:
        """Seconds since local midnight — the only clock the bottle gets."""
        now = dt_util.now()
        return protocol.seconds_since_midnight(now.hour, now.minute, now.second)

    async def async_sync_reminders(self) -> None:
        """Write the whole reminder schedule, coalescing rapid changes."""
        if self._reminder_queued:
            return
        self._reminder_queued = True
        async with self._reminder_lock:
            self._reminder_queued = False
            client = self._client
            if client is None or not client.connected:
                # Nothing to do: the next connection syncs from _handle_ready.
                return
            try:
                await client.async_write_reminders(
                    self._glow_settings(),
                    self.state.total_today_ml,
                    self._now_seconds(),
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("could not write the drink reminders: %s", err)

    async def _run_on_bottle(self, what: str, action) -> None:
        """Run one bottle command, turning a failure into a user-facing error."""
        client = self._client
        if client is None or not client.connected:
            raise HomeAssistantError(f"{self.name} is not connected")
        try:
            await action(client)
        except HomeAssistantError:
            raise
        except Exception as err:  # noqa: BLE001 — surfaced to whoever pressed it
            raise HomeAssistantError(f"could not {what}: {err}") from err

    async def async_find(self) -> None:
        """Make the bottle glow now, in the chosen style, so it can be found."""
        light = protocol.LIGHTS.get(
            str(self.option(CONF_LIGHT)), protocol.LIGHTS[DEFAULT_LIGHT]
        )
        await self._run_on_bottle(
            "make the bottle glow", lambda client: client.async_find(light)
        )

    async def async_calibrate_empty(self) -> None:
        """Tell the bottle it is empty right now."""
        await self._run_on_bottle(
            "set the empty mark", lambda client: client.async_calibrate_empty()
        )

    async def async_calibrate_full(self) -> None:
        """Tell the bottle it is full right now."""
        await self._run_on_bottle(
            "set the full mark", lambda client: client.async_calibrate_full()
        )

    async def async_set_colour(self, colour: str) -> None:
        """Set the bottle's glow colour and read back what stuck."""
        client = self._client
        if client is None or not client.connected:
            raise HomeAssistantError(f"{self.name} is not connected")
        try:
            self._colour = await client.async_set_colour(colour)
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(f"could not set the glow colour: {err}") from err
        self._notify()

    @callback
    def _notify(self) -> None:
        async_dispatcher_send(self.hass, self.signal)
