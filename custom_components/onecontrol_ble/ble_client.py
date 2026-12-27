"""1Control SoloMini RE — BLE client."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    establish_connection,
)

from .protocol import (
    CMD_ACTION,
    CMD_SECURITY,
    CMD_SETTINGS,
    CMD_SYSTEM_INFO,
    CMD_USER,
    MIN_RESPONSE_LEN,
    RX_CHAR_UUID,
    STATUS_DATE_NOT_SET,
    STATUS_NO_MORE_USERS,
    STATUS_OK,
    STATUS_UNAUTHORIZED,
    STATUS_WRONG_CC,
    TX_CHAR_UUID,
    SecurityData,
    assemble_fragments,
    build_command,
    build_start_session,
    decrypt_response,
    derive_session,
    is_session_error,
    parse_opening_time,
    parse_system_info,
    parse_user,
    response_cc,
)

_LOGGER = logging.getLogger(__name__)
CONNECT_TIMEOUT = 20.0
CONNECT_SETTLE_TIME = 0.3
RESPONSE_TIMEOUT = 8.0
FRAGMENT_TIMEOUT = 2.0
MAX_SYNC_ATTEMPTS = 3


class ProtocolError(Exception):
    """The device answered, but not with a usable response."""


class SessionRejectedError(ProtocolError):
    """The device does not accept our session (NACK), even after a counter resync."""


def _set_mtu(client: BleakClient) -> None:
    try:
        if hasattr(client, "_backend"):
            client._backend._mtu_size = 247  # type: ignore[attr-defined]
            _LOGGER.debug("MTU set to 247")
    except Exception:
        pass


class _Connection:
    """An open connection: writes packets and reassembles the responses."""

    def __init__(self, client: BleakClient) -> None:
        self._client = client
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.delivered = False  # the device has received at least one packet

    async def start(self) -> None:
        await self._client.start_notify(
            RX_CHAR_UUID, lambda _, data: self._queue.put_nowait(bytes(data))
        )
        await asyncio.sleep(CONNECT_SETTLE_TIME)

    async def send(self, packet: bytes) -> None:
        while not self._queue.empty():
            self._queue.get_nowait()
        await self._client.write_gatt_char(TX_CHAR_UUID, packet, response=True)
        self.delivered = True

    async def receive(self, cmd: int, timeout: float) -> bytes:
        """Return the next complete response to cmd, without the TLV header."""
        async with asyncio.timeout(timeout) as deadline:
            fragments: list[bytes] = []
            while True:
                packet = await self._queue.get()
                _LOGGER.debug("RX: %s", packet.hex())
                if len(packet) > 3 and packet[0] >> 4 == 4:
                    fragments.append(packet)
                    if len(fragments) < packet[2]:
                        deadline.reschedule(asyncio.get_running_loop().time() + FRAGMENT_TIMEOUT)
                        continue
                else:
                    fragments = [packet]
                assembled = assemble_fragments(fragments)
                fragments = []
                if assembled and (assembled[0] == cmd or is_session_error(assembled)):
                    return assembled
                _LOGGER.debug("Ignoring unexpected packet")


class SoloMiniClient:
    """Client using a stored session of one device user.

    The device keeps one packet counter (CC) per user, and every request and every
    response takes one value from it. The official app may use the same user, session and
    counter, so this client behaves exactly like the app: it does not start a new session
    to run a command, and when the counter has moved on it adopts the device's value.
    """

    def __init__(
        self,
        address: str,
        security: SecurityData,
        action: int = 0,
        ble_device: BLEDevice | None = None,
        on_counter_changed: Callable[[int], None] | None = None,
        lock: asyncio.Lock | None = None,
    ):
        self.address = address
        self.security = security
        self.action = action
        self.ble_device = ble_device
        self._on_counter_changed = on_counter_changed
        self._lock = lock or asyncio.Lock()
        self._opening = False

    def set_ble_device(self, ble_device: BLEDevice) -> None:
        self.ble_device = ble_device

    def for_user(self, security: SecurityData) -> SoloMiniClient:
        """Return a client for another user; both never connect at the same time."""
        return SoloMiniClient(self.address, security, self.action, self.ble_device, lock=self._lock)

    async def replace_security(self, security: SecurityData) -> SecurityData:
        """Switch to another user between connections; return the previous one."""
        async with self._lock:
            previous, self.security = self.security, security
        return previous

    async def _get_client(self) -> BleakClient:
        if self.ble_device is not None:
            return await establish_connection(
                BleakClientWithServiceCache,
                self.ble_device,
                self.address,
                max_attempts=3,
            )
        return BleakClient(self.address, timeout=CONNECT_TIMEOUT)

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[_Connection]:
        """Connect exclusively, and report the counter if it moved."""
        async with self._lock:
            initial_cc = self.security.last_cc
            try:
                client = await self._get_client()
                async with client:
                    _LOGGER.debug("Connected to %s", self.address)
                    _set_mtu(client)
                    conn = _Connection(client)
                    await conn.start()
                    yield conn
            finally:
                if self.security.last_cc != initial_cc and self._on_counter_changed:
                    self._on_counter_changed(self.security.last_cc)

    async def _exchange(
        self, conn: _Connection, cmd: int, plaintext: bytes, timeout: float
    ) -> tuple[int, bytes]:
        """Send one packet; return the counter value it used and the raw response."""
        sec = self.security
        packet = build_command(
            sec.session_key, sec.session_id, sec.last_cc, sec.user_id, cmd, plaintext
        )
        sec.last_cc += 1
        sent_cc = sec.last_cc
        await conn.send(packet)
        return sent_cc, await conn.receive(cmd, timeout)

    async def _request(
        self,
        conn: _Connection,
        cmd: int,
        plaintext: bytes,
        timeout: float | None = None,
    ) -> bytes:
        """Send a command and return its decrypted response: [status][data...].

        Resending is safe here: the device did not execute a command that it answered
        with a wrong counter status or a NACK.
        """
        sec = self.security
        timeout = timeout or RESPONSE_TIMEOUT
        resynced = False
        for _ in range(MAX_SYNC_ATTEMPTS):
            sent_cc, response = await self._exchange(conn, cmd, plaintext, timeout)

            if is_session_error(response):
                if resynced:
                    raise SessionRejectedError(f"device rejected the session: {response.hex()}")
                _LOGGER.debug("NACK on CC=%d, resyncing", sent_cc)
                await self._resync(conn)
                resynced = True
                continue

            if len(response) < MIN_RESPONSE_LEN:
                raise ProtocolError(f"unexpected response: {response.hex()}")
            device_cc = response_cc(response)
            result = decrypt_response(sec.session_key, sec.session_id, response)
            if result is None:
                # Only a bare status with an unexpected counter can be a wrong counter report
                if len(response) != MIN_RESPONSE_LEN or device_cc == sent_cc + 1:
                    raise ProtocolError("cannot decrypt the response, check the session key")
            sec.last_cc = device_cc
            if result is not None and result[0] != STATUS_WRONG_CC:
                return result
            _LOGGER.debug("Counter moved: sent CC=%d, device is at CC=%d", sent_cc, device_cc)

        raise ProtocolError("could not synchronise the packet counter")

    async def _resync(self, conn: _Connection) -> None:
        """Learn the current counter by sending a harmless request with a stale one."""
        sec = self.security
        previous_cc = sec.last_cc
        sec.last_cc = 0
        try:
            _, response = await self._exchange(conn, CMD_SYSTEM_INFO, b"\xff", RESPONSE_TIMEOUT)
            if is_session_error(response):
                raise SessionRejectedError(f"device rejected the session: {response.hex()}")
        except BaseException:
            sec.last_cc = previous_cc
            raise
        sec.last_cc = response_cc(response)
        _LOGGER.debug("Resynced from CC=%d to CC=%d", previous_cc, sec.last_cc)

    async def open_gate(self) -> bool:
        if self._opening:
            _LOGGER.warning("Already in progress")
            return False
        self._opening = True
        try:
            for attempt in range(3):
                try:
                    return await self._do_open()
                except ProtocolError as e:
                    _LOGGER.error("Gate not opened: %s", e)
                    return False
                except Exception as e:
                    _LOGGER.warning("Attempt %d failed: %s", attempt + 1, e)
                    if attempt < 2:
                        await asyncio.sleep(3)
            return False
        finally:
            self._opening = False

    async def _do_open(self) -> bool:
        conn: _Connection | None = None
        result: bytes | None = None
        try:
            async with self._connect() as conn:
                result = await self._request(conn, CMD_ACTION, bytes([0x01, self.action & 0xFF]))
        except ProtocolError:
            raise
        except Exception as e:
            if conn is None or not conn.delivered:
                raise
            if result is None:
                # The gate may be moving already, and a second impulse could stop it
                _LOGGER.warning("Gate command sent, but not confirmed: %s", e or type(e).__name__)
                return False
            _LOGGER.debug("Disconnecting failed: %s", e)
        assert result is not None

        if result[0] != STATUS_OK:
            reason = {
                STATUS_DATE_NOT_SET: "the device clock is not set",
                STATUS_UNAUTHORIZED: "the user is not allowed to open it",
            }.get(result[0], "command refused")
            _LOGGER.error("Gate not opened: %s (status 0x%02x)", reason, result[0])
            return False

        if len(result) >= 4:
            self.security.battery_raw = int.from_bytes(result[2:4], "little")
        _LOGGER.info(
            "Gate opened! last_cc=%d battery_raw=%s",
            self.security.last_cc,
            self.security.battery_raw,
        )
        return True

    async def fetch_all(self) -> dict[str, Any]:
        """Read system info, opening time and users over a single connection."""
        async with self._connect() as conn:
            info = parse_system_info(await self._request(conn, CMD_SYSTEM_INFO, b"\xff"))
            if info is None:
                raise ProtocolError("unexpected system info response")
            self.security.battery_raw = info["battery_raw"]
            _LOGGER.debug("SystemInfo: %s", info)
            try:
                info["opening_time"] = await self._read_opening_time(conn)
            except (ProtocolError, TimeoutError) as e:
                _LOGGER.warning("Failed to read the opening time: %s", e or "timeout")
            try:
                info["users"] = await self._read_users(conn)
            except (ProtocolError, TimeoutError) as e:
                _LOGGER.warning("Failed to read users: %s", e or "timeout")
            return info

    async def _read_opening_time(self, conn: _Connection) -> int | None:
        return parse_opening_time(
            await self._request(conn, CMD_ACTION, bytes([0x0B, self.action & 0xFF]))
        )

    async def _read_users(self, conn: _Connection) -> list[dict]:
        users: list[dict] = []
        while True:
            offset = len(users)
            result = await self._request(
                conn, CMD_USER, bytes([0x03, offset & 0xFF, (offset >> 8) & 0xFF])
            )
            user = parse_user(result[1:]) if result[0] == STATUS_OK else None
            if not user:
                _LOGGER.debug("Loaded %d users", len(users))
                return users
            users.append(user)

    async def _command(
        self, cmd: int, plaintext: bytes, timeout: float | None = None
    ) -> bytes | None:
        """Run one command; return its response data, or None if it failed."""
        try:
            async with self._connect() as conn:
                result = await self._request(conn, cmd, plaintext, timeout)
        except Exception as e:
            _LOGGER.error("Command 0x%02x failed: %s", cmd, e or type(e).__name__)
            return None
        if result[0] != STATUS_OK:
            _LOGGER.error("Command 0x%02x refused with status 0x%02x", cmd, result[0])
            return None
        return result[1:]

    async def clone_remote(self, action: int = 0) -> int | None:
        """Clone a remote; return the slot it was stored in."""
        data = await self._command(CMD_ACTION, bytes([0x02, action & 0xFF]), timeout=15.0)
        if data is None:
            return None
        return data[0] if data else 0

    async def set_opening_time(self, time_ms: int) -> int:
        """Set the opening time; return the value the device reports afterwards."""
        plaintext = bytes([0x07, self.action & 0xFF]) + time_ms.to_bytes(2, "little")
        async with self._connect() as conn:
            result = await self._request(conn, CMD_ACTION, plaintext, timeout=15.0)
            if result[0] != STATUS_OK:
                raise ProtocolError(f"refused with status 0x{result[0]:02x}")
            actual = await self._read_opening_time(conn)
        if actual is None:
            raise ProtocolError("the value was sent, but cannot be read back")
        return actual

    async def pair(self) -> SecurityData | None:
        import hashlib

        from cryptography.hazmat.primitives.asymmetric.ec import (
            ECDH,
            SECP256R1,
            EllipticCurvePublicNumbers,
            generate_private_key,
        )
        from cryptography.hazmat.primitives.serialization import (
            Encoding,
            PublicFormat,
        )

        try:
            private_key = generate_private_key(SECP256R1())
            public_key = private_key.public_key()
            pub_bytes = public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)[1:]

            q: asyncio.Queue[bytes] = asyncio.Queue()
            client = await self._get_client()
            async with client:
                _set_mtu(client)
                await client.start_notify(RX_CHAR_UUID, lambda _, d: q.put_nowait(bytes(d)))
                await asyncio.sleep(0.2)

                pkt = bytes([0x00, 0x42, 0x90, 0x01]) + pub_bytes
                _LOGGER.debug("TX StartPairing (%dB): %s", len(pkt), pkt.hex())
                await client.write_gatt_char(TX_CHAR_UUID, pkt, response=True)

                resp = await asyncio.wait_for(q.get(), timeout=10.0)
                _LOGGER.debug("RX StartPairing (%dB): %s", len(resp), resp.hex())

                if len(resp) < 66 or resp[2] != 0x90:
                    _LOGGER.error("Unexpected pairing response: %s", resp.hex())
                    return None

                device_pub_bytes = resp[4:68]
                x = int.from_bytes(device_pub_bytes[:32], "big")
                y = int.from_bytes(device_pub_bytes[32:], "big")
                device_pub = EllipticCurvePublicNumbers(x, y, SECP256R1()).public_key()

                shared = private_key.exchange(ECDH(), device_pub)
                ltk = hashlib.sha256(shared).digest()[:16]
                _LOGGER.info("Pairing complete, LTK=%s", ltk.hex())

                return SecurityData(
                    ltk=ltk,
                    session_key=bytes(16),
                    session_id=bytes(8),
                    user_id=0,
                )
        except Exception as e:
            _LOGGER.error("Pairing failed: %s", e)
            return None

    async def start_scanner(self, action: int = 0) -> bool:
        return (
            await self._command(CMD_ACTION, bytes([0x0C, action & 0xFF]), timeout=30.0) is not None
        )

    async def confirm_scanner(self, action: int = 0) -> bool:
        return (
            await self._command(CMD_ACTION, bytes([0x0D, action & 0xFF]), timeout=15.0) is not None
        )

    async def complete_scanner(self, action: int = 0) -> bool:
        return (
            await self._command(CMD_ACTION, bytes([0x0E, action & 0xFF]), timeout=15.0) is not None
        )

    async def undo_scanner(self, action: int = 0) -> bool:
        return (
            await self._command(CMD_ACTION, bytes([0x0F, action & 0xFF]), timeout=15.0) is not None
        )

    async def set_device_name(self, name: str) -> bool:
        plaintext = bytes([0x02]) + name.encode("utf-8")[:4]
        return await self._command(CMD_SETTINGS, plaintext) is not None

    async def set_dst(self, enabled: bool) -> bool:
        return await self._command(CMD_SETTINGS, bytes([0x03, int(enabled)])) is not None

    async def get_users_count(self) -> int | None:
        result = await self._command(CMD_USER, bytes([0x02]))
        if result and len(result) >= 2:
            return int.from_bytes(result[:2], "little")
        return None

    async def get_user(self, uid: int) -> dict | None:
        result = await self._command(CMD_USER, bytes([0x01, uid & 0xFF, (uid >> 8) & 0xFF]))
        return parse_user(result) if result else None

    async def list_users(self, offset: int = 0) -> list[dict]:
        result = await self._command(CMD_USER, bytes([0x03, offset & 0xFF, (offset >> 8) & 0xFF]))
        if not result:
            return []

        users = []
        pos = 0
        while pos < len(result):
            uid = int.from_bytes(result[pos : pos + 2], "little")
            if uid == 0xFFFF:
                break
            users.append({"uid": uid})
            pos += 2
        return users

    async def create_user(self, name: str) -> SecurityData:
        """Add a user and return its key; it has no session yet."""
        user: SecurityData | None = None
        try:
            async with self._connect() as conn:
                result = await self._request(conn, CMD_USER, bytes([0x0C]))
                if result[0] == STATUS_NO_MORE_USERS:
                    raise ProtocolError("the device has no free user slot")
                if result[0] != STATUS_OK or len(result) < 19:
                    raise ProtocolError(f"adding a user failed with status 0x{result[0]:02x}")
                user = SecurityData(
                    ltk=result[3:19],
                    session_key=bytes(16),
                    session_id=bytes(8),
                    user_id=int.from_bytes(result[1:3], "little"),
                )
                await self._request(conn, CMD_USER, self._user_name_payload(user.user_id, name))
        except Exception as e:
            # The device never reveals the key again, so a later failure must not lose it
            if user is None:
                raise
            _LOGGER.warning("Failed to name the new user: %s", e or type(e).__name__)
        assert user is not None
        return user

    async def start_session(self) -> None:
        """Start a session for this user and verify that it outlives the connection."""
        sec = self.security
        async with self._connect() as conn:
            random_a = os.urandom(8)
            await conn.send(build_start_session(random_a))
            response = await conn.receive(CMD_SECURITY, RESPONSE_TIMEOUT)
            if len(response) < 10 or response[1] != STATUS_OK:
                raise ProtocolError(f"starting a session failed: {response.hex()}")
            sec.session_id, sec.session_key = derive_session(sec.ltk, random_a, response[2:10])
            sec.last_cc = 0
            await self._verify_session(conn)
        async with self._connect() as conn:
            await self._verify_session(conn)

    async def _verify_session(self, conn: _Connection) -> None:
        if parse_system_info(await self._request(conn, CMD_SYSTEM_INFO, b"\xff")) is None:
            raise ProtocolError("the new session cannot read the device")

    async def add_user(self) -> dict | None:
        result = await self._command(CMD_USER, bytes([0x0C]))
        if result and len(result) >= 18:
            uid = int.from_bytes(result[0:2], "little")
            ltk = result[2:18].hex().upper()
            _LOGGER.info("User added: uid=%d, ltk=%s", uid, ltk)
            return {"uid": uid, "ltk": ltk}
        return None

    async def delete_user(self, uid: int) -> bool:
        result = await self._command(CMD_USER, bytes([0x06, uid & 0xFF, (uid >> 8) & 0xFF]))
        if result:  # a challenge to be answered with the device PIN, nothing was deleted
            _LOGGER.error("Deleting user %d requires the PIN, use the official app", uid)
            return False
        return result is not None

    async def set_user_name(self, uid: int, name: str) -> bool:
        return await self._command(CMD_USER, self._user_name_payload(uid, name)) is not None

    @staticmethod
    def _user_name_payload(uid: int, name: str) -> bytes:
        return bytes([0x04, uid & 0xFF, (uid >> 8) & 0xFF]) + name.encode("utf-8")[:4]
