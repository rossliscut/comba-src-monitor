# 京信项目 SRC 车端 `comba_monitor.py` 现场部署 SOP

适用于 SRC1000 / Robokit 3.4.x 车端单线程周期脚本部署（一次部署同时启用：Ping 断网语音报警 + 急停 PGV 读码播报 + 定位丢失推到二维码自动重定位）。

---

## 一、部署前准备清单

1. **脚本文件**：`comba_monitor.py`（当前基线路径 `D:\workspace\comba-src-monitor\comba_monitor.py`）。
2. **音频文件**（16kHz 单声道 16-bit PCM WAV，基线路径 `D:\workspace\comba-src-monitor\assets\`）：
   - `55901.wav`：中泰双语断网提示音
   - `qr_read_success.wav`：中泰双语读码成功提示音
   - `emc_triggered.wav`：急停循环提示音（由车端原 `54004.wav` 改名而来）
3. **地图前置条件**：当前启用地图（`.smap`）中必须已绘制二维码定位区域（`TagArea` 或 `AreaShielded`）及对应二维码 `tagPosList`；无二维码区域的地图会自动跳过重定位并打告警日志。
4. **确认现场实际 Ping 目标 IP**：正式上线需改为现场稳定网关或交换机 IP，不要留测试机 IP。

---

## 二、部署前修改脚本配置（仅上线必改项）

用文本编辑器打开 `comba_monitor.py`，修改顶部 `CONFIG` 字典后保存：

- `ping_target_ip`：把默认的 `"192.168.119.105"` 改为现场网关/交换机 IP。
- 如现场不需要其中某项功能，可将对应开关改为 `False`：`enable_ping_monitor`、`enable_emc_qr_prompt`、`enable_qr_reloc`。
- 其余参数（`ping_interval_sec=2.0`、`ping_fail_threshold=3`、`net_warning_code=55901`、`play_hold_sec=4.0`、`reloc_length=1.0`）保持默认即可。

---

## 三、车端部署步骤（通过 Roboshop 操作）

1. **抢占控制权**：用 Roboshop 连接目标车辆并获取控制权。
2. **部署音频文件**（车端音频管理界面）：
   - 将车端原有的 `54004.wav` 改名为 `emc_triggered.wav`（确认原目录中不再保留 `54004.wav`，避免系统 Warning 54004 抢占急停播报通道）。
   - 上传 `55901.wav` 和 `qr_read_success.wav`。
   - 检查音频配置项 `useErrorCode` 保持为 `true`（用于自动播报 `55901.wav`）。
3. **上传周期脚本**：
   - 在 Roboshop 脚本管理中，将改好配置的 `comba_monitor.py` 上传至 `module/Userpy/comba_monitor.py`（批量部署也可用 `rbk_script.py` 经 `19207` 端口 `4021` 协议推送到 `Userpy/comba_monitor.py`）。
4. **启用模型 `periodRun`**：
   - 打开车辆模型（`robot.model`），找到设备类型 `periodRun` 并启用（`isEnabled = true`）。
   - 将参数 `basic.scriptName` 设为 `Userpy/comba_monitor.py`。
   - 保存并推送模型文件到车端（推送后脚本自动重载，无需重启整车；如首次启用 `periodRun` 未生效，重启一次 Robokit）。
5. **释放控制权**，查看 Robokit 最新日志中出现以下两行即表示加载成功：
   - `[comba_monitor] init: ping_enabled=True, ... qr_reloc_enabled=True`
   - `[comba_monitor] periodRun started`

---

## 四、现场验收三步法（每台车必测）

1. **断网报警**：断开目标网关/测试机网络（或临时改一个不可达 IP），约 6–8 秒后车端应报 `Warning 55901` 并循环播报 `55901.wav`；恢复网络后 2–4 秒内自动消警停音。
2. **急停读码播报**：拍下物理急停，车端循环播报 `emc_triggered.wav`；推车压到二维码上，立即插播 4 秒 `qr_read_success.wav`，播完切回 `emc_triggered.wav`；松开急停后完全停音。
3. **定位丢失自动重定位**：确认当前地图为含 `TagArea` 的正式地图，在 Roboshop 上把车位置拉偏制造定位丢失，拍下急停将车推到二维码上；听到读码成功提示音的同时，车端自动触发 `NetProtocol/reloc`，Roboshop 定位模式切为二维码定位并恢复正确位姿（无需手动点确认定位）。

---

## 五、常见排查与回滚

- **急停读码没重定位**：查 Robokit 日志搜 `[comba_monitor]`。若看到 `no QR/TagArea found in <map>.smap`，说明当前地图没画 `TagArea`；若没看到 `QR read`，检查 PGV 接线及 `pgv_device_address`（默认 `1`）。
- **只响急停音、不响读码成功音**：确认 `54004.wav` 已改名为 `emc_triggered.wav` 且不再存在 `54004.wav`。
- **快速回滚**：在 Roboshop 模型中关闭 `periodRun`（`isEnabled = false`）并推送模型，把 `emc_triggered.wav` 改回 `54004.wav` 即可完全恢复原状。
