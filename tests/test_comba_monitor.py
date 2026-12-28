# -*- coding: utf-8 -*-
"""comba_monitor.py 单元测试（Ping 状态机 + 急停 PGV 读码播报 + 二维码自动重定位）。"""

import enum
import json
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


def _install_fake_syspy():
    syspy_pkg = types.ModuleType("syspy")
    rbk_mod = types.ModuleType("syspy.rbk")
    rbk_sim_mod = types.ModuleType("syspy.rbkSim")

    class MoveStatus(enum.IntEnum):
        NONE = 0
        RUNNING = 1
        FINISHED = 3
        FAILED = 4
        SUSPENDED = 5

    class BasicModule:
        def __init__(self):
            pass

    class SimModule:
        pass

    rbk_mod.MoveStatus = MoveStatus
    rbk_mod.BasicModule = BasicModule
    rbk_sim_mod.SimModule = SimModule

    sys.modules["syspy"] = syspy_pkg
    sys.modules["syspy.rbk"] = rbk_mod
    sys.modules["syspy.rbkSim"] = rbk_sim_mod
    return MoveStatus


MoveStatus = _install_fake_syspy()
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE) if os.path.basename(_HERE) == "tests" else _HERE
sys.path.insert(0, _ROOT)
import comba_monitor  # noqa: E402


class FakeRobot:
    def __init__(self, current_map="ceshi_1-1", confidence=0.1):
        self.ctrl = {"emc": False, "driverEmc": False, "softEMC": False}
        self.pgv_data = {"pgvs": []}
        self.info_data = {"current_map": current_map}
        self.loc_data = {"x": 0.0, "y": 0.0, "angle": 0.0, "confidence": confidence}
        self.sound_calls = []
        self.stop_calls = []
        self.warnings_set = []
        self.warnings_cleared = []
        self.service_calls = []
        self.logs = []
        self.infos = []

    def controller(self):
        return self.ctrl

    def pgv(self):
        return self.pgv_data

    def robotInfo(self):
        return self.info_data

    def loc(self):
        return self.loc_data

    def setSound(self, name, loop):
        self.sound_calls.append((name, loop))

    def stopSound(self, flag):
        self.stop_calls.append(flag)

    def setUserWarning(self, code, msg):
        self.warnings_set.append((code, msg))

    def clearWarning(self, code):
        self.warnings_cleared.append(code)

    def callService(self, plugin, func, param):
        self.service_calls.append((plugin, func, json.loads(param)))
        return "{}"

    def logInfo(self, msg):
        self.logs.append(("INFO", msg))

    def logWarn(self, msg):
        self.logs.append(("WARN", msg))

    def logError(self, msg):
        self.logs.append(("ERROR", msg))

    def setInfo(self, text):
        self.infos.append(json.loads(text))


class FakeProc:
    def __init__(self, results):
        self._results = list(results)
        self.killed = False

    def poll(self):
        if len(self._results) > 1:
            return self._results.pop(0)
        return self._results[0]

    def kill(self):
        self.killed = True
        self._results = [-9]


class FakeClock:
    def __init__(self, start=100.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, sec):
        self.now += sec


class TestCombaMonitor(unittest.TestCase):
    def test_ping_fsm_triggers_warning_and_recovers_nonblocking(self):
        clock = FakeClock()
        robot = FakeRobot()
        procs = [
            FakeProc([None, 1]),
            FakeProc([None, 1]),
            FakeProc([1]),
            FakeProc([None, 0]),
        ]

        with patch.object(comba_monitor.time, "monotonic", clock):
            mod = comba_monitor.Module(
                robot,
                {
                    "ping_target_ip": "10.0.0.1",
                    "ping_interval_sec": 2.0,
                    "ping_fail_threshold": 3,
                    "ping_recover_threshold": 1,
                    "net_warning_code": 55901,
                    "enable_qr_reloc": False,
                },
            )
            mod._spawn_ping = lambda ip, to: procs.pop(0)

            self.assertTrue(mod.periodRun(robot))
            clock.advance(0.02)
            self.assertTrue(mod.periodRun(robot))
            clock.advance(0.02)
            self.assertTrue(mod.periodRun(robot))
            self.assertEqual(mod._ping_fail_count, 1)
            self.assertEqual(robot.warnings_set, [])

            clock.advance(2.1)
            mod.periodRun(robot)
            clock.advance(0.02)
            mod.periodRun(robot)
            clock.advance(0.02)
            mod.periodRun(robot)
            self.assertEqual(mod._ping_fail_count, 2)

            clock.advance(2.1)
            mod.periodRun(robot)
            clock.advance(0.02)
            mod.periodRun(robot)
            self.assertTrue(mod._net_down)
            self.assertEqual(robot.warnings_set[0][0], 55901)
            self.assertEqual(robot.sound_calls, [])
            self.assertEqual(robot.stop_calls, [])

            clock.advance(2.1)
            mod.periodRun(robot)
            clock.advance(0.02)
            mod.periodRun(robot)
            clock.advance(0.02)
            mod.periodRun(robot)
            self.assertFalse(mod._net_down)
            self.assertEqual(robot.warnings_cleared, [55901])

    def test_ping_hung_process_killed_after_guard_timeout(self):
        clock = FakeClock()
        robot = FakeRobot()
        hung = FakeProc([None])

        with patch.object(comba_monitor.time, "monotonic", clock):
            mod = comba_monitor.Module(
                robot,
                {"ping_timeout_sec": 1, "ping_fail_threshold": 1, "enable_qr_reloc": False},
            )
            mod._spawn_ping = lambda ip, to: hung
            mod.periodRun(robot)
            clock.advance(1.0)
            mod.periodRun(robot)
            self.assertFalse(hung.killed)

            clock.advance(2.0)
            mod.periodRun(robot)
            self.assertTrue(hung.killed)
            self.assertTrue(mod._net_down)

    def test_emc_qr_reads_smap_and_calls_netprotocol_reloc_once(self):
        clock = FakeClock()
        robot = FakeRobot(current_map="demo_map")
        sample_smap = {
            "advancedAreaList": [
                {
                    "className": "AreaShielded",
                    "instanceName": "01",
                    "posGroup": [
                        {"x": 6.028, "y": -1.124},
                        {"x": 6.028, "y": 3.157},
                        {"x": 0.502, "y": 3.157},
                        {"x": 0.502, "y": -1.124},
                    ],
                    "property": [{"key": "ShieldLaser", "boolValue": True}],
                }
            ]
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "demo_map.smap"), "w", encoding="utf-8") as fh:
                json.dump(sample_smap, fh)

            with patch.object(comba_monitor.time, "monotonic", clock):
                mod = comba_monitor.Module(
                    robot,
                    {
                        "enable_ping_monitor": False,
                        "enable_qr_reloc": True,
                        "smap_dir": tmpdir,
                        "play_hold_sec": 4.0,
                    },
                )
                # 启动时未拍急停，不读 .smap
                mod.periodRun(robot)
                self.assertIsNone(mod._cached_reloc_center)

                # 拍急停 + 读到码 986 -> 上升沿读取 .smap，播报 qr_read_success 且调一次 NetProtocol/reloc
                robot.ctrl["emc"] = True
                robot.pgv_data = {
                    "pgvs": [{"device_address": 1, "is_DMT_detected": True, "tag_value": 986}]
                }
                clock.advance(0.1)
                mod.periodRun(robot)
                self.assertEqual(mod._cached_map_name, "demo_map")
                self.assertAlmostEqual(mod._cached_reloc_center[0], 3.265, places=3)
                self.assertAlmostEqual(mod._cached_reloc_center[1], 1.0165, places=3)
                self.assertEqual(robot.sound_calls[-1], ("qr_read_success", False))
                self.assertEqual(len(robot.service_calls), 1)
                plugin, func, payload = robot.service_calls[0]
                self.assertEqual((plugin, func), ("NetProtocol", "reloc"))
                self.assertAlmostEqual(payload["x"], 3.265, places=3)
                self.assertAlmostEqual(payload["y"], 1.0165, places=3)
                self.assertEqual(payload["length"], 1.0)
                self.assertIn("angle", payload)
                self.assertNotIn("center_x", payload)
                self.assertNotIn("isAuto", payload)
                self.assertNotIn("home", payload)
                self.assertIn("angle_scatter", payload)

                # 停留在同一张码上不重复调重定位
                clock.advance(0.5)
                mod.periodRun(robot)
                self.assertEqual(len(robot.service_calls), 1)

                # 4s 后切回 emc_triggered，松开急停后停音
                clock.advance(4.0)
                mod.periodRun(robot)
                self.assertEqual(robot.sound_calls[-1], ("emc_triggered", True))
                robot.ctrl["emc"] = False
                clock.advance(0.02)
                mod.periodRun(robot)
                self.assertEqual(robot.stop_calls, [True])

                # 中途原位修改 demo_map.smap 二维码区域坐标 -> 下次拍急停自动重新读取新坐标
                updated_smap = {
                    "advancedAreaList": [
                        {
                            "className": "AreaShielded",
                            "instanceName": "01",
                            "posGroup": [
                                {"x": 10.0, "y": 20.0},
                                {"x": 12.0, "y": 20.0},
                                {"x": 12.0, "y": 24.0},
                                {"x": 10.0, "y": 24.0},
                            ],
                            "property": [{"key": "ShieldLaser", "boolValue": True}],
                        }
                    ]
                }
                with open(os.path.join(tmpdir, "demo_map.smap"), "w", encoding="utf-8") as fh:
                    json.dump(updated_smap, fh)

                robot.ctrl["emc"] = True
                robot.pgv_data = {
                    "pgvs": [{"device_address": 1, "is_DMT_detected": True, "tag_value": 987}]
                }
                clock.advance(2.0)
                mod.periodRun(robot)
                self.assertEqual(len(robot.service_calls), 2)
                self.assertAlmostEqual(robot.service_calls[1][2]["x"], 11.0, places=3)
                self.assertAlmostEqual(robot.service_calls[1][2]["y"], 22.0, places=3)

    def test_qr_reloc_manual_center_and_low_confidence_guard(self):
        clock = FakeClock()
        robot = FakeRobot(confidence=0.95)
        with patch.object(comba_monitor.time, "monotonic", clock):
            mod = comba_monitor.Module(
                robot,
                {
                    "enable_ping_monitor": False,
                    "enable_qr_reloc": True,
                    "reloc_center_x": 1.5,
                    "reloc_center_y": -2.0,
                    "reloc_only_when_low_confidence": True,
                    "reloc_confidence_threshold": 0.5,
                },
            )
            robot.ctrl["emc"] = True
            robot.pgv_data = {
                "pgvs": [{"device_address": 1, "is_DMT_detected": True, "tag_value": 10}]
            }
            mod.periodRun(robot)
            # 置信度 0.95 >= 0.5 -> 跳过重定位
            self.assertEqual(robot.service_calls, [])

            # 置信度跌到 0.1 且换到新码 11 -> 触发重定位
            clock.advance(2.0)
            robot.loc_data["confidence"] = 0.1
            robot.pgv_data = {
                "pgvs": [{"device_address": 1, "is_DMT_detected": True, "tag_value": 11}]
            }
            mod.periodRun(robot)
            self.assertEqual(len(robot.service_calls), 1)
            self.assertEqual(robot.service_calls[0][2]["x"], 1.5)
            self.assertEqual(robot.service_calls[0][2]["y"], -2.0)

    def test_qr_window_temporarily_suppresses_net_warning_then_restores(self):
        clock = FakeClock()
        robot = FakeRobot()
        with patch.object(comba_monitor.time, "monotonic", clock):
            mod = comba_monitor.Module(
                robot,
                {
                    "ping_fail_threshold": 1,
                    "play_hold_sec": 4.0,
                    "net_warning_code": 55901,
                    "enable_qr_reloc": False,
                },
            )
            mod._spawn_ping = lambda ip, to: FakeProc([1])

            mod.periodRun(robot)
            clock.advance(0.02)
            mod.periodRun(robot)
            self.assertTrue(mod._net_warning_raised)

            robot.ctrl["emc"] = True
            robot.pgv_data = {
                "pgvs": [{"device_address": 1, "is_DMT_detected": True, "tag_value": 62}]
            }
            clock.advance(0.05)
            mod.periodRun(robot)
            self.assertFalse(mod._net_warning_raised)
            self.assertEqual(robot.warnings_cleared[-1], 55901)

            clock.advance(4.2)
            mod.periodRun(robot)
            self.assertTrue(mod._net_warning_raised)

    def test_qr_reloc_reloads_when_map_switches_while_emc_held(self):
        """复现现场问题：急停保持期间从无 TagArea 的旧图切到新图，触发重定位时自动重读新图。"""
        clock = FakeClock()
        robot = FakeRobot(current_map="cs1222_1")
        robot.info_data = {"map_name": "cs1222_1"}
        with tempfile.TemporaryDirectory() as tmpdir:
            # 旧图只有普通 AdvancedArea，没有 TagArea
            old_smap = {
                "advancedAreaList": [
                    {
                        "className": "AdvancedArea",
                        "instanceName": "01",
                        "posGroup": [
                            {"x": -0.57, "y": -2.42},
                            {"x": 15.802, "y": -2.42},
                            {"x": 15.802, "y": 1.425},
                            {"x": -0.57, "y": 1.425},
                        ],
                    }
                ]
            }
            # 新图有 TagArea 和 tagPosList
            new_smap = {
                "advancedAreaList": [
                    {
                        "className": "TagArea",
                        "instanceName": "01",
                        "posGroup": [
                            {"x": 5.045, "y": -2.407},
                            {"x": 5.045, "y": 1.136},
                            {"x": 1.425, "y": 1.136},
                            {"x": 1.425, "y": -2.407},
                        ],
                    }
                ],
                "tagPosList": [
                    {"tagValue": 1321, "x": 2.567, "y": -0.369},
                ],
            }
            with open(os.path.join(tmpdir, "cs1222_1.smap"), "w", encoding="utf-8") as fh:
                json.dump(old_smap, fh)
            with open(os.path.join(tmpdir, "ceshi_1-2.smap"), "w", encoding="utf-8") as fh:
                json.dump(new_smap, fh)

            with patch.object(comba_monitor.time, "monotonic", clock):
                mod = comba_monitor.Module(
                    robot,
                    {
                        "enable_ping_monitor": False,
                        "enable_qr_reloc": True,
                        "smap_dir": tmpdir,
                    },
                )
                # 1) 在旧图拍下急停并读码 -> 无 TagArea，跳过重定位不乱跳
                robot.ctrl["emc"] = True
                robot.pgv_data = {
                    "pgvs": [{"device_address": 1, "is_DMT_detected": True, "tag_value": 1321}]
                }
                mod.periodRun(robot)
                self.assertEqual(robot.service_calls, [])

                # 2) 急停未松开，离开码后切图到 ceshi_1-2，再推到码 1321
                robot.pgv_data = {"pgvs": [{"device_address": 1, "is_DMT_detected": False, "tag_value": 0}]}
                clock.advance(0.02)
                mod.periodRun(robot)
                clock.advance(0.6)
                mod.periodRun(robot)

                robot.info_data = {"map_name": "ceshi_1-2"}
                robot.pgv_data = {
                    "pgvs": [{"device_address": 1, "is_DMT_detected": True, "tag_value": 1321}]
                }
                clock.advance(2.0)
                mod.periodRun(robot)

                self.assertEqual(len(robot.service_calls), 1)
                self.assertAlmostEqual(robot.service_calls[0][2]["x"], 3.235, places=3)
                self.assertAlmostEqual(robot.service_calls[0][2]["y"], -0.6355, places=3)

    def test_qr_reloc_matches_tag_area_by_tag_value_and_reloads_on_mtime(self):
        """多 TagArea 地图按 tag_value 选对应区域；急停保持期间原地改图也能因 mtime 变化重读。"""
        clock = FakeClock()
        robot = FakeRobot(current_map="multi_tag")
        robot.info_data = {"map_name": "multi_tag"}
        with tempfile.TemporaryDirectory() as tmpdir:
            smap_path = os.path.join(tmpdir, "multi_tag.smap")
            smap_v1 = {
                "advancedAreaList": [
                    {
                        "className": "TagArea",
                        "instanceName": "A",
                        "posGroup": [
                            {"x": 0.0, "y": 0.0},
                            {"x": 2.0, "y": 0.0},
                            {"x": 2.0, "y": 2.0},
                            {"x": 0.0, "y": 2.0},
                        ],
                    },
                    {
                        "className": "TagArea",
                        "instanceName": "B",
                        "posGroup": [
                            {"x": 10.0, "y": 10.0},
                            {"x": 14.0, "y": 10.0},
                            {"x": 14.0, "y": 14.0},
                            {"x": 10.0, "y": 14.0},
                        ],
                    },
                ],
                "tagPosList": [
                    {"tagValue": 1001, "x": 1.0, "y": 1.0},
                    {"tagValue": 2002, "x": 12.5, "y": 11.5},
                ],
            }
            with open(smap_path, "w", encoding="utf-8") as fh:
                json.dump(smap_v1, fh)
            os.utime(smap_path, (1000.0, 1000.0))

            with patch.object(comba_monitor.time, "monotonic", clock):
                mod = comba_monitor.Module(
                    robot,
                    {
                        "enable_ping_monitor": False,
                        "enable_qr_reloc": True,
                        "smap_dir": tmpdir,
                    },
                )
                robot.ctrl["emc"] = True
                robot.pgv_data = {
                    "pgvs": [{"device_address": 1, "is_DMT_detected": True, "tag_value": 2002}]
                }
                mod.periodRun(robot)
                # 应命中区域 B 的中心 (12, 12)
                self.assertEqual(len(robot.service_calls), 1)
                self.assertAlmostEqual(robot.service_calls[0][2]["x"], 12.0, places=3)
                self.assertAlmostEqual(robot.service_calls[0][2]["y"], 12.0, places=3)

                # 急停不松开，原地修改区域 B 坐标并推进 mtime
                smap_v2 = {
                    "advancedAreaList": [
                        {
                            "className": "TagArea",
                            "instanceName": "B",
                            "posGroup": [
                                {"x": 20.0, "y": 30.0},
                                {"x": 24.0, "y": 30.0},
                                {"x": 24.0, "y": 34.0},
                                {"x": 20.0, "y": 34.0},
                            ],
                        }
                    ],
                    "tagPosList": [{"tagValue": 3003, "x": 21.0, "y": 31.0}],
                }
                with open(smap_path, "w", encoding="utf-8") as fh:
                    json.dump(smap_v2, fh)
                os.utime(smap_path, (2000.0, 2000.0))

                robot.pgv_data = {
                    "pgvs": [{"device_address": 1, "is_DMT_detected": True, "tag_value": 3003}]
                }
                clock.advance(2.0)
                mod.periodRun(robot)
                self.assertEqual(len(robot.service_calls), 2)
                self.assertAlmostEqual(robot.service_calls[1][2]["x"], 22.0, places=3)
                self.assertAlmostEqual(robot.service_calls[1][2]["y"], 32.0, places=3)

    def test_exception_in_period_run_never_escapes(self):
        clock = FakeClock()
        robot = FakeRobot()
        robot.controller = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        with patch.object(comba_monitor.time, "monotonic", clock):
            mod = comba_monitor.Module(robot, {"enable_ping_monitor": False, "enable_qr_reloc": False})
            self.assertTrue(mod.periodRun(robot))
            self.assertTrue(any(lvl == "ERROR" for lvl, _ in robot.logs))


if __name__ == "__main__":
    unittest.main(verbosity=2)
