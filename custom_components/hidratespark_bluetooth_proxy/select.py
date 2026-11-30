"""HidrateSpark selects: the glow colour, and how the bottle glows.

The colour lives on the bottle itself, so it is read back from the bottle and
written to it. The glow style is a Home Assistant setting: it decides what the
find button and the reminder rows ask for, and nothing is written to the bottle
when it changes.
"""

from __future__ import annotations

from typing import Optional

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import protocol
from .const import CONF_LIGHT, DOMAIN
from .coordinator import HidrateSparkCoordinator
from .entity import HidrateSparkEntity

COLOUR_DESCRIPTION = SelectEntityDescription(
    key="glow_colour",
    translation_key="glow_colour",
    icon="mdi:palette",
    entity_category=EntityCategory.CONFIG,
    options=list(protocol.GLOW_COLOURS),
)

LIGHT_DESCRIPTION = SelectEntityDescription(
    key="glow_style",
    translation_key="glow_style",
    icon="mdi:lightbulb-on-outline",
    entity_category=EntityCategory.CONFIG,
    options=list(protocol.LIGHTS),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: HidrateSparkCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            HidrateSparkColourSelect(coordinator, COLOUR_DESCRIPTION),
            HidrateSparkLightSelect(coordinator, LIGHT_DESCRIPTION),
        ]
    )


class _Select(HidrateSparkEntity, SelectEntity):
    entity_description: SelectEntityDescription

    def __init__(
        self,
        coordinator: HidrateSparkCoordinator,
        description: SelectEntityDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description


class HidrateSparkColourSelect(_Select):
    """The colour the bottle glows. Held on the bottle, not in HA."""

    @property
    def available(self) -> bool:
        # Only the Steel and Nordic firmware families keep a colour we can
        # write. On anything else the control shows as unavailable rather than
        # accepting a colour the bottle would refuse.
        return self._coordinator.connected and self._coordinator.can_set_colour

    @property
    def current_option(self) -> Optional[str]:
        return self._coordinator.colour

    async def async_select_option(self, option: str) -> None:
        await self._coordinator.async_set_colour(option)


class HidrateSparkLightSelect(_Select):
    """How the bottle glows: brightness, or one of the effects."""

    @property
    def available(self) -> bool:
        # A Home Assistant setting, so it can be changed while the bottle is
        # out of range; it takes effect the next time anything glows.
        return True

    @property
    def current_option(self) -> Optional[str]:
        option = str(self._coordinator.option(CONF_LIGHT))
        return option if option in protocol.LIGHTS else None

    async def async_select_option(self, option: str) -> None:
        await self._coordinator.async_set_option(CONF_LIGHT, option)
