"""Frame parsing, signing, session-id extraction and a full handshake against FakeModule."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from _loader import api  # noqa: E402
from fake_module import FakeModule  # noqa: E402

# Verbatim shape of the module's CONNECT reply captured on 2026-12-04 (secrets masked).
REAL_CONNECT_REPLY = (
    '<Response  id="1" source="00:0B:6C:00:00:01" target="android_app_EXAMPLE" '
    'protocolType="NHK" protocolVersion="1.0" type="CONNECT">\r\n'
    '<Authentication id="2" username="user***" sc="7D157D8D">\r\n'
    "</Authentication>\r\n</Response>"
)
REAL_STATUS_REPLY = (
    '<Response  id="514" source="00:0B:6C:00:00:01" target="android_app_EXAMPLE" '
    'protocolType="NHK" protocolVersion="1.0" type="STATUS">\r\n<Interface>\r\n<Date>2026-12-04T15:09:55</Date>\r\n'
    "<Settings>\r\n<Name>Brana</Name>\r\n<Location>0, 0</Location>\r\n</Settings>\r\n"
    "<Events>\r\n<LastEvent>3</LastEvent>\r\n</Events>\r\n</Interface>\r\n"
    '<Devices>\r\n<Device id="1">\r\n<Properties>\r\n<DoorStatus>closed</DoorStatus>\r\n'
    "<Obstruct>0</Obstruct>\r\n</Properties>\r\n<Events>\r\n<LastEvent>44</LastEvent>\r\n</Events>\r\n"
    "<Scheduled>\r\n</Scheduled>\r\n</Device>\r\n</Devices>\r\n</Response>"
)
REAL_PUSH_EVENT = (
    '<Event id="63" source="00:0B:6C:00:00:01" target="android_app_EXAMPLE" protocolType="NHK" '
    'protocolVersion="1.0" type="CHANGE">\r\n<Timestamp>2026-12-04T15:25:15</Timestamp>\r\n'
    '<Devices>\r\n<Device id="1">\r\n<Properties>\r\n<DoorStatus>opening</DoorStatus>\r\n'
    "<Obstruct>0</Obstruct>\r\n</Properties>\r\n</Device>\r\n</Devices>\r\n</Event>"
)
REAL_ERROR_3 = (
    '<Response  id="513" source="00:0B:6C:00:00:01" target="android_app_EXAMPLE" protocolType="NHK" '
    'protocolVersion="1.0" type="STATUS">\r\n<Error><Code>3</Code>\r\n<Info>Sign or session error</Info>\r\n'
    "</Error>\r\n</Response>"
)


class ParsingTests(unittest.TestCase):
    def test_session_id_is_authentication_id_not_the_echoed_request_id(self):
        # Regression for the 2026-12-03 outage: the old code took the first id= (1).
        self.assertEqual(api.parse_connect_response(REAL_CONNECT_REPLY), ("7D157D8D", 2))

    def test_session_id_falls_back_to_response_id_when_authentication_has_none(self):
        xml = '<Response id="7" type="CONNECT"><Authentication username="u" sc="AABBCCDD"></Authentication></Response>'
        self.assertEqual(api.parse_connect_response(xml), ("AABBCCDD", 7))

    def test_non_connect_frames_are_not_connect_replies(self):
        self.assertIsNone(api.parse_connect_response(REAL_STATUS_REPLY))
        self.assertIsNone(api.parse_connect_response(REAL_ERROR_3))
        self.assertIsNone(api.parse_connect_response(""))
        self.assertIsNone(api.parse_connect_response(None))

    def test_attr_does_not_match_inside_longer_names(self):
        self.assertIsNone(api._attr('<A desc="x" device_id="3">', "sc"))
        self.assertIsNone(api._attr('<A device_id="3">', "id"))
        self.assertEqual(api._attr('<A id="3" sc="AA">', "sc"), "AA")

    def test_parse_error(self):
        self.assertEqual(api.parse_error(REAL_ERROR_3), (3, "Sign or session error"))
        self.assertIsNone(api.parse_error(REAL_STATUS_REPLY))
        self.assertIsNone(api.parse_error(None))

    def test_session_errors_raise_others_do_not(self):
        with self.assertRaises(api.NiceSessionError) as ctx:
            api.raise_for_session_error(REAL_ERROR_3, "local path")
        self.assertEqual(ctx.exception.code, 3)
        api.raise_for_session_error(REAL_STATUS_REPLY)
        api.raise_for_session_error(REAL_ERROR_3.replace("<Code>3<", "<Code>9<"))

    def test_door_status_from_status_reply_and_push_event(self):
        self.assertEqual(api.parse_door_statuses(REAL_STATUS_REPLY), {"1": "closed"})
        self.assertEqual(api.parse_door_statuses(REAL_PUSH_EVENT), {"1": "opening"})
        self.assertEqual(api.parse_door_statuses(REAL_ERROR_3), {})

    def test_obstruction_parses_status_and_events_per_device(self):
        xml = ('<Response type="STATUS"><Devices>'
               '<Device id="1"><Properties><Obstruct> 1 </Obstruct></Properties></Device>'
               '<Device id="2"><Properties><Obstruct>0</Obstruct></Properties></Device>'
               '<Device id="3"><Properties><DoorStatus>open</DoorStatus></Properties></Device>'
               '</Devices></Response>')
        self.assertEqual(api.parse_obstructions(xml), {"1": True, "2": False})
        event = ('<Event type="CHANGE"><Devices><Device id="2">'
                 '<Properties><Obstruct>1</Obstruct></Properties></Device></Devices></Event>')
        self.assertEqual(api.parse_obstructions(event), {"2": True})
        self.assertEqual(api.parse_obstructions(xml.replace('type="STATUS"', 'type="INFO"')), {})
        self.assertEqual(api.parse_obstructions("<Response type='STATUS'/>"), {})
        with self.assertLogs("mynice_under_test.api", "WARNING"):
            self.assertEqual(api.parse_obstructions(xml.replace("<Obstruct>0", "<Obstruct>bad")),
                             {"1": True, "2": None})
            self.assertEqual(api.parse_obstructions("<Response><Obstruct>1"), {})

    def test_t4_allowed_masks_are_parsed_per_device(self):
        xml = ('<Response type="INFO"><Devices>'
               '<Device id="1"><Services><T4Action perm="w"/></Services>'
               '<Properties><T4_allowed values="22"/></Properties></Device>'
               '<Device id="2"><Services><T4Action perm="rw"/></Services>'
               '<Properties><T4_allowed values="0x40"/></Properties></Device>'
               '<Device id="3"><Properties><T4_allowed values="ff"/></Properties></Device>'
               '<Device id="4"><Services><T4Action perm="r"/></Services>'
               '<Properties><T4_allowed values="ff"/></Properties></Device>'
               '</Devices></Response>')
        self.assertEqual(api.parse_t4_allowed(xml), {"1": 0x22, "2": 0x40})
        with self.assertRaises(api.NiceApiError):
            api.parse_t4_allowed(xml.replace('values="22"', 'values="no"'))
        with self.assertRaises(api.NiceApiError):
            api.parse_t4_allowed("<Response>")

    def test_mask_never_reveals_more_than_a_prefix(self):
        self.assertEqual(api.mask("android_app_EXAMPLE"), "andr***")
        self.assertEqual(api.mask("ab"), "***")
        self.assertEqual(api.mask(None), "<empty>")


class SigningTests(unittest.TestCase):
    def setUp(self):
        self.sess = api.NhkSession("MAC", "user", "ab" * 32, "ctrl")
        self.sess.derive("7D157D8D", "4F8CE5DF", 2)

    def test_session_key_derivation(self):
        want = hashlib.sha256(
            bytes.fromhex("ab" * 32)
            + bytes.fromhex("7D157D8D")[::-1]
            + bytes.fromhex("4F8CE5DF")[::-1]
        ).digest()
        self.assertEqual(self.sess.session_pw, want)

    def test_request_ids_carry_session_id_in_low_byte_and_counter_above(self):
        ids = [self.sess.next_id() for _ in range(3)]
        self.assertEqual(ids, [2 | (1 << 8), 2 | (2 << 8), 2 | (3 << 8)])

    def test_signed_frame_layout_and_signature(self):
        frame = self.sess.build_status()
        self.assertEqual(frame[0], 0x02)
        self.assertEqual(frame[-1], 0x03)
        xml = frame[1:-1].decode()
        self.assertIn("\r\n", xml)
        i = xml.index("<Sign>")
        prefix = xml[:i]
        want = base64.b64encode(
            hashlib.sha256(hashlib.sha256(prefix.encode()).digest() + self.sess.session_pw).digest()
        ).decode()
        self.assertIn(f"<Sign>{want}</Sign>", xml)

    def test_change_rejects_unknown_actions(self):
        with self.assertRaises(ValueError):
            self.sess.build_change("explode")

    def test_t4_change_has_single_device_and_valid_signature(self):
        frame = self.sess.build_t4_change("1", 5)
        xml = frame[1:-1].decode()
        self.assertIn('<Devices>\r\n      <Device id="1">', xml)
        self.assertIn("<T4Action>MDA1</T4Action>", xml)
        self.assertNotIn("<DoorAction>", xml)
        prefix = xml[:xml.index("<Sign>")]
        want = base64.b64encode(
            hashlib.sha256(hashlib.sha256(prefix.encode()).digest() + self.sess.session_pw).digest()
        ).decode()
        self.assertIn(f"<Sign>{want}</Sign>", xml)
        with self.assertRaises(api.NiceApiError):
            self.sess.build_t4_change('1"><bad', 5)
        with self.assertRaises(api.NiceApiError):
            self.sess.build_t4_change("1", 28)

    def test_connect_frame_is_unsigned_and_carries_challenge(self):
        s = api.NhkSession("MAC", "user", "ab" * 32, "ctrl")
        cc, frame = s.build_connect()
        xml = frame[1:-1].decode()
        self.assertIn(f'cc="{cc}"', xml)
        self.assertIn('type="CONNECT"', xml)
        self.assertNotIn("<Sign>", xml)


class TlsContextTests(unittest.TestCase):
    """The module's TLS stack is old; these settings were measured against the real module
    with OpenSSL 3.x (TLS 1.3 hello hangs, no secure renegotiation, 1024-bit DH + SHA1)."""

    def test_context_is_tls12_max_legacy_connect_and_unverified(self):
        import ssl

        ctx = api._ssl_context()
        self.assertEqual(ctx.maximum_version, ssl.TLSVersion.TLSv1_2)
        self.assertTrue(ctx.options & getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4))
        self.assertEqual(ctx.verify_mode, ssl.CERT_NONE)
        self.assertFalse(ctx.check_hostname)


class FrameReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_frames_split_across_chunks_and_back_to_back(self):
        client = api.NhkClient("127.0.0.1", 1)
        reader = asyncio.StreamReader()
        client._reader = reader
        a, b = "<A>one</A>", "<B>two</B>"
        data = b"\x02" + a.encode() + b"\x03\x02" + b.encode() + b"\x03"
        reader.feed_data(data[:7])
        task = asyncio.create_task(client.read_frame(1.0))
        await asyncio.sleep(0.01)
        reader.feed_data(data[7:])
        self.assertEqual(await task, a)
        self.assertEqual(await client.read_frame(1.0), b)
        self.assertIsNone(await client.read_frame(0.05))

    async def test_closed_socket_raises(self):
        client = api.NhkClient("127.0.0.1", 1)
        reader = asyncio.StreamReader()
        client._reader = reader
        reader.feed_eof()
        with self.assertRaises(api.NiceApiError):
            await client.read_frame(1.0)


class HandshakeAgainstFakeModuleTests(unittest.IsolatedAsyncioTestCase):
    """Full CONNECT/STATUS over a socket against the independent device model."""

    async def asyncSetUp(self):
        self.mod = FakeModule()
        self.port = await self.mod.start()
        self.addAsyncCleanup(self.mod.stop)
        p = patch.object(api, "_ssl_context", return_value=None)
        p.start()
        self.addCleanup(p.stop)

    async def test_connect_then_signed_status_is_accepted(self):
        c = api.NhkClient("127.0.0.1", self.port)
        await c.open()
        sess = await c.add_session(self.mod.mac, "tester", "ab" * 32, "android_app_x")
        self.assertEqual(sess.session_id, 2)  # Authentication id, not the echoed "1"
        await c.send_status(self.mod.mac)
        frame = await c.read_frame(2)
        self.assertEqual(api.parse_door_statuses(frame), {"1": "closed"})
        await c.close()

    async def test_old_behaviour_of_using_the_echoed_id_is_rejected_with_error_3(self):
        # Sanity check that FakeModule models the real failure: wrong session id => error 3.
        c = api.NhkClient("127.0.0.1", self.port)
        await c.open()
        with patch.object(api, "parse_connect_response", side_effect=lambda x: ("0000000A", 1)):
            await c.add_session(self.mod.mac, "tester", "ab" * 32, "android_app_x")
        await c.send_status(self.mod.mac)
        err = api.parse_error(await c.read_frame(2))
        self.assertEqual(err[0], 3)
        await c.close()

    async def test_probe_local_returns_door_status_and_sends_only_read_requests(self):
        status = await api.async_probe_local(
            "127.0.0.1", self.mod.mac, self.mod.creds(), port=self.port, timeout=3
        )
        self.assertEqual(status, "closed")
        self.assertEqual([t for t, _ in self.mod.requests], ["CONNECT", "STATUS"])
        self.assertEqual(self.mod.changes, [])

    async def test_reachability_check_opens_no_session(self):
        await api.async_check_reachable("127.0.0.1", self.port)
        await asyncio.sleep(0.05)
        self.assertEqual(self.mod.requests, [])  # no CONNECT: would kick the live session
        self.assertEqual(self.mod.connects, 0)

    async def test_reachability_check_fails_cleanly_for_a_closed_port(self):
        with self.assertRaises(api.NiceApiError):
            await api.async_check_reachable("127.0.0.1", 1, timeout=1)

    async def test_probe_local_wrong_password_is_a_session_error(self):
        creds = {**self.mod.creds(), "password": "cd" * 32}
        with self.assertRaises(api.NiceSessionError):
            await api.async_probe_local("127.0.0.1", self.mod.mac, creds, port=self.port, timeout=3)


if __name__ == "__main__":
    unittest.main()
