"""Migration, registry, options and discovery contracts with real HA objects."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bleak.backends.device import BLEDevice
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hidratespark_bluetooth_proxy import async_migrate_entry, protocol
from custom_components.hidratespark_bluetooth_proxy.button import BUTTONS, HidrateSparkButton
from custom_components.hidratespark_bluetooth_proxy.const import DOMAIN
from custom_components.hidratespark_bluetooth_proxy.coordinator import HidrateSparkCoordinator
from custom_components.hidratespark_bluetooth_proxy.entity import HidrateSparkEntity
from custom_components.hidratespark_bluetooth_proxy.select import (
    COLOUR_DESCRIPTION,
    HidrateSparkColourSelect,
)

NAME = "h2o00003158"
OLD = "AA:AA:AA:AA:AA:01"
NEW = "BB:BB:BB:BB:BB:02"


def entry(hass, **kwargs):
    defaults = dict(domain=DOMAIN, title=NAME, unique_id=OLD,
                    data={"address": OLD}, options={"size_ml": 621},
                    version=1, minor_version=1)
    config = MockConfigEntry(**(defaults | kwargs))
    config.add_to_hass(hass)
    return config


def advert(address=NEW, name=NAME):
    return BluetoothServiceInfoBleak(
        name=name, address=address, rssi=-60, manufacturer_data={},
        service_data={}, service_uuids=[], source="local", connectable=True,
        time=1, tx_power=None, device=BLEDevice(address, name, {}), advertisement=None,
    )


async def test_migration_preserves_device_entity_and_storage_key(hass):
    config = entry(hass)
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(config_entry_id=config.entry_id,
                                         identifiers={(DOMAIN, OLD)})
    entities = er.async_get(hass)
    sensor = entities.async_get_or_create("sensor", DOMAIN, f"{OLD}_water_today",
                                         config_entry=config, device_id=device.id)
    assert await async_migrate_entry(hass, config)
    coordinator = HidrateSparkCoordinator(hass, config, config.data["address"], NAME, 621)
    coordinator._follow_address(NEW)
    entity = HidrateSparkEntity(coordinator, "water_today")
    assert config.unique_id == NAME
    assert config.minor_version == 2
    assert entity.unique_id == sensor.unique_id
    assert entity.device_info["identifiers"] == {(DOMAIN, OLD)}
    assert entities.async_get(sensor.entity_id).device_id == device.id
    assert coordinator.state._store.key == f"hidratespark_{config.entry_id}"
    assert config.data["address"] == NEW
    assert coordinator.device_key == OLD
    before = dict(config.data)
    assert await async_migrate_entry(hass, config)
    assert config.data == before


async def test_renamed_entry_migration_uses_stored_advertised_name(hass):
    config = entry(hass, title="Kitchen bottle", data={"address": OLD, "local_name": NAME})
    assert await async_migrate_entry(hass, config)
    assert config.unique_id == NAME
    assert config.data["device_key"] == OLD


async def test_metadata_received_before_device_registration_is_applied(hass):
    config = entry(hass)
    coordinator = HidrateSparkCoordinator(hass, config, OLD, NAME, 621)
    info = {"model": "PRO", "sw_version": "80.18"}
    await coordinator._handle_device_info(info)
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(config_entry_id=config.entry_id,
                                         identifiers={(DOMAIN, OLD)})
    entity = HidrateSparkEntity(coordinator, "water_today")
    entity.hass = hass
    with patch.object(entity, "async_on_remove"):
        await entity.async_added_to_hass()
    assert registry.async_get(device.id).model == "PRO"
    assert registry.async_get(device.id).sw_version == "80.18"


async def test_options_flow_uses_real_injected_entry(hass):
    config = entry(hass)
    result = await hass.config_entries.options.async_init(config.entry_id)
    assert result["type"] == "form"
    assert result["step_id"] == "init"
    done = await hass.config_entries.options.async_configure(result["flow_id"],
                                                           {"size_ml": 946})
    assert done["type"] == "create_entry"
    assert config.options["size_ml"] == 946


async def test_changing_the_bottle_size_keeps_every_other_setting(hass):
    """HA replaces entry.options wholesale with whatever the form returns.

    The daily target, the reminder hours and the glow style all live in the
    options, so a size-only form that handed back only the size would silently
    reset every control the moment somebody opened Configure and saved.
    """
    config = entry(hass, options={
        "size_ml": 621, "goal_ml": 2500, "manage_reminders": True,
        "wake": "06:30:00", "light": "pulse",
    })
    result = await hass.config_entries.options.async_init(config.entry_id)
    done = await hass.config_entries.options.async_configure(result["flow_id"],
                                                           {"size_ml": 946})
    assert done["type"] == "create_entry"
    assert config.options == {
        "size_ml": 946, "goal_ml": 2500, "manage_reminders": True,
        "wake": "06:30:00", "light": "pulse",
    }


async def test_options_setup_does_not_use_runner_hardware(hass):
    """Keep real HA flows working on a Linux runner with no USB/BLE access."""
    config = entry(hass)
    with (
        patch("homeassistant.components.usb.system_info.async_get_system_info",
              new=AsyncMock(return_value={"docker": False})),
        patch("btsocket.btmgmt_socket.open",
              side_effect=AssertionError("real Bluetooth socket attempted")) as socket,
    ):
        result = await hass.config_entries.options.async_init(config.entry_id)
    assert result["type"] == "form"
    assert result["step_id"] == "init"
    socket.assert_not_called()


async def test_rediscovery_updates_address_without_reload(hass):
    config = entry(hass)
    assert await async_migrate_entry(hass, config)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "bluetooth"}, data=advert())
    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"
    assert config.data["address"] == NEW
    reload.assert_not_called()


async def test_manual_address_does_not_duplicate_migrated_entry(hass):
    config = entry(hass)
    assert await async_migrate_entry(hass, config)
    with patch("custom_components.hidratespark_bluetooth_proxy.config_flow.async_discovered_service_info",
               return_value=[]):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        done = await hass.config_entries.flow.async_configure(result["flow_id"],
                                                            {"address": OLD, "size_ml": 621})
    assert done["type"] == "abort"
    assert done["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def setup_entry(hass):
    """A fully set up entry, with the BLE loop stubbed out."""
    config = entry(hass)
    assert await async_migrate_entry(hass, config)
    with patch(
        "custom_components.hidratespark_bluetooth_proxy.coordinator.BottleClient.run",
        new_callable=AsyncMock,
    ):
        assert await hass.config_entries.async_setup(config.entry_id)
        await hass.async_block_till_done()
    return config


def entity_id(hass, platform, key):
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{OLD}_{key}")


CONTROLS = {
    "button": ("find", "calibrate_empty", "calibrate_full"),
    "number": ("daily_target", "reminder_interval"),
    "select": ("glow_colour", "glow_style"),
    "switch": ("drink_reminders", "remind_when_on_track"),
    "time": ("reminders_from", "reminders_until"),
}


async def test_every_control_entity_is_created(hass):
    await setup_entry(hass)
    missing = [
        f"{platform}.{key}"
        for platform, keys in CONTROLS.items()
        for key in keys
        if entity_id(hass, platform, key) is None
    ]
    assert not missing


async def test_the_calibrate_buttons_are_hidden_until_switched_on(hass):
    await setup_entry(hass)
    entities = er.async_get(hass)
    for key in ("calibrate_empty", "calibrate_full"):
        assert entities.async_get(entity_id(hass, "button", key)).disabled_by is not None
    assert entities.async_get(entity_id(hass, "button", "find")).disabled_by is None


async def test_reminder_settings_are_editable_while_the_bottle_is_away(hass):
    config = await setup_entry(hass)
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": entity_id(hass, "number", "daily_target"), "value": 2500},
        blocking=True,
    )
    await hass.services.async_call(
        "time", "set_value",
        {"entity_id": entity_id(hass, "time", "reminders_from"), "time": "06:30:00"},
        blocking=True,
    )
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": entity_id(hass, "select", "glow_style"), "option": "pulse"},
        blocking=True,
    )
    await hass.services.async_call(
        "switch", "turn_on",
        {"entity_id": entity_id(hass, "switch", "drink_reminders")},
        blocking=True,
    )
    assert config.options["goal_ml"] == 2500
    assert config.options["wake"] == "06:30:00"
    assert config.options["light"] == "pulse"
    assert config.options["manage_reminders"] is True


async def test_the_controls_that_need_the_bottle_say_so_when_it_is_away(hass):
    await setup_entry(hass)
    for platform, key in (("button", "find"), ("select", "glow_colour")):
        assert hass.states.get(entity_id(hass, platform, key)).state == "unavailable"


async def test_fractional_volumes_are_shown_rounded(hass):
    """Sip volumes became fractional in v0.4.0.

    Without a display precision a day's water reads as something like
    "1487.3684210526317 mL" on the dashboard.
    """
    await setup_entry(hass)
    entities = er.async_get(hass)
    shown = {
        key: entities.async_get(entity_id(hass, "sensor", key))
        .options["sensor"]["suggested_display_precision"]
        for key in ("water_today", "water_lifetime", "last_sip_volume")
    }
    assert shown == {"water_today": 0, "water_lifetime": 0, "last_sip_volume": 1}


def connected_on(hass, config, firmware):
    """A coordinator that believes it is connected to `firmware`."""
    coordinator = HidrateSparkCoordinator(hass, config, OLD, NAME, 621)
    coordinator._connected = True
    coordinator._client = SimpleNamespace(firmware=protocol.Firmware.parse(firmware))
    return coordinator


async def test_firmware_decides_whether_colour_and_calibrate_are_offered(hass):
    """Only some firmware families keep a colour, or take their marks.

    The README and the changelog both promise the control shows as unavailable
    on a bottle that cannot do it, rather than accepting a command the bottle
    would refuse.
    """
    config = entry(hass)
    nordic = connected_on(hass, config, "80.18")   # colour yes, marks yes
    telink = connected_on(hass, config, "104.0")   # colour no
    ancient = connected_on(hass, config, "7.24")   # marks no (calibration is 8+)
    calibrate = next(d for d in BUTTONS if d.key == "calibrate_empty")
    find = next(d for d in BUTTONS if d.key == "find")

    assert HidrateSparkColourSelect(nordic, COLOUR_DESCRIPTION).available
    assert not HidrateSparkColourSelect(telink, COLOUR_DESCRIPTION).available
    assert HidrateSparkButton(nordic, calibrate).available
    assert not HidrateSparkButton(ancient, calibrate).available
    assert HidrateSparkButton(ancient, find).available, "find works on every firmware"


async def test_the_clock_is_resynced_daily_and_the_timer_is_taken_down(hass):
    """The bottle has no clock of its own, so the one we set it drifts."""
    config = entry(hass)
    assert await async_migrate_entry(hass, config)
    coordinator = HidrateSparkCoordinator(hass, config, OLD, NAME, 621)
    with patch("custom_components.hidratespark_bluetooth_proxy.coordinator"
               ".async_track_time_interval") as timer, \
         patch("custom_components.hidratespark_bluetooth_proxy.coordinator.BottleClient.run",
               new_callable=AsyncMock):
        await coordinator.async_start()
        assert timer.call_args.args[1:] == (
            coordinator._async_daily_resync, timedelta(hours=24),
        )
        await coordinator.async_stop()
        timer.return_value.assert_called_once()


async def test_coordinator_registers_and_unsubscribes_matchers(hass):
    config = entry(hass)
    assert await async_migrate_entry(hass, config)
    coordinator = HidrateSparkCoordinator(hass, config, OLD, NAME, 621)
    with patch("custom_components.hidratespark_bluetooth_proxy.coordinator.bluetooth.async_register_callback") as register, \
         patch("custom_components.hidratespark_bluetooth_proxy.coordinator.BottleClient.run", new_callable=AsyncMock):
        await coordinator.async_start()
        assert register.call_count == 2
        await coordinator.async_stop()
        assert register.return_value.call_count == 2
