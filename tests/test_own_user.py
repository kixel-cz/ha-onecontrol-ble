"""Tests for giving Home Assistant its own device user."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.onecontrol_ble import DOMAIN
from custom_components.onecontrol_ble.own_user import (
    APP_USER,
    OWN_USER,
    async_create_own_user,
    async_use_app_user,
    security_to_data,
)
from custom_components.onecontrol_ble.protocol import CMD_ACTION, CMD_SYSTEM_INFO, CMD_USER
from tests.fake_device import FakeDevice
from tests.test_ble_client import OfficialApp, system_info


@pytest.fixture
def entry(hass: HomeAssistant, client, device) -> MockConfigEntry:
    device.handlers[CMD_SYSTEM_INFO] = system_info
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"address": client.address, "action": 0, **security_to_data(client.security)},
    )
    entry.add_to_hass(hass)
    client._on_counter_changed = lambda last_cc: hass.config_entries.async_update_entry(
        entry, data={**entry.data, "last_cc": last_cc}
    )
    return entry


async def test_ha_gets_a_separate_counter(hass, entry, client, device: FakeDevice):
    await async_create_own_user(hass, entry, client)
    assert device.users[1].name == "HA"
    assert all(cmd != CMD_ACTION for cmd, _ in device.executed)

    app_counter = device.counter
    app = OfficialApp(device, last_cc=app_counter)
    for _ in range(3):
        assert await client.open_gate() is True
    assert device.executed_by[-3:] == [1, 1, 1]
    assert device.counter == app_counter

    written = len(device.written)
    assert app.open_gate() is True
    assert app.last_cc == app_counter + 2
    assert len(device.written) == written


async def test_entry_keeps_both_users(hass, entry, client, device):
    app_ltk = entry.data["ltk"]
    await async_create_own_user(hass, entry, client)
    assert entry.data["user_id"] == 1
    assert entry.data["last_cc"] == device.users[1].counter
    assert entry.data[APP_USER]["ltk"] == app_ltk
    assert entry.data[APP_USER]["last_cc"] == device.counter
    assert OWN_USER not in entry.data

    with pytest.raises(HomeAssistantError, match="already"):
        await async_create_own_user(hass, entry, client)


async def test_switching_back_and_reusing_the_user(hass, entry, client, device):
    await async_create_own_user(hass, entry, client)
    await async_use_app_user(hass, entry, client)
    assert entry.data["user_id"] == client.security.user_id == 0
    assert APP_USER not in entry.data
    assert await client.open_gate() is True
    assert device.executed_by[-1] == 0

    await async_create_own_user(hass, entry, client)
    assert client.security.user_id == 1
    assert len(device.users) == 2
    assert await client.open_gate() is True


async def test_user_deleted_in_the_app_is_replaced(hass, entry, client, device):
    await async_create_own_user(hass, entry, client)
    await async_use_app_user(hass, entry, client)
    device.users[1] = type(device.app_user)(bytes(16), name="+420123456789")
    await async_create_own_user(hass, entry, client)
    assert client.security.user_id == 2


async def test_use_app_user_without_own_user(hass, entry, client):
    with pytest.raises(HomeAssistantError, match="already"):
        await async_use_app_user(hass, entry, client)


async def assert_app_user_still_active(entry, client, device) -> None:
    assert entry.data["user_id"] == client.security.user_id == 0
    assert APP_USER not in entry.data
    assert await client.open_gate() is True


async def test_session_lost_on_disconnect_keeps_current_user(hass, entry, client, device):
    device.sessions_survive = False
    with pytest.raises(HomeAssistantError, match="keeping the current one"):
        await async_create_own_user(hass, entry, client)
    await assert_app_user_still_active(entry, client, device)

    # The key was stored, so the next attempt does not take another slot
    device.sessions_survive = True
    await async_create_own_user(hass, entry, client)
    assert len(device.users) == 2


async def test_user_without_permission_is_not_used(hass, entry, client, device):
    device.new_user_type = 0
    with pytest.raises(HomeAssistantError, match="not allowed to open"):
        await async_create_own_user(hass, entry, client)
    await assert_app_user_still_active(entry, client, device)


async def test_no_free_slot(hass, entry, client, device):
    device.max_users = 1
    with pytest.raises(HomeAssistantError, match="no free user slot"):
        await async_create_own_user(hass, entry, client)
    assert OWN_USER not in entry.data
    await assert_app_user_still_active(entry, client, device)


async def test_key_survives_connection_loss(hass, entry, client, device):
    original = FakeDevice.write_gatt_char

    async def write(self, uuid, data, response=True):
        if len(self.users) == 2:
            raise OSError("connection lost")
        await original(self, uuid, data, response)

    with patch.object(FakeDevice, "write_gatt_char", write):
        with pytest.raises(HomeAssistantError):
            await async_create_own_user(hass, entry, client)
    assert entry.data[OWN_USER]["ltk"] == device.users[1].ltk.hex()
    await assert_app_user_still_active(entry, client, device)


async def test_key_survives_failed_disconnect(hass, entry, client, device):
    original = FakeDevice.__aexit__

    async def disconnect(self, *args):
        await original(self, *args)
        if len(self.users) == 2 and self.connections == 1:
            raise OSError("disconnect failed")

    with patch.object(FakeDevice, "__aexit__", disconnect):
        await async_create_own_user(hass, entry, client)
    assert client.security.user_id == 1
    assert client.security.ltk == device.users[1].ltk


async def test_never_connects_twice_at_once(hass, entry, client, device):
    await asyncio.gather(
        async_create_own_user(hass, entry, client), client.fetch_all(), client.open_gate()
    )
    assert client.security.user_id == 1
    assert entry.data[APP_USER]["last_cc"] == device.counter


async def test_delete_that_needs_the_pin_is_a_failure(client, device):
    device.handlers[CMD_USER] = lambda _: b"\x00" + bytes(8)
    assert await client.delete_user(1) is False


async def test_refused_name_does_not_prevent_reuse(hass, entry, client, device, caplog):
    original = FakeDevice.handle_user_command
    device.handlers[CMD_USER] = lambda pt: b"\x01" if pt[0] == 0x04 else original(device, pt)
    await async_create_own_user(hass, entry, client)
    assert device.users[1].name == "NONAME"
    assert "could not be named" in caplog.text

    await async_use_app_user(hass, entry, client)
    device.handlers[CMD_USER] = device.handle_user_command
    await async_create_own_user(hass, entry, client)
    assert len(device.users) == 2
    assert device.users[1].name == "HA"
