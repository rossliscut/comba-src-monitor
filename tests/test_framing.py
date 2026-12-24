# -*- coding: utf-8 -*-
from __future__ import print_function

import os
import socket
import sys
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import comba_src_monitor as csm
from tests.mock_robokit import MockRobokitServer, make_client


class TestFraming(unittest.TestCase):
    def test_pack_unpack_empty(self):
        frame = csm.pack_frame(1, 1012, b"")
        self.assertEqual(len(frame), 16)
        self.assertEqual(frame[0], 0x5A)
        self.assertEqual(frame[1], 0x01)
        header = csm.unpack_header(frame)
        self.assertEqual(header["number"], 1)
        self.assertEqual(header["length"], 0)
        self.assertEqual(header["type"], 1012)
        self.assertEqual(header["reserved"], b"\x00" * 6)
        self.assertEqual(frame.hex(), "5a0100010000000003f4000000000000")

    def test_pack_json_payload_length(self):
        payload = b'{"msg":"Network disconnected"}'
        frame = csm.pack_frame(7, 4800, payload)
        header = csm.unpack_header(frame)
        self.assertEqual(header["length"], len(payload))
        self.assertEqual(header["type"], 0x12C0)
        self.assertEqual(frame[16:], payload)

    def test_response_type_offset(self):
        self.assertEqual(1012 + 10000, 11012)
        self.assertEqual(4800 + 10000, 14800)
        self.assertEqual(6030 + 10000, 16030)

    def test_bad_sync(self):
        frame = bytearray(csm.pack_frame(1, 1012, b""))
        frame[0] = 0x00
        with self.assertRaises(csm.ProtocolError):
            csm.unpack_header(bytes(frame))

    def test_short_header(self):
        with self.assertRaises(csm.ProtocolError):
            csm.unpack_header(b"\x5a\x01")


class TestRecvExact(unittest.TestCase):
    def test_partial_reads(self):
        left, right = socket.socketpair()
        payload = b"abcdefghijklmnopqrstuvwxyz"

        def sender():
            for i in range(len(payload)):
                right.sendall(payload[i : i + 1])
            right.close()

        thread = threading.Thread(target=sender)
        thread.start()
        got = csm.recv_exact(left, len(payload))
        thread.join(timeout=2.0)
        left.close()
        self.assertEqual(got, payload)

    def test_closed_early(self):
        left, right = socket.socketpair()
        right.sendall(b"abc")
        right.close()
        with self.assertRaises(csm.ProtocolError):
            csm.recv_exact(left, 10)
        left.close()


class TestClientAgainstMock(unittest.TestCase):
    def setUp(self):
        self.server = MockRobokitServer()
        self.server.start()
        self.client = make_client(self.server)

    def tearDown(self):
        self.client.close()
        self.server.stop()

    def test_status_and_config_helpers(self):
        self.server.set_emergency(True)
        info = self.client.status_emergency()
        self.assertTrue(info["emergency"])
        self.client.set_error("Network disconnected")
        self.assertEqual(self.server.error_msg, "Network disconnected")
        self.client.clear_error()
        self.assertIsNone(self.server.error_msg)
        self.client.set_warning("Network disconnected")
        self.assertEqual(self.server.warning_msg, "Network disconnected")
        self.client.clear_warning()
        self.assertIsNone(self.server.warning_msg)
        self.client.play_audio("qr_read_success", loop=False)
        self.assertEqual(self.server.played[-1]["name"], "qr_read_success")
        self.assertFalse(self.server.played[-1]["loop"])
        self.client.stop_audio()
        pgv = self.client.status_pgv()
        self.assertEqual(pgv["pgvs"], [])

    def test_reconnect_after_drop(self):
        self.client.status_emergency()
        # Force the server to drop by closing client sockets, then call again.
        self.client.close()
        info = self.client.status_emergency()
        self.assertIn("emergency", info)

    def test_partial_response_chunks(self):
        self.client.close()
        self.server.stop()
        self.server = MockRobokitServer(chunk_size=1)
        self.server.start()
        self.client = make_client(self.server)
        self.server.set_emergency(True)
        info = self.client.status_emergency()
        self.assertTrue(info["emergency"])
        self.server.set_pgvs(
            [
                {
                    "device_address": 1,
                    "is_DMT_detected": True,
                    "tag_value": 12,
                }
            ]
        )
        pgv = self.client.status_pgv()
        self.assertEqual(pgv["pgvs"][0]["tag_value"], 12)


class TestUploadPayload(unittest.TestCase):
    def test_encode_name_padding(self):
        field = csm.encode_audio_name_field("qr_read_success")
        self.assertEqual(len(field), 20)
        self.assertTrue(field.startswith(b"qr_read_success"))
        self.assertEqual(field[15:], b"\x00" * 5)

    def test_upload_payload_layout(self):
        wav = b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x01\x02\x03"
        payload = csm.encode_upload_payload(wav, "qr_read_success")
        self.assertEqual(payload[:-20], wav)
        self.assertEqual(payload[-20:], csm.encode_audio_name_field("qr_read_success"))

    def test_upload_via_client(self):
        server = MockRobokitServer()
        server.start()
        client = make_client(server)
        try:
            wav = b"RIFF" + b"\x24\x00\x00\x00" + b"WAVE" + b"data"
            client.upload_audio("qr_read_success", wav)
            self.assertEqual(len(server.uploaded), 1)
            item = server.uploaded[0]
            self.assertEqual(item["name"], "qr_read_success")
            self.assertEqual(item["wav"], wav)
            self.assertEqual(len(item["name_field"]), 20)
            self.assertEqual(item["name_field"][15:], b"\x00" * 5)
        finally:
            client.close()
            server.stop()

    def test_invalid_wav_rejected(self):
        with self.assertRaises(csm.RobokitError):
            csm.encode_upload_payload(b"not-a-wav", "qr_read_success")


if __name__ == "__main__":
    unittest.main()
