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


class FakeClock(object):
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, sec):
        self.now += float(sec)


def tag_item(addr, value, detected=True):
    return {
        "device_address": addr,
        "is_DMT_detected": detected,
        "tag_value": value,
        "tag_diff_x": 0,
        "tag_diff_y": 0,
        "tag_diff_angle": 0,
        "error_code": 0,
        "warning_code": 0,
    }


class TestQrHelpers(unittest.TestCase):
    def test_valid_by_dmt_flag(self):
        self.assertTrue(csm.pgv_is_valid_tag({"is_DMT_detected": True, "tag_value": ""}))
        self.assertFalse(csm.pgv_is_valid_tag({"is_DMT_detected": False, "tag_value": 9}))

    def test_valid_by_tag_value_when_flag_absent(self):
        self.assertTrue(csm.pgv_is_valid_tag({"tag_value": 15}))
        self.assertFalse(csm.pgv_is_valid_tag({"tag_value": ""}))
        self.assertFalse(csm.pgv_is_valid_tag({}))

    def test_device_filter(self):
        payload = {"pgvs": [tag_item(1, 10), tag_item(2, 20)]}
        selected = csm.select_active_tag(payload, ["2"])
        self.assertEqual(selected, (("2", "20"),))
        all_tags = csm.select_active_tag(payload, [])
        self.assertEqual(all_tags, (("1", "10"), ("2", "20")))


class TestQrMonitor(unittest.TestCase):
    def setUp(self):
        self.server = MockRobokitServer()
        self.server.start()
        self.client = make_client(self.server)
        self.clock = FakeClock()

    def tearDown(self):
        self.client.close()
        self.server.stop()

    def _monitor(self, **qr):
        cfg = make_config(self.server, qr=qr)
        return csm.QrMonitor(cfg, self.client, clock=self.clock)

    def _play_count(self):
        return len(self.server.calls_of(csm.API_PLAY_AUDIO))

    def test_non_estop_ignored(self):
        mon = self._monitor()
        self.server.set_emergency(False)
        self.server.set_pgvs([tag_item(1, 8)])
        mon.step()
        mon.step()
        self.assertEqual(self._play_count(), 0)
        self.assertEqual(self.server.calls_of(csm.API_STATUS_PGV), [])

    def test_rising_edge_plays_once(self):
        mon = self._monitor()
        self.server.set_emergency(True)
        self.server.set_pgvs([])
        mon.step()
        self.assertEqual(self._play_count(), 0)
        self.server.set_pgvs([tag_item(1, 8)])
        mon.step()
        self.assertEqual(self._play_count(), 1)
        played = self.server.played[-1]
        self.assertEqual(played["name"], "qr_read_success")
        self.assertFalse(played["loop"])

    def test_same_tag_no_repeat(self):
        mon = self._monitor()
        self.server.set_emergency(True)
        self.server.set_pgvs([tag_item(1, 8)])
        for _ in range(6):
            mon.step()
        self.assertEqual(self._play_count(), 1)

    def test_leave_and_return_plays_again(self):
        mon = self._monitor(leave_debounce_polls=2)
        self.server.set_emergency(True)
        self.server.set_pgvs([tag_item(1, 8)])
        mon.step()
        self.assertEqual(self._play_count(), 1)
        self.server.set_pgvs([])
        mon.step()
        self.assertEqual(self._play_count(), 1)
        mon.step()
        self.server.set_pgvs([tag_item(1, 8)])
        mon.step()
        self.assertEqual(self._play_count(), 2)

    def test_switch_to_new_tag_plays(self):
        mon = self._monitor()
        self.server.set_emergency(True)
        self.server.set_pgvs([tag_item(1, 8)])
        mon.step()
        self.server.set_pgvs([tag_item(1, 9)])
        mon.step()
        self.assertEqual(self._play_count(), 2)

    def test_debounce_ignores_brief_dropout(self):
        mon = self._monitor(leave_debounce_polls=3)
        self.server.set_emergency(True)
        self.server.set_pgvs([tag_item(1, 8)])
        mon.step()
        self.server.set_pgvs([])
        mon.step()
        mon.step()
        self.server.set_pgvs([tag_item(1, 8)])
        mon.step()
        self.assertEqual(self._play_count(), 1)

    def test_cooldown_defers_replay(self):
        mon = self._monitor(leave_debounce_polls=1, play_cooldown_sec=1.0)
        self.server.set_emergency(True)
        self.server.set_pgvs([tag_item(1, 8)])
        mon.step()
        self.assertEqual(self._play_count(), 1)
        self.server.set_pgvs([])
        mon.step()
        self.server.set_pgvs([tag_item(1, 8)])
        mon.step()
        self.assertEqual(self._play_count(), 1)
        self.clock.advance(1.0)
        mon.step()
        self.assertEqual(self._play_count(), 2)

    def test_device_filter_ignores_other_reader(self):
        mon = self._monitor(device_addresses=[2])
        self.server.set_emergency(True)
        self.server.set_pgvs([tag_item(1, 8)])
        mon.step()
        self.assertEqual(self._play_count(), 0)
        self.server.set_pgvs([tag_item(2, 8)])
        mon.step()
        self.assertEqual(self._play_count(), 1)

    def test_soft_emc_alone_does_not_activate(self):
        mon = self._monitor()
        self.server.emergency["emergency"] = False
        self.server.emergency["soft_emc"] = True
        self.server.set_pgvs([tag_item(1, 8)])
        mon.step()
        self.assertEqual(self._play_count(), 0)

    def test_estop_release_resets_session(self):
        mon = self._monitor()
        self.server.set_emergency(True)
        self.server.set_pgvs([tag_item(1, 8)])
        mon.step()
        self.assertEqual(self._play_count(), 1)
        self.server.set_emergency(False)
        mon.step()
        self.server.set_emergency(True)
        mon.step()
        self.assertEqual(self._play_count(), 2)

    def test_tag_value_fallback_without_dmt_flag(self):
        mon = self._monitor()
        self.server.set_emergency(True)
        self.server.set_pgvs([{"device_address": 1, "tag_value": 33}])
        mon.step()
        self.assertEqual(self._play_count(), 1)


if __name__ == "__main__":
    unittest.main()
