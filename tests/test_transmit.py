"""Tests for remote cloning and learning."""

from __future__ import annotations

from custom_components.onecontrol_ble.protocol import CMD_ACTION


class TestCloneRemote:
    async def test_returns_slot(self, client, device):
        device.handlers[CMD_ACTION] = lambda _: b"\x00\x03"
        assert await client.clone_remote(action=1) == 3
        assert device.executed == [(CMD_ACTION, b"\x02\x01")]

    async def test_refused(self, client, device):
        device.handlers[CMD_ACTION] = lambda _: b"\x01"
        assert await client.clone_remote() is None

    async def test_connection_error(self, client, device):
        device.start_notify = None
        assert await client.clone_remote() is None


class TestScanner:
    async def test_full_flow(self, client, device):
        device.handlers[CMD_ACTION] = lambda _: b"\x00"
        assert await client.start_scanner() is True
        assert await client.confirm_scanner() is True
        assert await client.complete_scanner() is True
        assert await client.undo_scanner() is True
        assert [plaintext[0] for _, plaintext in device.executed] == [0x0C, 0x0D, 0x0E, 0x0F]

    async def test_refused(self, client, device):
        device.handlers[CMD_ACTION] = lambda _: b"\x01"
        assert await client.start_scanner() is False
