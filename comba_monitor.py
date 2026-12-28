# -*- coding: utf-8 -*-
"""
SRC 周期脚本（periodRun）：单线程非阻塞合并实现三项功能：
1. Ping 断网报警（Warning 55901 + 55901.wav）
2. 急停 PGV 读码提示音（emc_triggered.wav / qr_read_success.wav）
3. 急停读码自动重定位（调用 NetProtocol/reloc，无需走网络、无需手动确认）

启用方式：
- 将本脚本推送到车端 Userpy/comba_monitor.py；
- 在 Roboshop 模型文件（robot.model）中启用 `periodRun` 设备，scriptName 填 `Userpy/comba_monitor.py`；
- 车端音频目录放置：
  - `55901.wav`（中泰双语「网络连接断开」，由 useErrorCode=true 自动播报）
  - `emc_triggered.wav`（由原 `54004.wav` 改名，急停期间循环播报）
  - `qr_read_success.wav`（中泰双语「读码成功」，急停读码时插播一次）

单线程零阻塞设计：
- Ping 检测采用 IDLE / PINGING 双态状态机 + subprocess.Popen 非阻塞拉起 + poll() 轮询；
- 每次拍下急停（上升沿）时读取一次当前地图 .smap 并刷新二维码区域中心点，既兼容中途改图，又保证 20ms 周期内无反复读盘；
- 急停读到新二维码时，播报读码成功提示音并调用一次非阻塞 `r.callService("NetProtocol", "reloc", ...)`；
- 非急停状态下不调用 setSound/stopSound，绝不干扰正常导航音。
"""

import json
import os
import subprocess
import sys
import time

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (_THIS_DIR, os.path.join(_THIS_DIR, "syspy")):
    if _p not in sys.path:
        sys.path.append(_p)

from syspy.rbk import BasicModule, MoveStatus
from syspy.rbkSim import SimModule

# =====================================================================
# 现场可调配置区（periodRun 无外部入参，直接在此修改后推送脚本即可生效）
# =====================================================================
CONFIG = {
    # --- 1. Ping 断网检测配置 ---
    "enable_ping_monitor": True,          # 是否启用 Ping 断网检测
    "ping_target_ip": "192.168.119.105",  # Ping 目标 IP（当前为测试机 IP，上线时改为现场网关或交换机 IP）
    "ping_interval_sec": 2.0,             # 两次 Ping 之间的间隔（秒）
    "ping_timeout_sec": 1,                # 单次 ping -W 超时（整数秒，>=1）
    "ping_fail_threshold": 3,             # 连续失败达到该次数判定断网并报 Warning
    "ping_recover_threshold": 1,          # 连续成功达到该次数判定恢复并消警
    "net_warning_code": 55901,            # 断网用户报警码（官方范围 55900~55999，对应 55901.wav）
    "net_warning_msg": "Network ping timeout",

    # --- 2. 急停 PGV 读码播报配置 ---
    "enable_emc_qr_prompt": True,         # 是否启用急停读码播报
    "sound_name": "qr_read_success",      # 读码成功插播音频名（不含 .wav）
    "idle_sound_name": "emc_triggered",   # 急停常规循环音频名（原 54004.wav 改名；留空 "" 则静音）
    "play_hold_sec": 4.0,                 # 单次读码播报保持时长（秒，略大于音频时长）
    "pgv_device_address": -1,             # 监控的 PGV device_address，-1 表示任意 PGV
    "require_physical_emc": True,         # True 仅物理急停 emc；False 含 driverEmc/softEMC
    "leave_debounce_sec": 0.5,            # 离开二维码防抖时长（秒）
    "min_play_interval_sec": 1.0,         # 两次读码播报最短冷却（秒）

    # --- 3. 急停读码自动重定位配置 ---
    "enable_qr_reloc": True,              # 是否在急停读到新码时自动调 NetProtocol/reloc 重定位
    "smap_dir": "/usr/local/etc/.SeerRobotics/rbk/resources/maps",
    "reloc_map_name": "",                 # 留空自动读取当前地图名；也可手动指定地图名（不含 .smap）
    "reloc_center_x": None,               # 手动兜底坐标 X（None 表示自动从 .smap 二维码区域解析）
    "reloc_center_y": None,               # 手动兜底坐标 Y（None 表示自动从 .smap 二维码区域解析）
    "reloc_length": 1.0,                  # 重定位搜索区域边长（m）
    "reloc_initial_angle": 0.0,           # 重定位初始角（rad）
    "reloc_angle_scatter": 3.14159,       # 重定位角度搜索范围（rad）
    "reloc_only_when_low_confidence": False,  # True 时仅在定位置信度低于阈值时重定位；False 读码即重定位
    "reloc_confidence_threshold": 0.5,    # 低置信度判断阈值（仅上面为 True 时生效）
}

LOG_PREFIX = "[comba_monitor]"
PING_STATE_IDLE = 0
PING_STATE_RUNNING = 1
ERROR_LOG_THROTTLE_SEC = 5.0
INFO_REPORT_INTERVAL_SEC = 1.0


def _strip_wav_suffix(name: str) -> str:
    cleaned = name.strip()
    if cleaned.lower().endswith(".wav"):
        cleaned = cleaned[:-4]
    return cleaned


def _point_in_polygon(px: float, py: float, pts) -> bool:
    """射线法判断点 (px, py) 是否位于多边形 pts 内部或边界上。"""
    n = len(pts)
    if n < 3:
        return False
    eps = 1e-6
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        # 边界快速判定
        if (
            min(xi, xj) - eps <= px <= max(xi, xj) + eps
            and min(yi, yj) - eps <= py <= max(yi, yj) + eps
        ):
            cross = (px - xi) * (yj - yi) - (py - yi) * (xj - xi)
            if abs(cross) <= eps * max(1.0, abs(xj - xi) + abs(yj - yi)):
                return True
        if (yi > py) != (yj > py):
            x_intersect = xi + (py - yi) * (xj - xi) / (yj - yi)
            if px <= x_intersect + eps:
                inside = not inside
        j = i
    return inside


def _extract_qr_areas_and_tags_from_smap(smap_data: dict):
    """
    从 .smap JSON 中提取：
      1) qr_areas: 所有二维码/激光屏蔽定位区域列表，每项为 (centroid, pts)
         仅匹配 AreaShielded 或 className 含 dmt/pgv/tag/qr（如 TagArea）的区域，
         不再回退到普通 AdvancedArea，避免把车重定位到非二维码区域导致无法切换定位模式。
      2) tag_positions: tagPosList 中各 tagValue -> (x, y) 映射（键统一转 str）。
    """
    if not isinstance(smap_data, dict):
        return [], {}

    def _parse_poly(area):
        pts_raw = area.get("posGroup")
        if not isinstance(pts_raw, list) or not pts_raw:
            return None, None
        pts = []
        for pt in pts_raw:
            if isinstance(pt, dict) and "x" in pt and "y" in pt:
                pts.append((float(pt["x"]), float(pt["y"])))
        if not pts:
            return None, None
        cx = sum(p[0] for p in pts) / len(pts)
        cy = sum(p[1] for p in pts) / len(pts)
        return (cx, cy), pts

    def _is_qr_shield_area(area):
        if area.get("className") == "AreaShielded":
            props = area.get("property") or []
            for p in props:
                if isinstance(p, dict) and p.get("key") in ("ShieldLaser", "ShieldVirtualLaser"):
                    if p.get("boolValue") is True:
                        return True
            return True
        name = str(area.get("className", "")).lower()
        return any(k in name for k in ("dmt", "pgv", "tag", "qr"))

    qr_areas = []
    areas = smap_data.get("advancedAreaList")
    if isinstance(areas, list):
        for area in areas:
            if isinstance(area, dict) and _is_qr_shield_area(area):
                center, pts = _parse_poly(area)
                if center is not None:
                    qr_areas.append((center, pts))

    tag_positions = {}
    tags = smap_data.get("tagPosList")
    if isinstance(tags, list):
        for item in tags:
            if not isinstance(item, dict):
                continue
            tv = item.get("tagValue")
            if tv is None or "x" not in item or "y" not in item:
                continue
            try:
                tag_positions[str(tv)] = (float(item["x"]), float(item["y"]))
            except (TypeError, ValueError):
                pass

    return qr_areas, tag_positions


def _select_qr_area_center(qr_areas, tag_positions, tag_value=None):
    """按当前读到的 tag_value 优先选择包含该码坐标的二维码区域中心，否则返回首个二维码区域中心。"""
    if not qr_areas:
        return None
    if tag_value is not None and tag_positions:
        pos = tag_positions.get(str(tag_value))
        if pos is not None:
            tx, ty = pos
            for center, pts in qr_areas:
                if _point_in_polygon(tx, ty, pts):
                    return center
    return qr_areas[0][0]


def _extract_qr_area_center_from_smap(smap_data: dict, tag_value=None):
    """
    从 .smap JSON 提取二维码定位区域中心点 (cx, cy)。
    若提供 tag_value 且 tagPosList 中存在该码，则优先返回包含该码的 TagArea/AreaShielded 中心；
    若地图中没有任何二维码定位区域，返回 None。
    """
    qr_areas, tag_positions = _extract_qr_areas_and_tags_from_smap(smap_data)
    return _select_qr_area_center(qr_areas, tag_positions, tag_value=tag_value)


class Module(BasicModule):
    """单线程非阻塞周期脚本：Ping 断网报警 + 急停 PGV 读码播报 + 二维码自动重定位。"""

    def __init__(self, r: SimModule, args=None):
        super(Module, self).__init__()

        self.script_args = args if isinstance(args, dict) else {}
        self.script_status = MoveStatus.NONE
        self._cfg = dict(CONFIG)
        self._apply_args(self.script_args)

        # Ping 单线程状态机
        self._ping_state = PING_STATE_IDLE
        self._ping_proc = None
        self._ping_start_ts = -1e9
        self._last_ping_done_ts = -1e9
        self._ping_fail_count = 0
        self._ping_ok_count = 0
        self._net_down = False
        self._net_warning_raised = False

        # 急停 PGV 读码状态机
        self._was_emc_active = False
        self._active_tag = None
        self._active_dev = None
        self._lost_since = None
        self._last_play_ts = -1e9
        self._play_until = -1e9
        self._played_count = 0

        # 地图二维码区域缓存（急停上升沿刷新；触发重定位前若切图或 .smap 更新也即时重读）
        self._cached_map_name = None
        self._cached_map_mtime = None
        self._cached_qr_areas = []
        self._cached_tag_positions = {}
        self._cached_reloc_center = None
        self._reloc_count = 0

        # 运行期辅助状态
        self._period_started = False
        self._last_err_log_ts = -1e9
        self._last_report_ts = -1e9
        self._report_info = {}

        r.logInfo(
            f"{LOG_PREFIX} init: ping_enabled={self._cfg['enable_ping_monitor']}, "
            f"ping_ip={self._cfg['ping_target_ip']}, "
            f"interval={self._cfg['ping_interval_sec']}s, "
            f"fail_th={self._cfg['ping_fail_threshold']}, "
            f"warn_code={self._cfg['net_warning_code']}, "
            f"emc_qr_enabled={self._cfg['enable_emc_qr_prompt']}, "
            f"qr_reloc_enabled={self._cfg['enable_qr_reloc']}, "
            f"sound={self._cfg['sound_name']}, "
            f"idle_sound={self._cfg['idle_sound_name'] or '<mute>'}"
        )

    def _apply_args(self, args):
        if not isinstance(args, dict):
            return

        for key in (
            "enable_ping_monitor",
            "enable_emc_qr_prompt",
            "require_physical_emc",
            "enable_qr_reloc",
            "reloc_only_when_low_confidence",
        ):
            if key in args and isinstance(args[key], bool):
                self._cfg[key] = args[key]

        for key in ("ping_target_ip", "net_warning_msg", "smap_dir", "reloc_map_name"):
            if key in args and isinstance(args[key], str):
                self._cfg[key] = args[key].strip()

        if "sound_name" in args and isinstance(args["sound_name"], str) and args["sound_name"].strip():
            self._cfg["sound_name"] = _strip_wav_suffix(args["sound_name"])
        else:
            self._cfg["sound_name"] = _strip_wav_suffix(str(self._cfg["sound_name"]))

        if "idle_sound_name" in args and isinstance(args["idle_sound_name"], str):
            self._cfg["idle_sound_name"] = _strip_wav_suffix(args["idle_sound_name"])
        else:
            self._cfg["idle_sound_name"] = _strip_wav_suffix(str(self._cfg["idle_sound_name"]))

        for key, min_val in (
            ("ping_interval_sec", 0.5),
            ("play_hold_sec", 0.5),
            ("leave_debounce_sec", 0.0),
            ("min_play_interval_sec", 0.0),
            ("reloc_length", 0.1),
            ("reloc_angle_scatter", 0.0),
            ("reloc_confidence_threshold", 0.0),
        ):
            val = args.get(key)
            if isinstance(val, (int, float)) and val >= min_val:
                self._cfg[key] = float(val)

        if "reloc_initial_angle" in args and isinstance(args["reloc_initial_angle"], (int, float)):
            self._cfg["reloc_initial_angle"] = float(args["reloc_initial_angle"])

        for key in ("reloc_center_x", "reloc_center_y"):
            if key in args:
                val = args[key]
                if val is None or isinstance(val, (int, float)):
                    self._cfg[key] = None if val is None else float(val)

        for key, min_val in (
            ("ping_timeout_sec", 1),
            ("ping_fail_threshold", 1),
            ("ping_recover_threshold", 1),
        ):
            val = args.get(key)
            if isinstance(val, int) and val >= min_val:
                self._cfg[key] = val

        if "net_warning_code" in args and isinstance(args["net_warning_code"], int):
            code = args["net_warning_code"]
            if 55900 <= code <= 55999:
                self._cfg["net_warning_code"] = code

        if "pgv_device_address" in args and isinstance(args["pgv_device_address"], int):
            self._cfg["pgv_device_address"] = args["pgv_device_address"]

    # -----------------------------------------------------------------
    # 子模块 1：单线程非阻塞 Ping 状态机
    # -----------------------------------------------------------------
    def _spawn_ping(self, target_ip: str, timeout_sec: int):
        """非阻塞拉起单次 ping 子进程（可在单测中 patch）。"""
        return subprocess.Popen(
            ["ping", "-c", "1", "-W", str(int(timeout_sec)), target_ip],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _cleanup_ping_proc(self):
        proc = self._ping_proc
        self._ping_proc = None
        self._ping_state = PING_STATE_IDLE
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.kill()
                proc.poll()
        except Exception:
            pass

    def _step_ping_fsm(self, r: SimModule, now: float):
        if not self._cfg["enable_ping_monitor"]:
            return
        target_ip = self._cfg["ping_target_ip"]
        if not target_ip:
            return

        timeout_sec = int(self._cfg["ping_timeout_sec"])
        interval_sec = float(self._cfg["ping_interval_sec"])

        if self._ping_state == PING_STATE_IDLE:
            if (now - self._last_ping_done_ts) < interval_sec:
                return
            self._ping_proc = self._spawn_ping(target_ip, timeout_sec)
            self._ping_start_ts = now
            self._ping_state = PING_STATE_RUNNING
            return

        proc = self._ping_proc
        if proc is None:
            self._ping_state = PING_STATE_IDLE
            return

        rc = proc.poll()
        if rc is None:
            if (now - self._ping_start_ts) >= (timeout_sec + 1.5):
                try:
                    proc.kill()
                    proc.poll()
                except Exception:
                    pass
                rc = -1
            else:
                return

        self._ping_proc = None
        self._ping_state = PING_STATE_IDLE
        self._last_ping_done_ts = now

        if rc == 0:
            self._ping_fail_count = 0
            self._ping_ok_count += 1
            if self._net_down and self._ping_ok_count >= self._cfg["ping_recover_threshold"]:
                self._net_down = False
                r.logInfo(
                    f"{LOG_PREFIX} ping recovered: target={target_ip} "
                    f"(ok_count={self._ping_ok_count})"
                )
        else:
            self._ping_ok_count = 0
            self._ping_fail_count += 1
            if (not self._net_down) and self._ping_fail_count >= self._cfg["ping_fail_threshold"]:
                self._net_down = True
                r.logWarn(
                    f"{LOG_PREFIX} ping down: target={target_ip} "
                    f"(fail_count={self._ping_fail_count})"
                )

    def _sync_net_warning(self, r: SimModule, suppress_for_qr: bool):
        code = int(self._cfg["net_warning_code"])
        should_raise = self._net_down and (not suppress_for_qr)

        if should_raise and not self._net_warning_raised:
            msg = f"{self._cfg['net_warning_msg']} ({self._cfg['ping_target_ip']})"
            r.setUserWarning(code, msg)
            self._net_warning_raised = True
            r.logWarn(f"{LOG_PREFIX} raise warning {code}: {msg}")
        elif (not should_raise) and self._net_warning_raised:
            r.clearWarning(code)
            self._net_warning_raised = False
            r.logInfo(
                f"{LOG_PREFIX} clear warning {code} "
                f"(net_down={self._net_down}, suppress_for_qr={suppress_for_qr})"
            )

    # -----------------------------------------------------------------
    # 子模块 2：地图二维码区域缓存 + 非阻塞重定位
    # -----------------------------------------------------------------
    def _resolve_current_map_name(self, r: SimModule) -> str:
        if self._cfg["reloc_map_name"]:
            name = self._cfg["reloc_map_name"]
            return name[:-5] if name.endswith(".smap") else name

        for getter in ("robotInfo", "loc"):
            fn = getattr(r, getter, None)
            if callable(fn):
                try:
                    info = fn()
                    if isinstance(info, dict):
                        cur = info.get("current_map") or info.get("map_name")
                        if isinstance(cur, str) and cur.strip():
                            cur = cur.strip()
                            return cur[:-5] if cur.endswith(".smap") else cur
                except Exception:
                    pass

        # 兜底：取地图目录下最新修改的非 default.smap 文件
        smap_dir = self._cfg["smap_dir"]
        if smap_dir and os.path.isdir(smap_dir):
            candidates = []
            for fname in os.listdir(smap_dir):
                if fname.endswith(".smap") and fname != "default.smap":
                    full = os.path.join(smap_dir, fname)
                    try:
                        candidates.append((os.path.getmtime(full), fname[:-5]))
                    except OSError:
                        pass
            if candidates:
                candidates.sort(reverse=True)
                return candidates[0][1]
        return ""

    def _refresh_reloc_center(self, r: SimModule, reason: str = "emc"):
        """读取当前 .smap，刷新二维码定位区域与 tagPosList 缓存。"""
        if self._cfg["reloc_center_x"] is not None and self._cfg["reloc_center_y"] is not None:
            self._cached_map_name = "<manual>"
            self._cached_map_mtime = None
            self._cached_qr_areas = []
            self._cached_tag_positions = {}
            self._cached_reloc_center = (
                float(self._cfg["reloc_center_x"]),
                float(self._cfg["reloc_center_y"]),
            )
            return self._cached_reloc_center

        map_name = self._resolve_current_map_name(r)
        if not map_name:
            self._cached_map_name = None
            self._cached_map_mtime = None
            self._cached_qr_areas = []
            self._cached_tag_positions = {}
            self._cached_reloc_center = None
            return None

        smap_path = os.path.join(self._cfg["smap_dir"], f"{map_name}.smap")
        if not os.path.isfile(smap_path):
            r.logWarn(f"{LOG_PREFIX} smap not found for reloc: {smap_path}")
            self._cached_map_name = map_name
            self._cached_map_mtime = None
            self._cached_qr_areas = []
            self._cached_tag_positions = {}
            self._cached_reloc_center = None
            return None

        try:
            mtime = os.path.getmtime(smap_path)
            with open(smap_path, "r", encoding="utf-8") as fh:
                smap_data = json.load(fh)
            qr_areas, tag_positions = _extract_qr_areas_and_tags_from_smap(smap_data)
            center = _select_qr_area_center(qr_areas, tag_positions)
            self._cached_map_name = map_name
            self._cached_map_mtime = mtime
            self._cached_qr_areas = qr_areas
            self._cached_tag_positions = tag_positions
            self._cached_reloc_center = center
            if center is not None:
                r.logInfo(
                    f"{LOG_PREFIX} loaded QR reloc areas ({reason}) from {map_name}.smap: "
                    f"areas={len(qr_areas)}, tags={len(tag_positions)}, "
                    f"default=({center[0]:.3f}, {center[1]:.3f})"
                )
            else:
                r.logWarn(f"{LOG_PREFIX} no QR/TagArea found in {map_name}.smap ({reason})")
            return center
        except Exception as exc:
            r.logError(f"{LOG_PREFIX} parse smap {smap_path} failed: {exc}")
            self._cached_map_name = map_name
            self._cached_map_mtime = None
            self._cached_qr_areas = []
            self._cached_tag_positions = {}
            self._cached_reloc_center = None
            return None

    def _get_reloc_center(self, r: SimModule, tag_value=None):
        """
        获取当前地图对应的二维码区域中心点：
        - 若配置了手工中心点直接返回；
        - 每次触发重定位前校验当前 map_name 与 .smap mtime，切图或改图时自动重读；
        - 优先返回包含当前 tag_value 的 TagArea 中心，未命中则回退首个 TagArea 中心。
        """
        if self._cfg["reloc_center_x"] is not None and self._cfg["reloc_center_y"] is not None:
            return (
                float(self._cfg["reloc_center_x"]),
                float(self._cfg["reloc_center_y"]),
            )

        cur_map = self._resolve_current_map_name(r)
        cur_mtime = None
        if cur_map:
            smap_path = os.path.join(self._cfg["smap_dir"], f"{cur_map}.smap")
            try:
                if os.path.isfile(smap_path):
                    cur_mtime = os.path.getmtime(smap_path)
            except OSError:
                cur_mtime = None

        need_reload = (
            cur_map != self._cached_map_name
            or cur_mtime != self._cached_map_mtime
        )
        if need_reload:
            self._refresh_reloc_center(r, reason="map_changed")

        return _select_qr_area_center(
            self._cached_qr_areas,
            self._cached_tag_positions,
            tag_value=tag_value,
        )

    def _trigger_qr_reloc(self, r: SimModule, tag_value):
        """急停读到新二维码时调用一次非阻塞 NetProtocol/reloc。"""
        if not self._cfg["enable_qr_reloc"]:
            return

        if self._cfg["reloc_only_when_low_confidence"]:
            try:
                loc = r.loc()
                if isinstance(loc, dict):
                    conf = loc.get("confidence")
                    if isinstance(conf, (int, float)) and conf >= self._cfg["reloc_confidence_threshold"]:
                        r.logInfo(
                            f"{LOG_PREFIX} skip reloc: confidence={conf:.3f} "
                            f">= {self._cfg['reloc_confidence_threshold']}"
                        )
                        return
            except Exception:
                pass

        center = self._get_reloc_center(r, tag_value=tag_value)
        if center is None:
            r.logWarn(f"{LOG_PREFIX} skip reloc for tag={tag_value}: no QR area center available")
            return

        # NetProtocol/reloc 的手动重定位参数与官方 reloc.py 一致：x、y、angle、length、angle_scatter。
        # 角度单位为弧度。不传 isAuto / home，避免走自动重定位或回 Home。
        payload = json.dumps(
            {
                "x": center[0],
                "y": center[1],
                "angle": float(self._cfg["reloc_initial_angle"]),
                "length": float(self._cfg["reloc_length"]),
                "angle_scatter": float(self._cfg["reloc_angle_scatter"]),
            }
        )
        ret = r.callService("NetProtocol", "reloc", payload)
        self._reloc_count += 1
        r.logInfo(
            f"{LOG_PREFIX} QR reloc triggered: tag={tag_value}, "
            f"map={self._cached_map_name or '<manual>'}, "
            f"center=({center[0]:.3f},{center[1]:.3f}), "
            f"count={self._reloc_count}, ret={ret}"
        )

    # -----------------------------------------------------------------
    # 子模块 3：急停 PGV 读码播报状态机
    # -----------------------------------------------------------------
    def _is_emc_active(self, r: SimModule) -> bool:
        ctrl = r.controller()
        if not isinstance(ctrl, dict):
            return False
        if self._cfg["require_physical_emc"]:
            return bool(ctrl.get("emc", False))
        return bool(
            ctrl.get("emc", False)
            or ctrl.get("driverEmc", False)
            or ctrl.get("softEMC", False)
        )

    def _read_detected_tag(self, r: SimModule):
        pgv_data = r.pgv()
        if not isinstance(pgv_data, dict):
            return None, None
        pgvs = pgv_data.get("pgvs")
        if not isinstance(pgvs, list):
            return None, None

        target_dev = self._cfg["pgv_device_address"]
        for item in pgvs:
            if not isinstance(item, dict):
                continue
            dev_addr = item.get("device_address")
            if target_dev >= 0 and dev_addr != target_dev:
                continue
            if not bool(item.get("is_DMT_detected", False)):
                continue
            tag_value = item.get("tag_value")
            if tag_value is None:
                continue
            return dev_addr, tag_value
        return None, None

    def _step_emc_qr_fsm(self, r: SimModule, now: float) -> bool:
        if not self._cfg["enable_emc_qr_prompt"]:
            return False

        emc_active = self._is_emc_active(r)

        if not emc_active:
            if self._was_emc_active:
                r.stopSound(True)
                r.logInfo(
                    f"{LOG_PREFIX} emc released, sound stopped "
                    f"(played_count={self._played_count}, reloc_count={self._reloc_count})"
                )
                self._was_emc_active = False
                self._active_tag = None
                self._active_dev = None
                self._lost_since = None
                self._play_until = -1e9
            return False

        if not self._was_emc_active:
            self._was_emc_active = True
            self._active_tag = None
            self._active_dev = None
            self._lost_since = None
            self._play_until = -1e9
            r.logInfo(f"{LOG_PREFIX} emc active, QR prompt & reloc monitoring started")
            if self._cfg["enable_qr_reloc"]:
                self._refresh_reloc_center(r)

        dev_addr, tag_value = self._read_detected_tag(r)
        if tag_value is not None:
            self._lost_since = None
            if tag_value != self._active_tag:
                if (now - self._last_play_ts) >= self._cfg["min_play_interval_sec"]:
                    self._active_tag = tag_value
                    self._active_dev = dev_addr
                    self._last_play_ts = now
                    self._play_until = now + self._cfg["play_hold_sec"]
                    self._played_count += 1
                    r.logInfo(
                        f"{LOG_PREFIX} QR read: tag={tag_value}, dev={dev_addr}, "
                        f"play={self._cfg['sound_name']}, "
                        f"hold={self._cfg['play_hold_sec']}s, count={self._played_count}"
                    )
                    self._trigger_qr_reloc(r, tag_value)
        else:
            if self._active_tag is not None:
                if self._lost_since is None:
                    self._lost_since = now
                elif (now - self._lost_since) >= self._cfg["leave_debounce_sec"]:
                    r.logInfo(
                        f"{LOG_PREFIX} left QR tag={self._active_tag}, armed for next read"
                    )
                    self._active_tag = None
                    self._active_dev = None
                    self._lost_since = None

        playing_qr = now < self._play_until
        if playing_qr:
            r.setSound(self._cfg["sound_name"], False)
        elif self._cfg["idle_sound_name"]:
            r.setSound(self._cfg["idle_sound_name"], True)
        else:
            r.stopSound(True)

        return playing_qr

    def _report(self, r: SimModule, now: float):
        if (now - self._last_report_ts) < INFO_REPORT_INTERVAL_SEC:
            return
        self._last_report_ts = now
        self._report_info = {
            "ping_target_ip": self._cfg["ping_target_ip"],
            "ping_fail_count": self._ping_fail_count,
            "net_down": self._net_down,
            "net_warning_raised": self._net_warning_raised,
            "emc_active": self._was_emc_active,
            "playing_qr": now < self._play_until,
            "active_tag": self._active_tag,
            "played_count": self._played_count,
            "reloc_count": self._reloc_count,
            "cached_map": self._cached_map_name,
        }
        r.setInfo(json.dumps(self._report_info))

    # -----------------------------------------------------------------
    # 周期脚本入口（每控制周期 20ms 调用一次，严格零阻塞）
    # -----------------------------------------------------------------
    def periodRun(self, r: SimModule) -> bool:
        now = time.monotonic()
        try:
            if not self._period_started:
                self._period_started = True
                r.logInfo(f"{LOG_PREFIX} periodRun started")

            self._step_ping_fsm(r, now)
            playing_qr = self._step_emc_qr_fsm(r, now)
            self._sync_net_warning(r, suppress_for_qr=playing_qr)
            self._report(r, now)
        except Exception as exc:
            if (now - self._last_err_log_ts) >= ERROR_LOG_THROTTLE_SEC:
                self._last_err_log_ts = now
                r.logError(f"{LOG_PREFIX} periodRun exception: {exc}")
        return True

    def run(self, r: SimModule, args) -> MoveStatus:
        self.script_status = MoveStatus.FINISHED
        r.logWarn(f"{LOG_PREFIX} run() called directly; please enable via robot.model periodRun")
        return self.script_status

    def suspend(self, r: SimModule):
        self.script_status = MoveStatus.SUSPENDED

    def cancel(self, r: SimModule):
        self._cleanup_ping_proc()
        if self._net_warning_raised:
            r.clearWarning(int(self._cfg["net_warning_code"]))
            self._net_warning_raised = False
        if self._was_emc_active:
            r.stopSound(True)
            self._was_emc_active = False
        self.script_status = MoveStatus.NONE


if __name__ == "__main__":
    pass
