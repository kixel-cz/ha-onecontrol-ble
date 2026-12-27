"""Number entity for SoloMini BLE."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator

from .ble_client import SoloMiniClient

DOMAIN = "onecontrol_ble"
MIN_OPENING_TIME_MS = 100


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    client: SoloMiniClient = hass.data[DOMAIN][entry.entry_id]
    coordinator = hass.data[DOMAIN][f"{entry.entry_id}_coordinator"]
    async_add_entities([SoloMiniOpeningTime(coordinator, client, entry)])


class SoloMiniOpeningTime(CoordinatorEntity[DataUpdateCoordinator[dict]], NumberEntity):
    """How long the remote signal is transmitted when the gate is opened."""

    _attr_has_entity_name = True
    _attr_name = "Opening time"
    _attr_icon = "mdi:timer"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0
    _attr_native_max_value = 10000
    _attr_native_step = 100
    _attr_native_unit_of_measurement = UnitOfTime.MILLISECONDS
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: DataUpdateCoordinator[dict],
        client: SoloMiniClient,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._client = client
        self._attr_unique_id = (
            f"onecontrol_{entry.data['address'].replace(':', '').lower()}_opening_time"
        )
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, entry.data["address"])},
        )

    @property
    def native_value(self) -> int | None:
        return (self.coordinator.data or {}).get("opening_time")

    async def async_set_native_value(self, value: float) -> None:
        time_ms = int(value)
        if 0 < time_ms < MIN_OPENING_TIME_MS:
            # Probably meant as seconds; such a short signal does not open the gate
            raise ServiceValidationError(
                f"Opening time is in milliseconds, use 0 or at least {MIN_OPENING_TIME_MS}"
            )
        try:
            actual = await self._client.set_opening_time(time_ms)
        except Exception as e:
            raise HomeAssistantError(
                f"Failed to set the opening time: {e or type(e).__name__}"
            ) from e
        self.coordinator.async_set_updated_data(
            {**(self.coordinator.data or {}), "opening_time": actual}
        )
        if actual != time_ms:
            raise HomeAssistantError(f"The device kept an opening time of {actual} ms")
