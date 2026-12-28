"""Simulated SoloMini with real encryption and one packet counter per user.

Counter rules follow the official app and a BLE capture of it: a response carries the
request counter + 1, a stale request is answered with status 0xCC and the current counter.

How the device binds a new session to a user is an assumption: the session is adopted by
the first user whose key authenticates a packet in it.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from dataclasses import dataclass

from cryptography.hazmat.primitives.asymmetric.ec import (
    ECDH,
    SECP256R1,
    EllipticCurvePublicKey,
    generate_private_key,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from custom_components.onecontrol_ble.protocol import (
    CMD_SECURITY,
    CMD_USER,
    STATUS_NO_MORE_USERS,
    STATUS_UNAUTHORIZED,
    STATUS_WRONG_CC,
    SecurityData,
    assemble_fragments,
    build_command,
    build_tlv,
    decrypt_response,
    derive_session,
    pin_response,
    response_cc,
    split_packet,
)

NACK = bytes([0x00, 0x02, 0x01, 0xCE])
RANDOM_B = bytes(range(8))
Handler = Callable[[bytes], bytes | None]


@dataclass
class FakeUser:
    ltk: bytes
    session_key: bytes = bytes(16)
    session_id: bytes = bytes(8)
    counter: int = 0
    type: int = 1
    actions_mask: int = 0
    name: str = "NONAME"

    def record(self, uid: int) -> bytes:
        record = bytearray(22)
        record[0:2] = uid.to_bytes(2, "little")
        record[2] = self.type
        record[6] = self.actions_mask
        return bytes(record) + self.name.encode() + b"\x00"


class FakeDevice:
    """Stands in for BleakClient; every connection reaches the same device."""

    def __init__(self, security: SecurityData, counter: int = 0) -> None:
        self.users = {
            security.user_id: FakeUser(
                security.ltk, security.session_key, security.session_id, counter, name="app"
            )
        }
        self.app_user = self.users[security.user_id]
        self.max_users = 6
        self.pin = "01234567"
        self.pin_attempts = 0
        self.new_user_type = 1
        self.sessions_survive = True
        self.max_ahead: int | None = None  # NACK requests further ahead than this
        self.handlers: dict[int, Handler] = {CMD_USER: self.handle_user_command}
        self.executed: list[tuple[int, bytes]] = []
        self.executed_by: list[int] = []
        self.written: list[bytes] = []
        self.connections = 0
        self._pending_random_a: bytes | None = None
        self._pairing_ltk = b""
        self._challenge = b""
        self._fragments: list[bytes] = []
        self._notify: Callable | None = None

    @property
    def counter(self) -> int:
        return self.app_user.counter

    @counter.setter
    def counter(self, value: int) -> None:
        self.app_user.counter = value

    @property
    def session_key(self) -> bytes:
        return self.app_user.session_key

    @session_key.setter
    def session_key(self, value: bytes) -> None:
        self.app_user.session_key = value

    @property
    def session_id(self) -> bytes:
        return self.app_user.session_id

    async def __aenter__(self) -> FakeDevice:
        assert self._notify is None, "two connections at the same time"
        self.connections += 1
        return self

    async def __aexit__(self, *args) -> None:
        self._notify = None
        self._pending_random_a = None
        if not self.sessions_survive:
            for user in self.users.values():
                if user is not self.app_user:
                    user.session_key = bytes(16)

    async def start_notify(self, uuid, callback, **kwargs) -> None:
        self._notify = callback

    async def write_gatt_char(self, uuid, data, response=True) -> None:
        assert len(data) <= 20
        self.written.append(bytes(data))
        self._fragments.append(bytes(data))
        if data[0] >> 4 == 4 and len(self._fragments) < data[2]:
            return
        payload = assemble_fragments(self._fragments)
        self._fragments = []
        assert payload is not None
        for packet in self.process(build_tlv(payload)):
            assert self._notify is not None
            self._notify(None, bytearray(packet))

    def process(self, packet: bytes) -> list[bytes]:
        request = packet[2:]
        cmd = request[0]
        if cmd == CMD_SECURITY:
            return split_packet(build_tlv(bytes([CMD_SECURITY]) + self._security(request[1:])))

        uid, sent_cc = int.from_bytes(request[-6:-4], "little"), response_cc(request)
        user = self.users.get(uid)
        plaintext = self._authenticate(user, request) if user else None
        if user is None or plaintext is None:
            return [NACK]
        if self.max_ahead is not None and sent_cc > user.counter + self.max_ahead:
            return [NACK]
        if sent_cc <= user.counter:
            return self._respond(uid, cmd, bytes([STATUS_WRONG_CC]))
        user.counter = sent_cc
        self.executed.append((cmd, plaintext))
        self.executed_by.append(uid)
        handler = self.handlers.get(cmd, lambda _: b"\x00\x00")
        result = handler(plaintext)
        return [] if result is None else self._respond(uid, cmd, result)

    def _security(self, request: bytes) -> bytes:
        """Pairing and sessions, see x2, w2 and q2.java in the app."""
        operation, data = request[0], request[1:]
        if operation == 0x01:
            key = generate_private_key(SECP256R1())
            peer = EllipticCurvePublicKey.from_encoded_point(SECP256R1(), b"\x04" + data)
            self._pairing_ltk = hashlib.sha256(key.exchange(ECDH(), peer)).digest()[:16]
            point = key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
            return b"\x00" + point[1:]
        if operation == 0x02:
            self._pending_random_a = data
            return b"\x00" + RANDOM_B
        if operation == 0x03:
            self._challenge = os.urandom(8)
            return b"\x00" + self._challenge
        assert operation == 0x04
        self.pin_attempts += 1
        if data != pin_response(self._challenge, self.pin):
            return b"\x01"
        if len(self.users) >= self.max_users:
            return bytes([STATUS_UNAUTHORIZED])
        assert self._pending_random_a
        sid, key = derive_session(self._pairing_ltk, self._pending_random_a, RANDOM_B)
        uid = max(self.users) + 1
        self.users[uid] = FakeUser(self._pairing_ltk, key, sid)
        return b"\x00" + uid.to_bytes(2, "little")

    def _authenticate(self, user: FakeUser, request: bytes) -> bytes | None:
        plaintext = decrypt_response(user.session_key, user.session_id, request)
        if plaintext is None and self._pending_random_a:
            sid, key = derive_session(user.ltk, self._pending_random_a, RANDOM_B)
            plaintext = decrypt_response(key, sid, request)
            if plaintext is not None:
                user.session_id, user.session_key = sid, key
                self._pending_random_a = None
        return plaintext

    def handle_user_command(self, plaintext: bytes) -> bytes:
        """Get, list, rename and add users."""
        operation, value = plaintext[0], int.from_bytes(plaintext[1:3], "little")
        if operation == 0x01:
            return b"\x00" + self.users[value].record(value)
        if operation == 0x03:
            uids = sorted(self.users)
            if value >= len(uids):
                return b"\x02"
            return b"\x00" + self.users[uids[value]].record(uids[value])
        if operation == 0x04:
            self.users[value].name = plaintext[3:].decode()
            return b"\x00"
        assert operation == 0x0C
        if len(self.users) >= self.max_users:
            return bytes([STATUS_NO_MORE_USERS])
        uid = max(self.users) + 1
        self.users[uid] = FakeUser(bytes([uid]) * 16, type=self.new_user_type)
        return b"\x00" + uid.to_bytes(2, "little") + self.users[uid].ltk

    def _respond(self, uid: int, cmd: int, plaintext: bytes) -> list[bytes]:
        user = self.users[uid]
        packet = build_command(user.session_key, user.session_id, user.counter, uid, cmd, plaintext)
        user.counter += 1
        return split_packet(packet)
