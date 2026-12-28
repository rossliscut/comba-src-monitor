# 京信项目 SRC 车端单线程周期脚本方案（断网报警 + 急停读码播报 + 二维码自动重定位）

本方案用一个单线程非阻塞 SRC 周期脚本 `Userpy/comba_monitor.py`（通过 `robot.model` 的 `periodRun` 设备每 20ms 驱动一次），在车端同时实现三项现场需求：

1. **Ping 断网语音报警**：非阻塞 `subprocess.Popen` + `poll()` 周期 Ping 网关/交换机（测试期可配为现场测试机 IP），连续失败达到阈值后报用户报警 `Warning 55901`（由 `useErrorCode=true` 自动循环播报 `55901.wav`）；Ping 恢复后自动消警。只判网络通断，不受调度程序重启/升级影响。
2. **急停 PGV 读码提示音**：物理急停期间，车端循环播报 `emc_triggered.wav`（由原 `54004.wav` 改名，避免 Warning 54004 抢占 `r.setSound()` 通道）；推车读到新二维码时立即插播一次 `qr_read_success.wav`（4.0s），播完后切回 `emc_triggered.wav`，松开急停后停音且不干扰正常导航音。若此时同时处于断网状态，4.0s 播报窗口内会临时消掉 `55901` 避免抢音，播完自动恢复。
3. **急停读码自动重定位（定位丢失推到二维码上自动定位）**：急停下 PGV 读到新二维码时，在播报提示音的同时自动调用一次车端本地非阻塞服务 `r.callService("NetProtocol", "reloc", json_str)`，无需走网络，也不需要手动在 Roboshop 上点确认定位。重定位目标坐标在**拍下急停（上升沿）**时从当前 `.smap` 解析一次，且每次触发重定位前会校验当前地图名（`r.robotInfo()["map_name"]`）与 `.smap` 修改时间，急停保持期间切图或改图也会即时重读；仅匹配真正的二维码/激光屏蔽定位区域（`TagArea`、`AreaShielded` 等），多区域时优先按 `tagPosList` 中当前读到的 `tag_value` 匹配对应区域中心；若当前地图没有二维码定位区域，则打告警日志并跳过重定位，避免落到普通区域导致无法切换为二维码定位模式。

---

## 一、车端部署清单

### 1. 音频文件（放入车端音频目录）

- `55901.wav`：中泰双语断网提示（中文「网络连接断开」+ 泰文 `การเชื่อมต่อเครือข่ายขาดหาย`，1.25x 语速，16kHz 单声道 16-bit PCM WAV）
- `qr_read_success.wav`：中泰双语读码成功提示
- `emc_triggered.wav`：**将车端原 `54004.wav` 改名为 `emc_triggered.wav`**（改名后原目录中不要再保留 `54004.wav`）

> 音频源文件在本机 `D:\workspace\comba-src-monitor\assets\`。

### 2. 周期脚本

将 `D:\workspace\comba-src-monitor\comba_monitor.py` 推送至车端 `Userpy/comba_monitor.py`（可通过 Roboshop 上传或 Robokit `19207` 端口 `4021` 协议推送）。

### 3. Roboshop 模型配置（`robot.model`）

- 启用 `periodRun` 设备，将 `scriptName` 设为 `Userpy/comba_monitor.py`；
- 保持音频配置 `useErrorCode=true`（用于自动播报 `55901.wav` 及其他系统报警音）。

---

## 二、脚本顶部可调参数（`CONFIG`）

`periodRun` 周期脚本无外部入参，直接修改脚本顶部的 `CONFIG` 字典后推送即可生效：

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `enable_ping_monitor` | `True` | 是否开启 Ping 断网检测 |
| `ping_target_ip` | `"192.168.119.105"` | Ping 目标 IP（当前为测试机 IP，正式上线改为现场网关/交换机 IP） |
| `ping_interval_sec` | `2.0` | 两次 Ping 之间的间隔（秒） |
| `ping_timeout_sec` | `1` | 单次 `ping -W` 超时（整数秒） |
| `ping_fail_threshold` | `3` | 连续失败次数达到该值后报断网 Warning |
| `ping_recover_threshold` | `1` | 连续成功次数达到该值后自动消警 |
| `net_warning_code` | `55901` | 用户报警码（范围 `55900~55999`，对应 `55901.wav`） |
| `enable_emc_qr_prompt` | `True` | 是否开启急停 PGV 读码播报 |
| `sound_name` | `"qr_read_success"` | 读码成功插播音频名（不含 `.wav`） |
| `idle_sound_name` | `"emc_triggered"` | 急停期间常规循环音频名（留空 `""` 则急停期间静音） |
| `play_hold_sec` | `4.0` | 单次读码成功音频保持时长（秒） |
| `enable_qr_reloc` | `True` | 是否在急停读到新码时自动调用 `NetProtocol/reloc` 重定位 |
| `smap_dir` | `"/usr/local/etc/.SeerRobotics/rbk/resources/maps"` | 车端 `.smap` 地图目录 |
| `reloc_map_name` | `""` | 留空自动读取当前地图名；也可手动指定（不含 `.smap`） |
| `reloc_center_x` / `reloc_center_y` | `None` / `None` | 手动兜底坐标；为 `None` 时自动从当前 `.smap` 二维码区域取中心点 |
| `reloc_length` | `1.0` | 重定位搜索区域边长（m） |
| `reloc_initial_angle` | `0.0` | 重定位初始角（rad） |
| `reloc_angle_scatter` | `3.14159` | 重定位角度搜索范围（rad） |
| `reloc_only_when_low_confidence` | `False` | `False` 为急停读到新码即触发重定位；`True` 仅在定位置信度低于阈值时触发 |
| `reloc_confidence_threshold` | `0.5` | 仅上一项为 `True` 时生效的置信度阈值 |

---

## 三、自测与验证

### 1. 本机单元测试

```powershell
python D:\workspace\comba-src-monitor\tests\test_comba_monitor.py
```

### 2. 现场实车验收项

1. **Ping 断网报警**：断开目标 IP 网络，约 `3 × 2s = 6s` 后车端应报 Warning `55901` 并循环播报中泰双语断网提示；恢复网络后自动消警并停音。
2. **急停读码播报**：拍下急停，车端循环播报 `emc_triggered.wav`；把车推到二维码上，立即播报一次 `qr_read_success.wav`（4.0s），播完恢复 `emc_triggered.wav`；松开急停后完全停音。
3. **定位丢失自动重定位**：在 Roboshop 上把车位置拉偏/制造定位丢失后，拍急停把车推到二维码上，听到读码成功提示音的同时车端应自动触发 `NetProtocol/reloc` 并完成二维码重定位（无需手动点确认定位）。

---

## 四、技术原理备注

- `libMoveFactory.so`（`RobotModel::soundProcess`）的音频优先级：`Fatal/Error (50xxx/52xxx~53xxx) > Warning (54xxx~55xxx) > r.setSound() > 导航音`。因此 `54004.wav` 必须改名，否则 `54004` 存在时 `r.setSound()` 无法出声。
- 脚本通过 `r.callService("NetProtocol", "reloc", json_str)` 触发重定位，与官方 `reloc.py` 相同。`NetProtocol/reloc` 的传入和返回都是字符串，可由脚本 `callService` 调用；它在进程内再转给定位模块，脚本本身不走内部网络。手动重定位 JSON 使用 `x`、`y`、`angle`、`length`、`angle_scatter`，角度单位为弧度。不要传 `isAuto` 或 `home`。不要再调用 `MCLoc/relocService`：该服务入参是 5 个 double，脚本传入 JSON 字符串会 `std::bad_cast`。只要坐标落在二维码区域内即可自动以当前 PGV 读到的二维码完成重定位，非阻塞且不需要手动确认。
