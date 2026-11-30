"""HidrateSpark switches: drink reminders, and whether to glow regardless.

Drink reminders are off to begin with. Turning them on writes a fresh schedule
to the bottle; turning them off takes it back off again, so the bottle is never
left glowing to a schedule nothing is maintaining.
"""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_GLOW_ALWAYS, CONF_MANAGE_REMINDERS, DOMAIN
from .coordinator import HidrateSparkCoordinator
from .entity import HidrateSparkEntity


@dataclass(frozen=True, kw_only=True)
class HidrateSparkSwitchDescription(SwitchEntityDescription):
    """A switch and the setting it flips."""

    option_key: str


SWITCHES: tuple[HidrateSparkSwitchDescription, ...] = (
    HidrateSparkSwitchDescription(
        key="drink_reminders",
        translation_key="drink_reminders",
        option_key=CONF_MANAGE_REMINDERS,
        icon="mdi:bell-ring-outline",
        entity_category=EntityCategory.CONFIG,
    ),
    HidrateSparkSwitchDescription(
        key="remind_when_on_track",
        translation_key="remind_when_on_track",
        option_key=CONF_GLOW_ALWAYS,
        icon="mdi:bell-badge-outline",
        entity_category=EntityCategory.CONFIG,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: HidrateSparkCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(HidrateSparkSwitch(coordinator, desc) for desc in SWITCHES)


class HidrateSparkSwitch(HidrateSparkEntity, SwitchEntity):
    """A reminder setting stored in Home Assistant."""

    entity_description: HidrateSparkSwitchDescription

    def __init__(
        self,
        coordinator: HidrateSparkCoordinator,
        description: HidrateSparkSwitchDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        # Settable while the bottle is away; it syncs on the next connection.
        return True

    @property
    def is_on(self) -> bool:
        return bool(self._coordinator.option(self.entity_description.option_key))

    async def async_turn_on(self, **kwargs: object) -> None:
        await self._coordinator.async_set_option(
            self.entity_description.option_key, True
        )

    async def async_turn_off(self, **kwargs: object) -> None:
        await self._coordinator.async_set_option(
            self.entity_description.option_key, False
        )
