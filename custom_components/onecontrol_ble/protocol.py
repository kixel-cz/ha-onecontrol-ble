"""1Control SoloMini — BLE protocol."""

from __future__ import annotations

import hashlib
import re
import struct
from dataclasses import dataclass
from datetime import UTC, datetime

from Crypto.Cipher import AES

TX_CHAR_UUID = "d973f2e1-b19e-11e2-9e96-0800200c9a66"
RX_CHAR_UUID = "d973f2e2-b19e-11e2-9e96-0800200c9a66"
CCM_TAG_LEN = 6
# cmd (1) + status (1) + tag (6) + user id (2) + counter (4)
MIN_RESPONSE_LEN = 14
MAX_PAYLOAD_LEN = 18

CMD_ACTION = 0x01
CMD_USER = 0x07
CMD_SETTINGS = 0x10
CMD_SYSTEM_INFO = 0x14
CMD_SECURITY = 0x90

# Status codes, see ControlSecurityRequest.java and TransmitRequest.java in the app
STATUS_OK = 0x00
STATUS_DATE_NOT_SET = 0x07
STATUS_UNAUTHORIZED = 0x08
STATUS_NO_MORE_USERS = 0x0D
STATUS_WRONG_CC = 0xCC
STATUS_SESSION_EXPIRED = 0xCD
STATUS_NEED_PAIRING = 0xCE


@dataclass
class SecurityData:
    ltk: bytes  # Long Term Key — from pairing
    session_key: bytes  # SHA256(LTK+sessionID)[:16]
    session_id: bytes  # sessionID
    user_id: int = 0
    last_cc: int = 0  # Last known CC — optional
    battery_raw: int | None = None  # Raw value


def derive_session(ltk: bytes, random_a: bytes, random_b: bytes) -> tuple[bytes, bytes]:
    data = random_a[:8] + random_b[:8]
    sid = hashlib.sha256(data).digest()[:8]
    sk = hashlib.sha256(ltk[:16] + sid).digest()[:16]
    return sid, sk


def build_tlv(payload: bytes) -> bytes:
    return bytes([0x00, len(payload)]) + payload


def _crypto_params(session_id: bytes, cc: int, user_id: int, cmd: int) -> tuple[bytes, bytes]:
    """Return (nonce, aad) for a packet with the given counter value."""
    cc_bytes = struct.pack("<I", cc)
    return session_id[:8] + cc_bytes, struct.pack("<H", user_id) + cc_bytes + bytes([cmd])


def build_command(
    session_key: bytes,
    session_id: bytes,
    last_cc: int,
    user_id: int,
    cmd: int,
    plaintext: bytes,
) -> bytes:
    """Encrypt a command; it carries the counter value last_cc + 1."""
    cc = last_cc + 1
    nonce, aad = _crypto_params(session_id, cc, user_id, cmd)
    cipher = AES.new(session_key, AES.MODE_CCM, nonce=nonce, mac_len=CCM_TAG_LEN)
    cipher.update(aad)  # type: ignore[union-attr]
    ct, tag = cipher.encrypt_and_digest(plaintext)  # type: ignore[union-attr]
    return build_tlv(bytes([cmd]) + ct + tag + struct.pack("<H", user_id) + struct.pack("<I", cc))


def decrypt_response(session_key: bytes, session_id: bytes, assembled: bytes) -> bytes | None:
    """Return the plaintext ([status code][data...]), or None if it does not authenticate."""
    if len(assembled) < MIN_RESPONSE_LEN:
        return None
    user_id = int.from_bytes(assembled[-6:-4], "little")
    nonce, aad = _crypto_params(session_id, response_cc(assembled), user_id, assembled[0])
    body = assembled[1:-6]
    cipher = AES.new(session_key, AES.MODE_CCM, nonce=nonce, mac_len=CCM_TAG_LEN)
    cipher.update(aad)  # type: ignore[union-attr]
    try:
        return cipher.decrypt_and_verify(  # type: ignore[union-attr]
            body[:-CCM_TAG_LEN], body[-CCM_TAG_LEN:]
        )
    except ValueError:
        return None


def response_cc(assembled: bytes) -> int:
    """Counter value carried in clear at the end of every encrypted packet."""
    return int.from_bytes(assembled[-4:], "little")


def is_session_error(assembled: bytes) -> bool:
    """Unencrypted two byte answer sent when the device cannot use the session."""
    return len(assembled) == 2 and assembled[1] in (STATUS_SESSION_EXPIRED, STATUS_NEED_PAIRING)


def split_packet(packet: bytes) -> list[bytes]:
    """Split a packet the device cannot take in one write, exactly like the app does."""
    payload = packet[2:]
    if len(payload) <= MAX_PAYLOAD_LEN:
        return [packet]
    size = MAX_PAYLOAD_LEN - 2
    chunks = [payload[i : i + size] for i in range(0, len(payload), size)]
    return [
        bytes([0x40, len(chunk) + 2, len(chunks), index]) + chunk
        for index, chunk in enumerate(chunks)
    ]


def pin_response(challenge: bytes, pin: str) -> bytes:
    """Prove the knowledge of the device PIN."""
    return hashlib.sha256(challenge[:8] + int(pin).to_bytes(4, "little")).digest()


def parse_mitm_log(log_text: str) -> dict:
    result: dict = {}
    for key, pattern in [
        ("ltk", r'"ltk":"([0-9A-Fa-f]+)"'),
        ("session_key", r'"sessionKey":"([0-9A-Fa-f]+)"'),
        ("session_id", r'"sessionID":"([0-9A-Fa-f]+)"'),
        ("last_cc", r'"lastCC":(\d+)'),
    ]:
        m = re.search(pattern, log_text)
        if m:
            result[key] = m.group(1).upper() if key != "last_cc" else int(m.group(1))
    return result


def assemble_fragments(packets: list[bytes]) -> bytes | None:
    parts: dict[int, bytes] = {}
    for pkt in packets:
        if not pkt:
            continue
        if (pkt[0] >> 4) == 4:  # FragmentedPacket
            length = pkt[1]
            index = pkt[3]
            data = pkt[4 : 2 + length]
            parts[index] = data
        else:
            # SimplePacket
            return pkt[2:]
    if not parts:
        return None
    return b"".join(parts[i] for i in sorted(parts.keys()))


def parse_system_info(pt: bytes) -> dict | None:
    """Parse a decrypted GetSystemInfo response, including its leading status code."""
    if len(pt) < 18 or pt[0] != 0:
        return None

    result = {
        "serial": int.from_bytes(pt[1:5], "little"),
        "battery_raw": int.from_bytes(pt[5:7], "little"),
        "max_actions": pt[7],
        "cloned_mask": pt[8],
        "max_users": int.from_bytes(pt[9:11], "little"),
        "production": int.from_bytes(pt[11:15], "little"),
        "version": pt[15],
        "dst": bool(pt[16]),
        "sys_options": pt[17],
        "name": pt[18:-1].rstrip(b"\x00").decode("utf-8", "ignore") if len(pt) > 19 else "",
    }
    return result


def parse_user(data: bytes) -> dict | None:
    if len(data) < 22:
        return None
    start = int.from_bytes(data[16:20], "little")
    return {
        "uid": int.from_bytes(data[0:2], "little"),
        "type": data[2],
        "options_mask": data[5],
        "actions_mask": data[6],
        "day_mask": data[7],
        "start_date": datetime.fromtimestamp(start, tz=UTC).strftime("%Y-%m-%d") if start else None,
        "duration_h": int.from_bytes(data[20:22], "little"),
        "name": data[22:].rstrip(b"\x00").decode("utf-8", "ignore"),
    }
