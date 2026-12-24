# -*- coding: utf-8 -*-
from __future__ import print_function

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import comba_src_monitor as csm
from tests.mock_robokit import MockRobokitServer, make_client, make_config


class SeqPing(object):
    def __init__(self, values):
        self.values = list(values)

    def __call__(self, host, timeout):
        if not self.values:
            return True
        return bool(self.values.pop(0))


class TestNetworkMonitor(unittest.TestCase):
    def setUp(self):
        self.server = MockRobokitServer()
        self.server.start()
        self.client = make_client(self.server)

    def tearDown(self):
        self.client.close()
        self.server.stop()

    def _monitor(self, ping_values, **net):
        cfg = make_config(self.server, network=net)
        return csm.NetworkMonitor(cfg, self.client, ping_fn=SeqPing(ping_values)), cfg

    def test_raise_error_after_fail_threshold(self):
        mon, _cfg = self._monitor([False, False, False])
        mon.step()
        mon.step()
        self.assertEqual(self.server.calls_of(csm.API_SET_ERROR), [])
        mon.step()
        calls = self.server.calls_of(csm.API_SET_ERROR)
        self.assertEqual(len(calls), 1)
        self.assertTrue(mon.alarm_latched)
        self.assertEqual(self.server.error_msg, "Network disconnected")

    def test_no_spam_while_still_down(self):
        mon, _cfg = self._monitor([False, False, False, False, False])
        for _ in range(5):
            mon.step()
        self.assertEqual(len(self.server.calls_of(csm.API_SET_ERROR)), 1)

    def test_auto_clear_on_recovery(self):
        mon, _cfg = self._monitor([False, False, False, True, True])
        for _ in range(5):
            mon.step()
        self.assertEqual(len(self.server.calls_of(csm.API_SET_ERROR)), 1)
        self.assertEqual(len(self.server.calls_of(csm.API_CLEAR_ERROR)), 1)
        self.assertFalse(mon.alarm_latched)
        self.assertIsNone(self.server.error_msg)

    def test_auto_clear_false_keeps_alarm(self):
        mon, _cfg = self._monitor(
            [False, False, False, True, True, True], auto_clear=False
        )
        for _ in range(6):
            mon.step()
        self.assertEqual(len(self.server.calls_of(csm.API_SET_ERROR)), 1)
        self.assertEqual(len(self.server.calls_of(csm.API_CLEAR_ERROR)), 0)
        self.assertTrue(mon.alarm_latched)

    def test_warning_level_uses_4802_4803(self):
        mon, _cfg = self._monitor(
            [False, False, False, True, True], alarm_level="warning"
        )
        for _ in range(5):
            mon.step()
        self.assertEqual(len(self.server.calls_of(csm.API_SET_WARNING)), 1)
        self.assertEqual(len(self.server.calls_of(csm.API_CLEAR_WARNING)), 1)
        self.assertEqual(len(self.server.calls_of(csm.API_SET_ERROR)), 0)

    def test_retry_when_src_raise_fails(self):
        self.server.fail_apis.add(csm.API_SET_ERROR)
        mon, _cfg = self._monitor([False, False, False, False])
        mon.step()
        mon.step()
        mon.step()
        self.assertFalse(mon.alarm_latched)
        self.assertEqual(len(self.server.calls_of(csm.API_SET_ERROR)), 1)
        self.server.fail_apis.clear()
        mon.step()
        self.assertTrue(mon.alarm_latched)
        self.assertEqual(len(self.server.calls_of(csm.API_SET_ERROR)), 2)

    def test_retry_when_src_clear_fails(self):
        mon, _cfg = self._monitor([False, False, False, True, True, True])
        mon.step()
        mon.step()
        mon.step()
        self.assertTrue(mon.alarm_latched)
        self.server.fail_apis.add(csm.API_CLEAR_ERROR)
        mon.step()
        mon.step()
        self.assertTrue(mon.alarm_latched)
        self.assertEqual(len(self.server.calls_of(csm.API_CLEAR_ERROR)), 1)
        self.server.fail_apis.clear()
        mon.step()
        self.assertFalse(mon.alarm_latched)
        self.assertEqual(len(self.server.calls_of(csm.API_CLEAR_ERROR)), 2)

    def test_src_reconnect_then_raise(self):
        mon, _cfg = self._monitor([False, False, False])
        self.client.close()
        mon.step()
        mon.step()
        mon.step()
        self.assertTrue(mon.alarm_latched)
        self.assertEqual(self.server.error_msg, "Network disconnected")


if __name__ == "__main__":
    unittest.main()
