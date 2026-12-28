"""Tests for reading and managing users."""

from __future__ import annotations

import struct

from custom_components.onecontrol_ble.protocol import CMD_SYSTEM_INFO, CMD_USER
from tests.test_ble_client import system_info


def user_record(uid: int, utype: int, name: str, start: int = 0) -> bytes:
    record = bytearray(22)
    struct.pack_into("<H", record, 0, uid)
    record[2] = utype
    record[6] = 1 if utype == 0 else 0  # actions_mask
    record[7] = 0x7F if utype == 0 else 0  # day_mask
    struct.pack_into("<I", record, 16, start)
    return bytes(record) + name.encode() + b"\x00"


def serve_users(device, *records: bytes) -> None:
    def handler(plaintext: bytes) -> bytes:
        assert plaintext[0] == 0x03
        offset = int.from_bytes(plaintext[1:3], "little")
        return b"\x00" + records[offset] if offset < len(records) else b"\x02"

    device.handlers = {CMD_SYSTEM_INFO: system_info, CMD_USER: handler}


async def test_users_are_listed(client, device):
    serve_users(
        device, user_record(0, 1, "+420123456789"), user_record(1, 0, "guest", start=1625135983)
    )
    admin, guest = (await client.fetch_all())["users"]
    assert (admin["uid"], admin["type"], admin["name"]) == (0, 1, "+420123456789")
    assert admin["start_date"] is None
    assert (guest["uid"], guest["type"], guest["name"]) == (1, 0, "guest")
    assert (guest["actions_mask"], guest["day_mask"]) == (1, 0x7F)
    assert guest["start_date"] == "2021-07-01"


async def test_counter_moved_while_listing(client, device):
    serve_users(device, user_record(0, 1, "admin"))
    device.counter = 900
    assert len((await client.fetch_all())["users"]) == 1
    assert client.security.last_cc == device.counter


async def test_add_user(client, device):
    device.handlers[CMD_USER] = lambda _: b"\x00\x02\x00" + bytes(range(16))
    assert await client.add_user() == {"uid": 2, "ltk": bytes(range(16)).hex().upper()}


async def test_delete_and_rename_user(client, device):
    device.handlers[CMD_USER] = lambda _: b"\x00"
    assert await client.delete_user(2) is True
    assert await client.set_user_name(2, "Home Assistant") is True
    assert device.executed == [(CMD_USER, b"\x06\x02\x00"), (CMD_USER, b"\x04\x02\x00Home")]
