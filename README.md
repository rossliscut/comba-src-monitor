# comba-src-monitor

京信项目仙工智能（Seer Robotics）SRC1000 / Robokit 3.4.x 车端单线程非阻塞周期脚本方案。通过 `robot.model` 的 `periodRun` 设备（每 20ms 驱动一次）在车端运行单个脚本 `Userpy/comba_monitor.py`，同时实现三项现场需求：

1. **Ping 断网语音报警**：使用非阻塞 `subprocess.Popen` + `poll()` 周期 Ping 网关/交换机（测试期可配为现场测试机 IP）。连续失败达到阈值后触发用户报警 `Warning 55901`（配合 `useErrorCode=true` 自动循环播报中泰双语 `55901.wav`）；Ping 恢复后自动消警停音。只判断网络通断，不受调度程序重启或升级影响。
2. **急停 PGV 读码提示音**：物理急停期间循环播报 `emc_triggered.wav`（由车端原 `54004.wav` 改名而来，避免系统 Warning 54004 抢占 `r.setSound()` 音频通道）；推车读到新二维码时立即插播一次 `qr_read_success.wav`（4.0s），播完切回 `emc_triggered.wav`；松开急停后停音且不干扰正常导航音。若同时处于断网状态，插播期间会临时消掉 `55901` 避免抢音，播完自动恢复。
3. **定位丢失推到二维码自动重定位**：物理急停下 PGV 读到新二维码时，在播报提示音的同时自动调用车端本地非阻塞服务 `r.callService("NetProtocol", "reloc", json_str)` 完成二维码重定位，无需走网络，也无需在 Roboshop 手动点击确认定位。脚本在拍下急停（上升沿）时解析当前 `.smap`，每次触发重定位前还会校验当前地图名（`r.robotInfo()["map_name"]`）与 `.smap` 修改时间，急停期间切图或改图均会即时重读；仅匹配二维码/激光屏蔽区域（`TagArea`、`AreaShielded` 等），多区域时优先按 `tagPosList` 中当前 `tag_value` 匹配对应区域中心；若当前地图无二维码区域，则记录告警日志并跳过重定位。

---

## 仓库结构

| 路径 | 说明 |
| --- | --- |
| `comba_monitor.py` | 唯一需要部署到车端的 SRC `periodRun` 周期脚本（推送至 `Userpy/comba_monitor.py`） |
| `assets/55901.wav` | 中泰双语断网报警音频（16 kHz / 单声道 / 16-bit PCM WAV） |
| `assets/qr_read_success.wav` | 中泰双语读码成功提示音（16 kHz / 单声道 / 16-bit PCM WAV） |
| `tests/test_comba_monitor.py` | 本地单元测试（Mock Robokit 模块与地图解析/重定位场景） |
| `DEPLOY_SOP.md` | 现场实车部署、验收三步法、常见排查与回滚 SOP |
| `README_SRC_NATIVE.md` | SRC 原生方案技术细节与验收说明 |

> 注：仓库中残留的 `config.example.json` 和 `assets/55111.wav` 为早期外部 TCP 监控方案的历史文件，当前 `periodRun` 方案不使用。

---

## 快速部署

完整现场操作步骤见 [DEPLOY_SOP.md](DEPLOY_SOP.md)，核心步骤如下：

1. **修改配置**：打开 `comba_monitor.py`，将顶部 `CONFIG["ping_target_ip"]` 改为现场稳定网关/交换机 IP。
2. **部署音频**：在 Roboshop 音频管理中，将车端原有 `54004.wav` 改名为 `emc_triggered.wav`（确认原目录不再保留 `54004.wav`），上传 `assets/55901.wav` 与 `assets/qr_read_success.wav`，并保持 `useErrorCode=true`。
3. **上传脚本**：将 `comba_monitor.py` 上传至车端 `module/Userpy/comba_monitor.py`。
4. **启用 `periodRun`**：在 `robot.model` 中启用 `periodRun` 设备，将 `basic.scriptName` 设为 `Userpy/comba_monitor.py`，保存并推送模型。

查看 Robokit 最新日志中出现 `[comba_monitor] init: ...` 与 `[comba_monitor] periodRun started` 即表示加载成功。

---

## 脚本配置（`CONFIG`）

`periodRun` 脚本无外部命令行入参，直接编辑 `comba_monitor.py` 顶部 `CONFIG` 字典后推送生效：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `enable_ping_monitor` | `True` | 是否启用 Ping 断网检测 |
| `ping_target_ip` | `"192.168.119.105"` | Ping 目标 IP（上线时改为现场网关或交换机 IP） |
| `ping_interval_sec` | `2.0` | 两次 Ping 之间的间隔（秒） |
| `ping_timeout_sec` | `1` | 单次 `ping -W` 超时（整数秒，`>= 1`） |
| `ping_fail_threshold` | `3` | 连续失败达到该次数后报断网 Warning |
| `ping_recover_threshold` | `1` | 连续成功达到该次数后自动消警 |
| `net_warning_code` | `55901` | 断网用户报警码（官方范围 `55900~55999`，对应 `55901.wav`） |
| `net_warning_msg` | `"Network ping timeout"` | 报警描述文本 |
| `enable_emc_qr_prompt` | `True` | 是否启用急停 PGV 读码播报 |
| `sound_name` | `"qr_read_success"` | 读码成功插播音频名（不含 `.wav`） |
| `idle_sound_name` | `"emc_triggered"` | 急停常规循环音频名（原 `54004.wav` 改名；留空 `""` 则静音） |
| `play_hold_sec` | `4.0` | 单次读码播报保持时长（秒） |
| `pgv_device_address` | `-1` | 监控的 PGV `device_address`，`-1` 表示任意 PGV |
| `require_physical_emc` | `True` | `True` 仅物理急停 `emc`；`False` 包含 `driverEmc`/`softEMC` |
| `leave_debounce_sec` | `0.5` | 离开二维码防抖时长（秒） |
| `min_play_interval_sec` | `1.0` | 两次读码播报最短冷却（秒） |
| `enable_qr_reloc` | `True` | 是否在急停读到新码时自动调 `NetProtocol/reloc` 重定位 |
| `smap_dir` | `"/usr/local/etc/.SeerRobotics/rbk/resources/maps"` | 车端 `.smap` 地图目录 |
| `reloc_map_name` | `""` | 留空自动读取当前地图名；也可手动指定（不含 `.smap`） |
| `reloc_center_x` / `reloc_center_y` | `None` / `None` | 手动兜底坐标；为 `None` 时自动从当前 `.smap` 二维码区域解析 |
| `reloc_length` | `1.0` | 重定位搜索区域边长（m） |
| `reloc_initial_angle` | `0.0` | 重定位初始角（rad） |
| `reloc_angle_scatter` | `3.14159` | 重定位角度搜索范围（rad） |
| `reloc_only_when_low_confidence` | `False` | `False` 急停读到新码即触发；`True` 仅置信度低于阈值时触发 |
| `reloc_confidence_threshold` | `0.5` | 低置信度判断阈值（仅上一项为 `True` 时生效） |

---

## 技术原理要点

- **音频优先级**：Robokit（`libMoveFactory.so`）的音频优先级为 `Fatal/Error (50xxx/52xxx~53xxx) > Warning (54xxx~55xxx) > r.setSound() > 导航音`。将 `54004.wav` 改名为 `emc_triggered.wav` 后，急停期间由脚本统一调度 `r.setSound()`，既保留急停循环提示音，又能在读码瞬间无冲突插播 `qr_read_success.wav`。
- **本地非阻塞重定位**：脚本通过 `r.callService("NetProtocol", "reloc", json_str)` 触发重定位（JSON 字段为 `x`、`y`、`angle`、`length`、`angle_scatter`，角度单位为弧度；不传 `isAuto`/`home`，不调用 `MCLoc/relocService`）。只要目标坐标落在地图的 `TagArea` / 激光屏蔽区域内，车端定位模块会自动切入二维码定位模式并完成重定位。

---

## 本地单元测试

在仓库根目录执行：

```bash
python -m unittest discover -s tests -v
```
