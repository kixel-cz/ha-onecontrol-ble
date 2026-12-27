"""1Control SoloMini BLE integration for Home Assistant."""

from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_register_callback,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .ble_client import SoloMiniClient
from .own_user import async_create_own_user, async_use_app_user, security_from_data

_LOGGER = logging.getLogger(__name__)
DOMAIN = "onecontrol_ble"
PLATFORMS = ["button", "cover", "number", "sensor", "switch", "text"]
# Every request moves the packet counter shared with the official app, so poll sparingly
SCAN_INTERVAL = timedelta(hours=12)
RETRY_INTERVAL = timedelta(hours=1)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})

    address = entry.data["address"]
    ble_device = async_ble_device_from_address(hass, address, connectable=True)

    @callback
    def _save_counter(last_cc: int) -> None:
        hass.config_entries.async_update_entry(entry, data={**entry.data, "last_cc": last_cc})

    client = SoloMiniClient(
        address=address,
        security=security_from_data(entry.data),
        action=entry.data.get("action", 0),
        ble_device=ble_device,
        on_counter_changed=_save_counter,
    )

    async def _fetch_all() -> dict:
        try:
            data = await client.fetch_all()
        except Exception as e:
            coordinator.update_interval = RETRY_INTERVAL
            raise UpdateFailed(f"Failed to read the device: {e or type(e).__name__}") from e
        coordinator.update_interval = SCAN_INTERVAL
        return data

    coordinator: DataUpdateCoordinator[dict] = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=f"onecontrol_{address}",
        update_method=_fetch_all,
        update_interval=SCAN_INTERVAL,
    )

    hass.data[DOMAIN][entry.entry_id] = client
    hass.data[DOMAIN][f"{entry.entry_id}_coordinator"] = coordinator
    hass.data[DOMAIN][f"{entry.entry_id}_users_coordinator"] = coordinator

    @callback
    def _async_update_ble(
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        client.set_ble_device(service_info.device)
        _LOGGER.debug("BLE device updated: %s", service_info.address)

    entry.async_on_unload(
        async_register_callback(
            hass,
            _async_update_ble,
            BluetoothCallbackMatcher(address=address),
            BluetoothScanningMode.ACTIVE,
        )
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    hass.async_create_task(coordinator.async_request_refresh())

    from homeassistant.core import ServiceCall

    async def handle_add_user(call: ServiceCall) -> None:
        entry_id = call.data["config_entry_id"]
        c: SoloMiniClient = hass.data[DOMAIN].get(entry_id)
        if not c:
            return
        result = await c.add_user()  # type: ignore[attr-defined]
        if result:
            _LOGGER.warning(
                "User added: uid=%d, ltk=%s (save this LTK!)", result["uid"], result["ltk"]
            )
            uc = hass.data[DOMAIN].get(f"{entry_id}_coordinator")
            if uc:
                await uc.async_request_refresh()

    async def handle_delete_user(call: ServiceCall) -> None:
        entry_id = call.data["config_entry_id"]
        uid = int(call.data["uid"])
        c: SoloMiniClient = hass.data[DOMAIN].get(entry_id)
        if not c:
            return
        ok = await c.delete_user(uid)  # type: ignore[attr-defined]
        _LOGGER.info("Delete user uid=%d: %s", uid, "OK" if ok else "FAILED")
        if ok:
            uc = hass.data[DOMAIN].get(f"{entry_id}_coordinator")
            if uc:
                await uc.async_request_refresh()

    async def handle_set_user_name(call: ServiceCall) -> None:
        entry_id = call.data["config_entry_id"]
        uid = int(call.data["uid"])
        name = str(call.data["name"])
        c: SoloMiniClient = hass.data[DOMAIN].get(entry_id)
        if not c:
            return
        ok = await c.set_user_name(uid, name)  # type: ignore[attr-defined]
        _LOGGER.info("Set user name uid=%d name=%s: %s", uid, name, "OK" if ok else "FAILED")
        if ok:
            uc = hass.data[DOMAIN].get(f"{entry_id}_coordinator")
            if uc:
                await uc.async_request_refresh()

    def get_entry_and_client(call: ServiceCall) -> tuple[ConfigEntry, SoloMiniClient]:
        entry_id = call.data["config_entry_id"]
        target = hass.config_entries.async_get_entry(entry_id)
        c = hass.data[DOMAIN].get(entry_id)
        if target is None or c is None:
            raise ServiceValidationError(f"SoloMini entry {entry_id} is not loaded")
        return target, c

    async def handle_create_own_user(call: ServiceCall) -> None:
        target, c = get_entry_and_client(call)
        await async_create_own_user(hass, target, c)
        await hass.data[DOMAIN][f"{target.entry_id}_coordinator"].async_request_refresh()

    async def handle_use_app_user(call: ServiceCall) -> None:
        await async_use_app_user(hass, *get_entry_and_client(call))

    hass.services.async_register(DOMAIN, "create_own_user", handle_create_own_user)
    hass.services.async_register(DOMAIN, "use_app_user", handle_use_app_user)
    hass.services.async_register(DOMAIN, "add_user", handle_add_user)
    hass.services.async_register(DOMAIN, "delete_user", handle_delete_user)
    hass.services.async_register(DOMAIN, "set_user_name", handle_set_user_name)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
