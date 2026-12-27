"""BLE client tests: counter handling, opening the gate and reading the device."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.onecontrol_ble.ble_client import (
    ProtocolError,
    SessionRejectedError,
    SoloMiniClient,
)
from custom_components.onecontrol_ble.protocol import (
    CMD_ACTION,
    CMD_SYSTEM_INFO,
    CMD_USER,
    STATUS_WRONG_CC,
    build_command,
    decrypt_response,
    parse_mitm_log,
    response_cc,
)
from tests.fake_device import FakeDevice

OPEN = (CMD_ACTION, b"\x01\x00")
SYSTEM_INFO = (
    b"\x00" + bytes([0x6C, 0x6F, 0, 0, 0x33, 0x0A, 1, 0, 6, 0]) + bytes(4) + b"\x11\x01\x00"
)


def system_info(_: bytes) -> bytes:
    return SYSTEM_INFO + b"test\x00"


def no_users(_: bytes) -> bytes:
    return b"\x02"


class OfficialApp:
    """Counter handling of the Android app (ControlSecurityRequest.java, d9/j.java)."""

    def __init__(self, device: FakeDevice, last_cc: int) -> None:
        self.device = device
        self.last_cc = last_cc

    def open_gate(self) -> bool:
        while True:
            packet = build_command(
                self.device.session_key,
                self.device.session_id,
                self.last_cc,
                0,
                CMD_ACTION,
                b"\x01\x00",
            )
            self.last_cc += 1
            response = self.device.process(packet)[0][2:]
            if len(response) == 2 or response_cc(response) <= self.last_cc:
                return False
            self.last_cc = response_cc(response)
            result = decrypt_response(self.device.session_key, self.device.session_id, response)
            assert result is not None
            if result[0] != STATUS_WRONG_CC:
                return result[0] == 0


class TestCounter:
    async def test_only_the_command_is_sent(self, client, device):
        """No StartSession and no probe: the app does not send them either."""
        assert await client.open_gate() is True
        assert device.executed == [OPEN]
        assert len(device.written) == 1
        assert client.security.last_cc == device.counter == 102

    async def test_counter_behind_is_adopted(self, client, device):
        device.counter = 5000
        assert await client.open_gate() is True
        assert device.executed == [OPEN]
        assert len(device.written) == 2
        assert client.security.last_cc == device.counter

    async def test_counter_above_16_bits(self, client, device):
        device.counter = 70000
        assert await client.open_gate() is True
        assert client.security.last_cc == device.counter > 0xFFFF

    async def test_counter_ahead_is_resynced(self, client, device):
        device.counter = 10
        device.max_ahead = 5
        assert await client.open_gate() is True
        assert [cmd for cmd, _ in device.executed] == [CMD_ACTION]
        assert client.security.last_cc == device.counter

    async def test_foreign_session_is_rejected(self, client, device):
        device.session_key = bytes(16)
        with pytest.raises(SessionRejectedError):
            await client.fetch_all()
        assert client.security.last_cc == 101

    async def test_foreign_session_does_not_open(self, client, device):
        device.session_key = bytes(16)
        assert await client.open_gate() is False
        assert device.executed == []

    async def test_app_and_ha_take_turns(self, client, device):
        app = OfficialApp(device, last_cc=client.security.last_cc)
        for _ in range(3):
            assert await client.open_gate() is True
            assert app.open_gate() is True
        assert device.executed == [OPEN] * 6

    async def test_app_works_after_many_ha_requests(self, client, device):
        app = OfficialApp(device, last_cc=client.security.last_cc)
        device.handlers = {CMD_SYSTEM_INFO: system_info, CMD_USER: no_users}
        for _ in range(50):
            await client.fetch_all()
        assert app.open_gate() is True

    async def test_change_is_reported_once_per_connection(self, client, device):
        report = MagicMock()
        client._on_counter_changed = report
        device.counter = 200
        await client.open_gate()
        report.assert_called_once_with(device.counter)

    async def test_change_is_reported_after_failure(self, client, device):
        report = MagicMock()
        client._on_counter_changed = report
        device.handlers[CMD_ACTION] = lambda _: None
        await client.open_gate()
        report.assert_called_once_with(101)


class TestOpenGate:
    async def test_battery_is_read_from_the_response(self, client, device):
        device.handlers[CMD_ACTION] = lambda _: b"\x00\x05\x33\x0a"
        assert await client.open_gate() is True
        assert client.security.battery_raw == 2611

    @pytest.mark.parametrize("status", [0x07, 0x08, 0x01])
    async def test_refused(self, client, device, status):
        device.handlers[CMD_ACTION] = lambda _: bytes([status])
        assert await client.open_gate() is False
        assert len(device.executed) == 1

    async def test_unconfirmed_command_is_not_repeated(self, client, device):
        device.handlers[CMD_ACTION] = lambda _: None
        assert await client.open_gate() is False
        assert device.executed == [OPEN]

    async def test_failed_disconnect_does_not_open_again(self, client, device):
        with patch.object(FakeDevice, "__aexit__", side_effect=OSError("disconnect failed")):
            assert await client.open_gate() is True
        assert device.executed == [OPEN]

    async def test_second_open_is_ignored(self, client, device):
        results = await asyncio.gather(client.open_gate(), client.open_gate())
        assert sorted(results) == [False, True]
        assert device.executed == [OPEN]

    async def test_open_waits_for_running_poll(self, client, device):
        device.handlers = {CMD_SYSTEM_INFO: system_info, CMD_USER: no_users}
        _, opened = await asyncio.gather(client.fetch_all(), client.open_gate())
        assert opened is True
        assert device.executed[-1] == OPEN
        assert client.security.last_cc == device.counter

    async def test_connection_error_retries(self, security):
        connection = MagicMock()
        connection.__aenter__ = AsyncMock(side_effect=OSError("BLE connection failed"))
        connection.__aexit__ = AsyncMock(return_value=False)
        client = SoloMiniClient(address="AA:BB:CC:DD:EE:FF", security=security)
        with (
            patch(
                "custom_components.onecontrol_ble.ble_client.BleakClient",
                return_value=connection,
            ),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            assert await client.open_gate() is False
        assert connection.__aenter__.call_count == 3
        assert security.last_cc == 100


class TestFetchAll:
    async def test_single_connection(self, client, device):
        device.handlers = {CMD_SYSTEM_INFO: system_info, CMD_USER: no_users}
        data = await client.fetch_all()
        assert data["serial"] == 28524
        assert data["battery_raw"] == client.security.battery_raw == 2611
        assert data["name"] == "test"
        assert data["users"] == []
        assert device.connections == 1

    async def test_user_failure_keeps_system_info(self, client, device):
        device.handlers = {CMD_SYSTEM_INFO: system_info, CMD_USER: lambda _: None}
        data = await client.fetch_all()
        assert data["serial"] == 28524
        assert "users" not in data

    async def test_bad_system_info_raises(self, client, device):
        device.handlers[CMD_SYSTEM_INFO] = lambda _: b"\x01"
        with pytest.raises(ProtocolError):
            await client.fetch_all()


class TestSetBleDevice:
    def test_set_ble_device(self, client):
        assert client.ble_device is None
        mock_device = MagicMock()
        client.set_ble_device(mock_device)
        assert client.ble_device is mock_device


class TestParseMitmLog:
    def test_parses_all_fields(self):
        log = (
            '"ltk":"AABBCCDDAABBCCDDAABBCCDDAABBCCDD"'
            '"sessionKey":"11223344112233441122334411223344"'
            '"sessionID":"5566778855667788"'
            '"lastCC":42'
        )
        result = parse_mitm_log(log)
        assert result["ltk"] == "AABBCCDDAABBCCDDAABBCCDDAABBCCDD"
        assert result["session_key"] == "11223344112233441122334411223344"
        assert result["session_id"] == "5566778855667788"
        assert result["last_cc"] == 42

    def test_empty_log(self):
        assert parse_mitm_log("") == {}

    def test_partial_log(self):
        result = parse_mitm_log('"ltk":"AABB"')
        assert result.get("ltk") == "AABB"
        assert "session_key" not in result

    def test_uppercase_output(self):
        result = parse_mitm_log('"ltk":"aabbccdd"')
        assert result["ltk"] == "AABBCCDD"
