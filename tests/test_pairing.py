"""Tests for pairing with the device PIN."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from custom_components.onecontrol_ble.ble_client import (
    NoFreeSlotError,
    ProtocolError,
    SoloMiniClient,
    WrongPinError,
)
from custom_components.onecontrol_ble.protocol import (
    CMD_SYSTEM_INFO,
    SecurityData,
    assemble_fragments,
    build_tlv,
    pin_response,
    split_packet,
)
from tests.fake_device import FakeDevice
from tests.test_ble_client import OfficialApp, system_info


@pytest.fixture
def unpaired(client, device) -> SoloMiniClient:
    device.handlers[CMD_SYSTEM_INFO] = system_info
    return client.for_user(SecurityData(bytes(16), bytes(16), bytes(8)))


async def test_pairs_as_a_new_user(unpaired, device: FakeDevice):
    app = OfficialApp(device, last_cc=device.counter)
    app_counter = device.counter
    user = await unpaired.pair(device.pin)
    assert user.user_id == 1
    assert (user.ltk, user.session_key) == (device.users[1].ltk, device.users[1].session_key)
    assert device.connections == 1

    client = unpaired.for_user(user)
    await client.verify_session()
    assert await client.open_gate() is True
    assert device.executed_by == [1, 1]
    assert device.counter == app_counter
    assert app.open_gate() is True


async def test_wrong_pin_is_tried_once(unpaired, device):
    with pytest.raises(WrongPinError):
        await unpaired.pair("99999999")
    assert device.pin_attempts == 1
    assert len(device.users) == 1


async def test_no_free_slot(unpaired, device):
    device.max_users = 1
    with pytest.raises(NoFreeSlotError):
        await unpaired.pair(device.pin)


async def test_refused_before_the_pin(unpaired, device):
    with patch.object(FakeDevice, "_security", return_value=b"\x01"), pytest.raises(ProtocolError):
        await unpaired.pair(device.pin)
    assert device.pin_attempts == 0


async def test_key_survives_failed_disconnect(unpaired, device):
    original = FakeDevice.__aexit__

    async def disconnect(self, *args):
        await original(self, *args)
        raise OSError("disconnect failed")

    with patch.object(FakeDevice, "__aexit__", disconnect):
        user = await unpaired.pair(device.pin)
    assert user.ltk == device.users[1].ltk


def test_pin_response_uses_little_endian_pin():
    # SHA256(00..07 || 4e 61 bc 00), PIN 12345678 = 0x00BC614E
    import hashlib

    expected = hashlib.sha256(bytes(range(8)) + bytes.fromhex("4e61bc00")).digest()
    assert pin_response(bytes(range(8)), "12345678") == expected


@pytest.mark.parametrize(("length", "parts"), [(18, 1), (19, 2), (32, 2), (66, 5)])
def test_split_packet(length, parts):
    payload = bytes(range(length))
    packets = split_packet(build_tlv(payload))
    assert len(packets) == parts
    assert all(len(packet) <= 20 for packet in packets)
    assert assemble_fragments(packets) == payload
