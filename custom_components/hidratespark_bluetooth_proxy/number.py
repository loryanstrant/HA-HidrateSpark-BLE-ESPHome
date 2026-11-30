"""HidrateSpark numbers: the daily target, and how often to be reminded.

Both are Home Assistant settings. Changing either rewrites the bottle's glow
schedule, but only while drink reminders are switched on.
"""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.number import (
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_FREQUENCY_MIN,
    CONF_GOAL_ML,
    DOMAIN,
    FREQUENCY_RANGE,
    GOAL_RANGE,
)
from .coordinator import HidrateSparkCoordinator
from .entity import HidrateSparkEntity


@dataclass(frozen=True, kw_only=True)
class HidrateSparkNumberDescription(NumberEntityDescription):
    """A number and the setting it edits."""

    option_key: str


NUMBERS: tuple[HidrateSparkNumberDescription, ...] = (
    HidrateSparkNumberDescription(
        key="daily_target",
        translation_key="daily_target",
        option_key=CONF_GOAL_ML,
        icon="mdi:target",
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=UnitOfVolume.MILLILITERS,
        native_min_value=GOAL_RANGE[0],
        native_max_value=GOAL_RANGE[1],
        native_step=GOAL_RANGE[2],
        mode=NumberMode.BOX,
    ),
    HidrateSparkNumberDescription(
        key="reminder_interval",
        translation_key="reminder_interval",
        option_key=CONF_FREQUENCY_MIN,
        icon="mdi:timer-outline",
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        native_min_value=FREQUENCY_RANGE[0],
        native_max_value=FREQUENCY_RANGE[1],
        native_step=FREQUENCY_RANGE[2],
        mode=NumberMode.BOX,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: HidrateSparkCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(HidrateSparkNumber(coordinator, desc) for desc in NUMBERS)


class HidrateSparkNumber(HidrateSparkEntity, NumberEntity):
    """A reminder setting stored in Home Assistant."""

    entity_description: HidrateSparkNumberDescription

    def __init__(
        self,
        coordinator: HidrateSparkCoordinator,
        description: HidrateSparkNumberDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        # Editable while the bottle is away; it syncs on the next connection.
        return True

    @property
    def native_value(self) -> float:
        return float(self._coordinator.option(self.entity_description.option_key) or 0)

    async def async_set_native_value(self, value: float) -> None:
        await self._coordinator.async_set_option(
            self.entity_description.option_key, int(value)
        )
