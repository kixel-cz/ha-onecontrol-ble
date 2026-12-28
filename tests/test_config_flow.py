"""Tests for the setup with the device PIN."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import AbortFlow, FlowResultType
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.onecontrol_ble.config_flow import DOMAIN, OneControlConfigFlow
from custom_components.onecontrol_ble.own_user import async_create_own_user
from custom_components.onecontrol_ble.protocol import CMD_SYSTEM_INFO
from tests.test_ble_client import system_info

FLOW = "custom_components.onecontrol_ble.config_flow"
ADDRESS = "AA:BB:CC:DD:EE:FF"


@pytest.fixture
def flow(hass: HomeAssistant, client, device):
    device.handlers[CMD_SYSTEM_INFO] = system_info
    flow = OneControlConfigFlow()
    flow.hass, flow.handler, flow.flow_id = hass, DOMAIN, "test"
    flow.context = {"source": "user"}
    flow._discovered_address = ADDRESS
    with (
        patch(f"{FLOW}.async_ble_device_from_address", return_value=object()),
        # Reuse the connection of the client fixture, which reaches the simulated device
        patch(f"{FLOW}.SoloMiniClient", lambda address, security, **_: client.for_user(security)),
    ):
        yield flow


async def test_pin_is_offered_first(flow):
    result = await flow.async_step_keys()
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["pin", "mitm"]


async def test_setup_with_pin(hass, flow, client, device):
    result = await flow.async_step_pin()
    assert [str(key) for key in result["data_schema"].schema] == ["pin"]

    result = await flow.async_step_pin({"pin": device.pin})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data["address"] == ADDRESS
    assert data["user_id"] == 1
    assert data["last_cc"] == device.users[1].counter
    assert device.users[1].name == "HA"
    assert device.pin not in str(data)

    # The entry has its own counter already
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    with pytest.raises(HomeAssistantError, match="already"):
        await async_create_own_user(hass, entry, client)
    assert len(device.users) == 2


async def test_manual_address(flow, device):
    flow._discovered_address = ""
    result = await flow.async_step_pin()
    assert [str(key) for key in result["data_schema"].schema] == ["address", "pin"]
    result = await flow.async_step_pin({"address": ADDRESS.lower(), "pin": device.pin})
    assert result["data"]["address"] == ADDRESS


@pytest.mark.parametrize("pin", ["", "1234", "1234567a", "123456789", "²²²²²²²²"])
async def test_malformed_pin_is_not_sent(flow, device, pin):
    result = await flow.async_step_pin({"pin": pin})
    assert result["errors"] == {"pin": "invalid_pin"}
    assert device.connections == 0


async def test_wrong_pin(flow, device):
    result = await flow.async_step_pin({"pin": "99999999"})
    assert result["errors"] == {"pin": "wrong_pin"}
    assert device.pin_attempts == 1
    result = await flow.async_step_pin({"pin": device.pin})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_no_free_slot(flow, device):
    device.max_users = 1
    result = await flow.async_step_pin({"pin": device.pin})
    assert result["errors"] == {"base": "no_free_slot"}


async def test_out_of_range(flow, device):
    with patch(f"{FLOW}.async_ble_device_from_address", return_value=None):
        result = await flow.async_step_pin({"pin": device.pin})
    assert result["errors"] == {"base": "cannot_connect"}


async def test_failed_check_does_not_pair_again(flow, device):
    device.handlers[CMD_SYSTEM_INFO] = lambda _: b"\x01"
    result = await flow.async_step_pin({"pin": device.pin})
    assert result["errors"] == {"base": "verification_failed"}

    device.handlers[CMD_SYSTEM_INFO] = system_info
    result = await flow.async_step_pin({"pin": device.pin})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert device.pin_attempts == 1
    assert len(device.users) == 2


async def test_configured_device_is_not_paired_again(hass, flow, device):
    MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS).add_to_hass(hass)
    with pytest.raises(AbortFlow):
        await flow.async_step_pin({"pin": device.pin})
    assert device.connections == 0


def test_every_error_is_translated():
    root = Path(__file__).parent.parent / "custom_components/onecontrol_ble"
    keys = {
        "invalid_pin",
        "wrong_pin",
        "no_free_slot",
        "cannot_connect",
        "pairing_failed",
        "verification_failed",
    }
    for name in ("strings.json", "translations/en.json", "translations/cs.json"):
        config = json.loads((root / name).read_text())["config"]
        assert keys <= set(config["error"])
        assert set(config["step"]["keys"]["menu_options"]) == {"pin", "mitm"}
