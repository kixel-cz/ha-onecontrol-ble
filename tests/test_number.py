"""Tests for the opening time in milliseconds."""

from __future__ import annotations

import logging

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.onecontrol_ble import DOMAIN
from custom_components.onecontrol_ble.number import SoloMiniOpeningTime
from custom_components.onecontrol_ble.protocol import CMD_ACTION, CMD_SYSTEM_INFO
from tests.test_ble_client import system_info


@pytest.fixture
def stored(device) -> dict:
    """Opening time kept by the device, laid out as in GetActionInfoRequest.java."""
    stored = {"time": 800, "read_only": False}

    def handle_action(plaintext: bytes) -> bytes:
        if plaintext[0] == 0x07:
            if not stored["read_only"]:
                stored["time"] = int.from_bytes(plaintext[2:4], "little")
            return b"\x00\x00"
        assert plaintext == b"\x0b\x00"
        remote = bytes([1, 4, 0, 0]) + (43377).to_bytes(4, "little") + b"\x00"
        return b"\x00" + remote + stored["time"].to_bytes(2, "little") + b"\x00gate"

    device.handlers[CMD_ACTION] = handle_action
    device.handlers[CMD_SYSTEM_INFO] = system_info
    return stored


@pytest.fixture
async def number(hass: HomeAssistant, client, stored) -> SoloMiniOpeningTime:
    entry = MockConfigEntry(domain=DOMAIN, data={"address": client.address})
    coordinator = DataUpdateCoordinator(
        hass, logging.getLogger(__name__), name="test", config_entry=None
    )
    coordinator.async_set_updated_data(await client.fetch_all())
    return SoloMiniOpeningTime(coordinator, client, entry)


async def test_value_is_read_from_the_device(number):
    assert number.native_value == 800
    assert number.native_unit_of_measurement == "ms"


@pytest.mark.parametrize("value", [0, 100, 1000, 10000])
async def test_set_in_milliseconds(number, device, stored, value):
    await number.async_set_native_value(float(value))
    sent = [pt for cmd, pt in device.executed if cmd == CMD_ACTION and pt[0] == 0x07]
    assert sent == [b"\x07\x00" + value.to_bytes(2, "little")]
    assert stored["time"] == number.native_value == value
    assert number.coordinator.data["serial"]


async def test_value_meant_as_seconds_is_rejected(number, stored):
    with pytest.raises(ServiceValidationError, match="milliseconds"):
        await number.async_set_native_value(5)
    assert stored["time"] == 800


async def test_ignored_value_is_reported(number, stored):
    stored["read_only"] = True
    with pytest.raises(HomeAssistantError, match="kept an opening time of 800 ms"):
        await number.async_set_native_value(1000)
    assert number.native_value == 800


async def test_refused(number, device):
    device.handlers[CMD_ACTION] = lambda _: b"\x08"
    with pytest.raises(HomeAssistantError, match="0x08"):
        await number.async_set_native_value(1000)
    assert number.native_value == 800


async def test_unreadable_time_does_not_break_the_sensors(client, device, stored):
    device.handlers[CMD_ACTION] = lambda _: b"\x08"
    data = await client.fetch_all()
    assert data["opening_time"] is None
    assert data["serial"]
