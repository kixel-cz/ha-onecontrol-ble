"""BLE protocol tests (protocol.py)"""

from __future__ import annotations

import hashlib
import struct

from custom_components.onecontrol_ble.protocol import (
    assemble_fragments,
    build_command,
    decrypt_response,
    derive_session,
    parse_system_info,
    response_cc,
)
from tests.conftest import (
    TEST_LTK,
    TEST_RANDOM_A,
    TEST_RANDOM_B,
    TEST_SESSION_ID,
    TEST_SESSION_KEY,
)

TEST_ASSEMBLED = bytes.fromhex(
    "14f481f9a38e9161bf69c43c44a5821a3ec71f8a3d59ed5f25ea03dcd152000002000000"
)


class TestDeriveSession:
    def test_deterministic(self):
        ltk = bytes.fromhex(TEST_LTK)
        ra = bytes.fromhex(TEST_RANDOM_A)
        rb = bytes.fromhex(TEST_RANDOM_B)
        sid1, sk1 = derive_session(ltk, ra, rb)
        sid2, sk2 = derive_session(ltk, ra, rb)
        assert sid1 == sid2
        assert sk1 == sk2

    def test_known_values(self):
        ltk = bytes.fromhex(TEST_LTK)
        ra = bytes.fromhex(TEST_RANDOM_A)
        rb = bytes.fromhex(TEST_RANDOM_B)
        sid, sk = derive_session(ltk, ra, rb)
        assert sid.hex().upper() == TEST_SESSION_ID
        assert sk.hex().upper() == TEST_SESSION_KEY

    def test_session_id_is_8_bytes(self):
        ltk = bytes.fromhex(TEST_LTK)
        ra = bytes.fromhex(TEST_RANDOM_A)
        rb = bytes.fromhex(TEST_RANDOM_B)
        sid, _ = derive_session(ltk, ra, rb)
        assert len(sid) == 8

    def test_session_key_is_16_bytes(self):
        ltk = bytes.fromhex(TEST_LTK)
        ra = bytes.fromhex(TEST_RANDOM_A)
        rb = bytes.fromhex(TEST_RANDOM_B)
        _, sk = derive_session(ltk, ra, rb)
        assert len(sk) == 16

    def test_different_random_different_session(self):
        ltk = bytes.fromhex(TEST_LTK)
        ra = bytes.fromhex(TEST_RANDOM_A)
        rb1 = bytes.fromhex(TEST_RANDOM_B)
        rb2 = bytes(reversed(bytes.fromhex(TEST_RANDOM_B)))
        sid1, sk1 = derive_session(ltk, ra, rb1)
        sid2, sk2 = derive_session(ltk, ra, rb2)
        assert sid1 != sid2
        assert sk1 != sk2

    def test_sk_derived_from_ltk_and_sid(self):
        """SK = SHA256(LTK || SID)[:16]."""
        ltk = bytes.fromhex(TEST_LTK)
        ra = bytes.fromhex(TEST_RANDOM_A)
        rb = bytes.fromhex(TEST_RANDOM_B)
        sid, sk = derive_session(ltk, ra, rb)
        expected_sk = hashlib.sha256(ltk + sid).digest()[:16]
        assert sk == expected_sk


def build_open_command(
    session_key: bytes, session_id: bytes, last_cc: int, user_id: int = 0, action: int = 0
) -> bytes:
    return build_command(session_key, session_id, last_cc, user_id, 0x01, bytes([0x01, action]))


class TestBuildCommand:
    def test_length(self, security):
        pkt = build_open_command(security.session_key, security.session_id, 0, security.user_id)
        assert len(pkt) == 17  # 2B TLV header + 15B payload

    def test_tlv_header(self, security):
        pkt = build_open_command(security.session_key, security.session_id, 0, security.user_id)
        assert pkt[0] == 0x00
        assert pkt[1] == 0x0F  # payload length = 15

    def test_cmd_byte(self, security):
        pkt = build_open_command(security.session_key, security.session_id, 0, security.user_id)
        assert pkt[2] == 0x01

    def test_cc_in_packet(self, security):
        for last_cc in [0, 1, 42, 100, 500]:
            pkt = build_open_command(
                security.session_key, security.session_id, last_cc, security.user_id
            )
            cc_in_pkt = int.from_bytes(pkt[13:17], "little")
            assert cc_in_pkt == last_cc + 1

    def test_user_id_in_packet(self, security):
        for uid in [0, 1, 255]:
            pkt = build_open_command(security.session_key, security.session_id, 0, uid)
            uid_in_pkt = int.from_bytes(pkt[11:13], "little")
            assert uid_in_pkt == uid

    def test_different_cc_different_packet(self, security):
        pkt1 = build_open_command(security.session_key, security.session_id, 0)
        pkt2 = build_open_command(security.session_key, security.session_id, 1)
        assert pkt1 != pkt2

    def test_different_action_different_packet(self, security):
        pkt1 = build_open_command(security.session_key, security.session_id, 0, action=0)
        pkt2 = build_open_command(security.session_key, security.session_id, 0, action=1)
        assert pkt1 != pkt2


class TestDecryptResponse:
    def test_round_trip(self, security):
        sk, sid = security.session_key, security.session_id
        packet = build_command(sk, sid, 70000, 3, 0x07, b"\x00data")
        assert decrypt_response(sk, sid, packet[2:]) == b"\x00data"

    def test_tampered_packet(self, security):
        sk, sid = security.session_key, security.session_id
        packet = bytearray(build_command(sk, sid, 1, 0, 0x07, b"\x00data")[2:])
        packet[2] ^= 1
        assert decrypt_response(sk, sid, bytes(packet)) is None

    def test_counter_uses_all_four_bytes(self, security):
        packet = build_command(security.session_key, security.session_id, 70000, 0, 1, b"\x00")
        assert response_cc(packet) == 70001


class TestAssembleFragments:
    def test_single_simple_packet(self):
        pkt = bytes([0x00, 0x05]) + b"hello"
        result = assemble_fragments([pkt])
        assert result == b"hello"

    def test_fragmented_three_parts(self):
        frag0 = bytes([0x40, 0x06, 0x03, 0x00]) + b"ab"
        frag1 = bytes([0x40, 0x06, 0x03, 0x01]) + b"cd"
        frag2 = bytes([0x40, 0x06, 0x03, 0x02]) + b"ef"
        result = assemble_fragments([frag0, frag1, frag2])
        assert result == b"abcdef"

    def test_fragmented_out_of_order(self):
        frag0 = bytes([0x40, 0x06, 0x03, 0x00]) + b"ab"
        frag1 = bytes([0x40, 0x06, 0x03, 0x01]) + b"cd"
        frag2 = bytes([0x40, 0x06, 0x03, 0x02]) + b"ef"
        result = assemble_fragments([frag2, frag0, frag1])
        assert result == b"abcdef"

    def test_empty_list(self):
        assert assemble_fragments([]) is None

    def test_assemble_fragments_skips_empty(self):
        frag0 = bytes([0x40, 0x06, 0x03, 0x00]) + b"ab"
        frag1 = bytes([0x40, 0x06, 0x03, 0x01]) + b"cd"
        frag2 = bytes([0x40, 0x06, 0x03, 0x02]) + b"ef"
        result = assemble_fragments([frag0, b"", frag1, frag2])
        assert result == b"abcdef"


def decrypt_system_info(session_key: bytes, session_id: bytes, assembled: bytes) -> dict | None:
    plaintext = decrypt_response(session_key, session_id, assembled)
    return parse_system_info(plaintext) if plaintext is not None else None


class TestDecryptSystemInfo:
    def test_valid_decrypt(self):
        sk = bytes.fromhex(TEST_SESSION_KEY)
        sid = bytes.fromhex(TEST_SESSION_ID)
        result = decrypt_system_info(sk, sid, TEST_ASSEMBLED)
        assert result is not None
        assert result["serial"] == 28524
        assert result["battery_raw"] == 2611
        assert result["max_actions"] == 1
        assert result["max_users"] == 6
        assert result["version"] == 17
        assert result["dst"] is True
        assert result["name"] == "test"

    def test_wrong_key_fails(self):
        wrong_sk = bytes(16)
        sid = bytes.fromhex(TEST_SESSION_ID)
        result = decrypt_system_info(wrong_sk, sid, TEST_ASSEMBLED)
        assert result is None

    def test_too_short(self):
        sk = bytes.fromhex(TEST_SESSION_KEY)
        sid = bytes.fromhex(TEST_SESSION_ID)
        assert decrypt_system_info(sk, sid, bytes(4)) is None

    def test_production_date(self):
        sk = bytes.fromhex(TEST_SESSION_KEY)
        sid = bytes.fromhex(TEST_SESSION_ID)
        result = decrypt_system_info(sk, sid, TEST_ASSEMBLED)
        assert result is not None
        assert result["production"] == 1625135983

    def test_decrypt_system_info_bad_response_code(self):
        from Crypto.Cipher import AES

        sk = bytes.fromhex(TEST_SESSION_KEY)
        sid = bytes.fromhex(TEST_SESSION_ID)
        pt = bytes([0x01]) + bytes(17)  # rc=1
        resp_cc = 99
        nonce = bytes.fromhex(TEST_SESSION_ID)[:8] + struct.pack("<I", resp_cc)
        aad = struct.pack("<H", 0) + struct.pack("<I", resp_cc) + b"\x14"
        c = AES.new(sk, AES.MODE_CCM, nonce=nonce, mac_len=6)
        c.update(aad)
        ct, tag = c.encrypt_and_digest(pt)
        assembled = bytes([0x14]) + ct + tag + bytes([0, 0]) + struct.pack("<I", resp_cc)
        assert decrypt_system_info(sk, sid, assembled) is None

    def test_name_keeps_x_and_zero(self):
        assert parse_system_info(bytes(18) + b"Box0\x00")["name"] == "Box0"
