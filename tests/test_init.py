"""Tests for the config entry setup."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.onecontrol_ble import (
    DOMAIN,
    RETRY_INTERVAL,
    SCAN_INTERVAL,
    async_setup_entry,
)
from custom_components.onecontrol_ble.protocol import CMD_SYSTEM_INFO, CMD_USER
from tests.conftest import TEST_LTK, TEST_SESSION_ID, TEST_SESSION_KEY
from tests.test_ble_client import no_users, system_info

INTEGRATION = "custom_components.onecontrol_ble"


async def test_counter_is_stored_and_polling_adapts(hass: HomeAssistant, device) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "address": "AA:BB:CC:DD:EE:FF",
            "ltk": TEST_LTK,
            "session_key": TEST_SESSION_KEY,
            "session_id": TEST_SESSION_ID,
            "last_cc": 100,
        },
    )
    entry.add_to_hass(hass)
    device.handlers = {CMD_SYSTEM_INFO: system_info, CMD_USER: no_users}

    with (
        patch(f"{INTEGRATION}.async_ble_device_from_address", return_value=None),
        patch(f"{INTEGRATION}.async_register_callback", return_value=lambda: None),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
    ):
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][f"{entry.entry_id}_coordinator"]
    assert coordinator.data["serial"] == 28524
    assert coordinator.update_interval == SCAN_INTERVAL
    assert entry.data["last_cc"] == device.counter == 104

    device.handlers[CMD_SYSTEM_INFO] = lambda _: None
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert coordinator.update_interval == RETRY_INTERVAL
    assert entry.data["last_cc"] == 105

    await coordinator.async_shutdown()


async def test_own_user_services(hass: HomeAssistant, device) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "address": "AA:BB:CC:DD:EE:FF",
            "ltk": TEST_LTK,
            "session_key": TEST_SESSION_KEY,
            "session_id": TEST_SESSION_ID,
        },
    )
    entry.add_to_hass(hass)
    device.handlers[CMD_SYSTEM_INFO] = system_info
    call = {"config_entry_id": entry.entry_id}

    with (
        patch(f"{INTEGRATION}.async_ble_device_from_address", return_value=None),
        patch(f"{INTEGRATION}.async_register_callback", return_value=lambda: None),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
    ):
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done()

    await hass.services.async_call(DOMAIN, "create_own_user", call, blocking=True)
    assert entry.data["user_id"] == 1
    await hass.services.async_call(DOMAIN, "use_app_user", call, blocking=True)
    assert entry.data["user_id"] == 0

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "use_app_user", {"config_entry_id": "unknown"}, blocking=True
        )
    await hass.data[DOMAIN][f"{entry.entry_id}_coordinator"].async_shutdown()
