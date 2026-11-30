"""HidrateSpark times: when the reminders start and stop for the day.

The bottle has no clock of its own — it is told the time of day on every
connection — so these are stored in Home Assistant and spread across the twelve
reminder slots the bottle holds.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time as dt_time
from typing import Optional

from homeassistant.components.time import TimeEntity, TimeEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_SLEEP, CONF_WAKE, DOMAIN
from .coordinator import HidrateSparkCoordinator
from .entity import HidrateSparkEntity


@dataclass(frozen=True, kw_only=True)
class HidrateSparkTimeDescription(TimeEntityDescription):
    """A time and the setting it edits."""

    option_key: str


TIMES: tuple[HidrateSparkTimeDescription, ...] = (
    HidrateSparkTimeDescription(
        key="reminders_from",
        translation_key="reminders_from",
        option_key=CONF_WAKE,
        icon="mdi:weather-sunset-up",
        entity_category=EntityCategory.CONFIG,
    ),
    HidrateSparkTimeDescription(
        key="reminders_until",
        translation_key="reminders_until",
        option_key=CONF_SLEEP,
        icon="mdi:weather-night",
        entity_category=EntityCategory.CONFIG,
    ),
)


def _parse(value: object) -> Optional[dt_time]:
    """A stored "HH:MM:SS" setting as a time, or None if it is unreadable."""
    parts = str(value or "").split(":")
    try:
        return dt_time(
            int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) > 2 else 0
        )
    except (IndexError, ValueError):
        return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: HidrateSparkCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(HidrateSparkTime(coordinator, desc) for desc in TIMES)


class HidrateSparkTime(HidrateSparkEntity, TimeEntity):
    """One end of the reminder window."""

    entity_description: HidrateSparkTimeDescription

    def __init__(
        self,
        coordinator: HidrateSparkCoordinator,
        description: HidrateSparkTimeDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        # Settable while the bottle is away; it syncs on the next connection.
        return True

    @property
    def native_value(self) -> Optional[dt_time]:
        return _parse(self._coordinator.option(self.entity_description.option_key))

    async def async_set_value(self, value: dt_time) -> None:
        await self._coordinator.async_set_option(
            self.entity_description.option_key, value.strftime("%H:%M:%S")
        )
