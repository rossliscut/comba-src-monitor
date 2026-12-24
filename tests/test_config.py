# -*- coding: utf-8 -*-
from __future__ import print_function

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import comba_src_monitor as csm


class TestConfig(unittest.TestCase):
    def test_defaults_validate(self):
        cfg = csm.load_config(None)
        self.assertEqual(cfg["src_host"], "127.0.0.1")
        self.assertEqual(cfg["network"]["alarm_level"], "error")
        self.assertTrue(cfg["network"]["auto_clear"])
        self.assertEqual(cfg["qr"]["qr_audio_name"], "qr_read_success")

    def test_example_file(self):
        path = os.path.join(ROOT, "config.example.json")
        cfg = csm.load_config(path)
        self.assertEqual(cfg["status_port"], 19204)

    def test_non_ascii_error_msg(self):
        cfg = csm.default_config()
        cfg["network"]["error_msg"] = u"网络断开"
        with self.assertRaises(csm.ConfigError):
            csm.validate_config(cfg)

    def test_audio_name_with_wav(self):
        cfg = csm.default_config()
        cfg["qr"]["qr_audio_name"] = "qr_read_success.wav"
        with self.assertRaises(csm.ConfigError):
            csm.validate_config(cfg)

    def test_audio_name_too_long(self):
        cfg = csm.default_config()
        cfg["qr"]["qr_audio_name"] = "abcdefghijklmnopqrstu"
        with self.assertRaises(csm.ConfigError):
            csm.validate_config(cfg)

    def test_audio_name_bad_charset(self):
        cfg = csm.default_config()
        cfg["qr"]["qr_audio_name"] = "bad/name"
        with self.assertRaises(csm.ConfigError):
            csm.validate_config(cfg)

    def test_non_positive_interval(self):
        cfg = csm.default_config()
        cfg["network"]["ping_interval_sec"] = 0
        with self.assertRaises(csm.ConfigError):
            csm.validate_config(cfg)

    def test_non_positive_threshold(self):
        cfg = csm.default_config()
        cfg["network"]["fail_threshold"] = 0
        with self.assertRaises(csm.ConfigError):
            csm.validate_config(cfg)

    def test_invalid_alarm_level(self):
        cfg = csm.default_config()
        cfg["network"]["alarm_level"] = "fatal"
        with self.assertRaises(csm.ConfigError):
            csm.validate_config(cfg)

    def test_load_overlay_and_cli_override(self):
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            with open(path, "w") as fh:
                json.dump({"network": {"server_ip": "10.0.0.8"}}, fh)
            cfg = csm.load_config(path)
            self.assertEqual(cfg["network"]["server_ip"], "10.0.0.8")
            parser = csm.build_parser()
            args = parser.parse_args(
                ["run", "--config", path, "--server-ip", "10.0.0.9"]
            )
            cfg = csm.load_runtime_config(args)
            self.assertEqual(cfg["network"]["server_ip"], "10.0.0.9")
        finally:
            os.remove(path)

    def test_missing_config_file(self):
        with self.assertRaises(csm.ConfigError):
            csm.load_config("/tmp/does-not-exist-comba-src-monitor.json")


if __name__ == "__main__":
    unittest.main()
