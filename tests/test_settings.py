"""Tests for set_device_name and set_dst."""

from __future__ import annotations

import pytest

from custom_components.onecontrol_ble.protocol import CMD_SETTINGS


async def test_set_device_name(client, device):
    assert await client.set_device_name("test") is True
    assert device.executed == [(CMD_SETTINGS, b"\x02test")]


async def test_set_device_name_truncates_to_4(client, device):
    assert await client.set_device_name("toolongname") is True
    assert device.executed == [(CMD_SETTINGS, b"\x02tool")]
    assert len(device.written[0]) <= 20


@pytest.mark.parametrize("enabled", [True, False])
async def test_set_dst(client, device, enabled):
    assert await client.set_dst(enabled) is True
    assert device.executed == [(CMD_SETTINGS, bytes([0x03, enabled]))]


async def test_refused(client, device):
    device.handlers[CMD_SETTINGS] = lambda _: b"\x01"
    assert await client.set_device_name("test") is False
    assert await client.set_dst(True) is False


async def test_no_response(client, device):
    device.handlers[CMD_SETTINGS] = lambda _: None
    assert await client.set_dst(True) is False
