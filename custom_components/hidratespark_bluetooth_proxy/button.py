"""HidrateSpark buttons: find the bottle, and set its empty/full marks.

The two calibration buttons are disabled by default. Pressing one overwrites a
mark the bottle measures every sip against, so it is not something to hit by
accident — the user has to enable it first.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import HidrateSparkCoordinator
from .entity import HidrateSparkEntity


@dataclass(frozen=True, kw_only=True)
class HidrateSparkButtonDescription(ButtonEntityDescription):
    """A button and the coordinator call it makes."""

    press_fn: Callable[[HidrateSparkCoordinator], Awaitable[None]]
    # A condition on top of "the bottle is connected", for the commands only
    # some firmware families take. Default: every firmware takes it.
    supported_fn: Callable[[HidrateSparkCoordinator], bool] = lambda _coordinator: True


BUTTONS: tuple[HidrateSparkButtonDescription, ...] = (
    HidrateSparkButtonDescription(
        key="find",
        translation_key="find",
        icon="mdi:bottle-tonic-outline",
        press_fn=lambda coordinator: coordinator.async_find(),
    ),
    HidrateSparkButtonDescription(
        key="calibrate_empty",
        translation_key="calibrate_empty",
        icon="mdi:cup-off-outline",
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        press_fn=lambda coordinator: coordinator.async_calibrate_empty(),
        supported_fn=lambda coordinator: coordinator.can_calibrate,
    ),
    HidrateSparkButtonDescription(
        key="calibrate_full",
        translation_key="calibrate_full",
        icon="mdi:cup-water",
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        press_fn=lambda coordinator: coordinator.async_calibrate_full(),
        supported_fn=lambda coordinator: coordinator.can_calibrate,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: HidrateSparkCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(HidrateSparkButton(coordinator, desc) for desc in BUTTONS)


class HidrateSparkButton(HidrateSparkEntity, ButtonEntity):
    """A one-shot command sent straight to the bottle."""

    entity_description: HidrateSparkButtonDescription

    def __init__(
        self,
        coordinator: HidrateSparkCoordinator,
        description: HidrateSparkButtonDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        return super().available and self.entity_description.supported_fn(
            self._coordinator
        )

    async def async_press(self) -> None:
        await self.entity_description.press_fn(self._coordinator)
