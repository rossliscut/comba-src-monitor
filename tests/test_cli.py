# -*- coding: utf-8 -*-
from __future__ import print_function

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import comba_src_monitor as csm
from tests.mock_robokit import MockRobokitServer


class TestCli(unittest.TestCase):
    def test_help_without_command(self):
        rc = csm.main([])
        self.assertEqual(rc, 2)

    def test_check_against_mock(self):
        server = MockRobokitServer()
        ports = server.start()
        try:
            server.set_emergency(False)
            rc = csm.main(
                [
                    "check",
                    "--src-host",
                    "127.0.0.1",
                    "--status-port",
                    str(ports["status"]),
                    "--config-port",
                    str(ports["config"]),
                    "--other-port",
                    str(ports["other"]),
                    "--server-ip",
                    "127.0.0.1",
                    "--log-file",
                    "",
                ]
            )
            self.assertEqual(rc, 0)
        finally:
            server.stop()

    def test_upload_and_test_audio(self):
        server = MockRobokitServer()
        ports = server.start()
        wav_path = os.path.join(ROOT, "assets", "qr_read_success.wav")
        try:
            rc = csm.main(
                [
                    "upload-audio",
                    "--file",
                    wav_path,
                    "--name",
                    "qr_read_success",
                    "--src-host",
                    "127.0.0.1",
                    "--status-port",
                    str(ports["status"]),
                    "--config-port",
                    str(ports["config"]),
                    "--other-port",
                    str(ports["other"]),
                    "--log-file",
                    "",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(server.uploaded[0]["name"], "qr_read_success")
            rc = csm.main(
                [
                    "test-audio",
                    "--name",
                    "qr_read_success",
                    "--src-host",
                    "127.0.0.1",
                    "--status-port",
                    str(ports["status"]),
                    "--config-port",
                    str(ports["config"]),
                    "--other-port",
                    str(ports["other"]),
                    "--log-file",
                    "",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(server.played[-1]["loop"], False)
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
