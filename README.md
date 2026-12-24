# comba-src-monitor

面向仙工智能（Seer Robotics）SRC1000 控制器的现场监控服务。程序为**单个 Python 文件**，运行时只依赖 Python 3.6+ 标准库，无需安装第三方包。把 `comba_src_monitor.py` 上传到控制器后即可运行。

主要能力：

1. **网络中断停车**：按周期 ping 业务服务器。连续失败达到阈值后，调用配置 API `4800` 置位固定 Error `52900`，SRC 停车并播放模型文件中为 `52900` 配置的音频。网络连续恢复后，默认调用 `4801` 清除该 Error。
2. **急停读码播报**：仅在物理急停 `emergency == True` 时轮询 PGV（`1017`）。首次读到有效二维码时播放一次提示音（`loop: false`）；停在同一码上不重复播放；离开后再回到同一码，或切换到新码，再播放一次。

## 仓库内容

| 路径 | 说明 |
| --- | --- |
| `comba_src_monitor.py` | 唯一需要上传到 SRC1000 的运行文件 |
| `config.example.json` | 可选配置示例。不提供配置文件时使用内置默认值 |
| `assets/qr_read_success.wav` | 「读码成功」提示音，16 kHz / 单声道 / 16-bit PCM |
| `scripts/generate_audio.py` | 在开发机上重新生成中文提示音（可用 edge-tts + ffmpeg） |
| `tests/` | 本地 Mock Robokit TCP 服务与单元测试 |

控制器上**不需要** `src/` 目录、第三方库或启动脚本。

## 协议摘要

所有 Robokit TCP 帧均为 16 字节大端头部，后接 `length` 字节数据区：

| 字段 | 长度 | 说明 |
| --- | --- | --- |
| sync | 1 | 固定 `0x5A` |
| version | 1 | 固定 `0x01` |
| number | 2 | 序号，响应与请求相同 |
| length | 4 | 数据区字节数 |
| type | 2 | API 编号；响应编号 = 请求编号 + 10000 |
| reserved | 6 | 全 0 |

| 端口 | API | 编号 | 作用 |
| --- | --- | --- | --- |
| 19204 状态 | `robot_status_emergency_req` | 1012 / 11012 | 查询急停。关注 `emergency`（物理急停）、`driver_emc`、`soft_emc`、`electric` |
| 19204 状态 | `robot_status_pgv_req` | 1017 / 11017 | 查询 PGV。`pgvs[]` 含 `device_address`、`is_DMT_detected`、`tag_value` 等 |
| 19207 配置 | `robot_config_seterror_req` | 4800 / 14800 | JSON `{"msg":"<英文 ASCII>"}`，置位 Error `52900` 并停车 |
| 19207 配置 | `robot_config_clearerror_req` | 4801 / 14801 | 清除 Error `52900` |
| 19207 配置 | `robot_config_setwarning_req` | 4802 / 14802 | 置位 Warning `54900`（可选告警级别） |
| 19207 配置 | `robot_config_clearwarning_req` | 4803 / 14803 | 清除 Warning `54900` |
| 19210 其他 | `robot_other_play_audio_req` | 6000 / 16000 | JSON `{"name":"<不含 .wav>","loop":false}` |
| 19210 其他 | `robot_other_stop_audio_req` | 6012 / 16012 | 停止播放 |
| 19210 其他 | `robot_other_upload_audio_req` | 6030 / 16030 | 数据区 = WAV 原始字节 + 20 字节音频名（不含后缀，右侧 NUL 填充） |

音频名最长 20 字节，允许字符：`a-zA-Z0-9_-()[]<>` 以及空格。

## 在 SRC1000 上部署

1. 将下面两个文件拷到控制器同一目录，例如 `/home/src/comba/`：
   - `comba_src_monitor.py`
   - `assets/qr_read_success.wav`（仅首次上传音频时需要）
2. SSH 登录控制器，确认 Python 版本：

```bash
python3 --version
```

3. 上传提示音到 SRC（音频名不要带 `.wav`）：

```bash
python3 comba_src_monitor.py upload-audio --file qr_read_success.wav --name qr_read_success
```

4. 试听：

```bash
python3 comba_src_monitor.py test-audio --name qr_read_success
```

5. 按现场修改服务器 IP 后做一次检查：

```bash
python3 comba_src_monitor.py check --server-ip 192.168.1.100
```

6. 前台运行：

```bash
python3 comba_src_monitor.py run --server-ip 192.168.1.100
```

程序默认连接本机 SRC：`127.0.0.1:19204/19207/19210`。业务服务器 IP 必须改成现场地址，可用 `--server-ip`，也可写进 JSON 配置。

使用可选配置文件：

```bash
python3 comba_src_monitor.py run --config config.json
```

命令行参数会覆盖配置文件和内置默认值。`Ctrl+C` 或 `SIGTERM` 会结束两个监控循环并关闭 TCP 连接。

日志默认同时输出到控制台和当前目录的 `comba_src_monitor.log`（滚动文件）。

## 命令说明

```text
python3 comba_src_monitor.py run [--config config.json] [--server-ip IP] [--src-host IP]
python3 comba_src_monitor.py upload-audio --file qr_read_success.wav [--name qr_read_success]
python3 comba_src_monitor.py test-audio [--name qr_read_success]
python3 comba_src_monitor.py check [--server-ip IP]
```

常用覆盖参数：`--src-host`、`--server-ip`、`--status-port`、`--config-port`、`--other-port`、`--log-file`、`--log-level`。

## 配置字段

未提供 `--config` 时使用内置默认值。示例见 `config.example.json`。

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `src_host` | `127.0.0.1` | SRC Robokit 地址。程序跑在控制器上时保持本机即可 |
| `status_port` / `config_port` / `other_port` | `19204` / `19207` / `19210` | Robokit 端口 |
| `socket_timeout_sec` | `3.0` | TCP 超时（秒） |
| `log_file` | `comba_src_monitor.log` | 滚动日志路径；空字符串表示只打控制台 |
| `log_level` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `log_max_bytes` / `log_backup_count` | `1048576` / `5` | 日志滚动大小与保留个数 |
| `network.enabled` | `true` | 是否启用网络监控 |
| `network.server_ip` | `192.168.1.100` | 被 ping 的业务服务器，必须按现场修改 |
| `network.ping_interval_sec` | `1.0` | ping 周期 |
| `network.ping_timeout_sec` | `1.0` | 单次 ping 超时 |
| `network.fail_threshold` | `5` | 连续失败多少次后报警 |
| `network.recover_threshold` | `3` | 连续成功多少次后视为恢复 |
| `network.alarm_level` | `error` | `error` 走 `4800`/`4801`（Error `52900`，停车）；`warning` 走 `4802`/`4803`（Warning `54900`） |
| `network.error_msg` | `Network disconnected` | 必须是英文 ASCII 可打印字符串 |
| `network.auto_clear` | `true` | 恢复后是否自动清除报警 |
| `qr.enabled` | `true` | 是否启用急停读码播报 |
| `qr.qr_poll_interval_sec` | `0.25` | 急停状态下的 PGV 轮询周期 |
| `qr.device_addresses` | `[]` | 只关注这些 PGV `device_address`；空列表表示全部 |
| `qr.qr_audio_name` | `qr_read_success` | 播放名，不含 `.wav` |
| `qr.leave_debounce_polls` | `3` | 连续多少次未读到码才判定离开，避免抖动重复播报 |
| `qr.play_cooldown_sec` | `1.0` | 两次播报的最小间隔 |

校验规则包括：`error_msg` 仅允许 ASCII；音频名不含 `.wav`、字符集合法且不超过 20 字节；周期和阈值必须为正数。

## 行为说明

### 网络监控

- 每个周期 ping 一次 `network.server_ip`。
- 连续失败达到 `fail_threshold` 后调用 `4800`（或 warning 模式下的 `4802`）。
- 断网期间不会反复刷同一条报警。
- 若当时 SRC TCP 调用失败，后续周期会重试，直到置位成功。
- 连续成功达到 `recover_threshold` 且 `auto_clear=true` 时调用 `4801`（或 `4803`）。
- `auto_clear=false` 时恢复网络也不会自动清除，需要人工处理或改回自动清除。

Error `52900` 会让 SRC 停车。请确认现场允许该停车策略。

### 急停读码

- 仅当 `1012` 返回 `emergency == true`（物理急停按下）时工作。软急停 `soft_emc` 单独为真时不播报。
- 有效码判定：存在 `is_DMT_detected` 时以其为准；若该字段缺失，则要求 `tag_value` 非空。
- 进入有效码、从无码到有码、或切换到不同码时播放一次。
- 停在同一码上不重复播放。
- 离开判定需要连续 `leave_debounce_polls` 次未读到码。
- 松开物理急停后暂停播报；再次按下急停后，重新读到码会再播一次。

## 在模型文件中绑定 Error 52900 音频

`4800` 只会置位固定 Error `52900`。SRC 是否出声、播放哪一段，取决于机器人模型文件中该错误码的音频配置：

1. 用 Roboshop 打开当前机器人模型。
2. 找到 Error / 报警音频配置，定位错误码 `52900`。
3. 将 `52900` 绑定到已上传的音频，或绑定到现场希望在断网停车时播放的提示音。
4. 保存并下发模型，重启或重新加载模型后生效。
5. 可用下面的方法验证：临时把 `fail_threshold` 设为较小值，断开业务网，确认车辆停车且扬声器播放 `52900` 对应音频；恢复网络后确认 Error 被清除。

读码提示音走 `6000` 直接播放，不依赖 `52900` 绑定。`52900` 绑定只影响网络中断停车时的 SRC 报警音。

## 生成提示音

开发机需要能访问 edge-tts，并安装 `ffmpeg`：

```bash
pip3 install edge-tts
python3 scripts/generate_audio.py --text "读码成功" --output assets/qr_read_success.wav
python3 scripts/generate_audio.py --verify-only --output assets/qr_read_success.wav
```

生成结果必须是 16 kHz、单声道、16-bit PCM WAV，再通过 `upload-audio` 上传。

## 现场检查与排错

建议按下面顺序检查：

1. `python3 comba_src_monitor.py check --server-ip <服务器IP>`
   - 三个端口都应显示 `open`
   - `1012` / `1017` 应打印实时 JSON
   - ping 应为 `ok`
2. 物理急停未按下时，即使 PGV 读到码也不应播报。
3. 按下物理急停，把车推到二维码上，应听到一次「读码成功」；停住不动不应反复播放。
4. 离开二维码后再回去，应再播放一次。
5. 断开业务网，等待连续失败达到阈值，确认 `52900` 置位且车辆停止。
6. 恢复网络，确认自动清除（`auto_clear=true`）。

常见问题：

| 现象 | 处理 |
| --- | --- |
| 端口 closed | 确认程序跑在 SRC 本机，或 `--src-host` 指向控制器 IP；确认 Robokit 服务已启动 |
| `1012`/`1017` 失败 | 查看控制器 Robokit 日志；避免其他工具长期占用 19207/19210（这两类端口通常只允许 1 路连接） |
| ping 失败但网络实际正常 | 确认控制器能 ping 通服务器；部分系统禁 ping 时需放行 ICMP |
| 上传音频失败 | 确认 WAV 为 PCM；名称不含 `.wav`、不超过 20 字节、不含中文 |
| 读码不播报 | 确认已 `upload-audio` 且 `--name` 与 `qr_audio_name` 一致；确认物理急停已按下 |
| 断网不停车 | 确认 `network.server_ip` 正确；查看日志是否已调用 `4800`；确认 SRC 接受第三方 Error `52900` |
| 配置报错 | `error_msg` 不能含中文；阈值和周期必须大于 0 |

## 开发与测试

在开发机仓库根目录执行：

```bash
python3 -m unittest discover -s tests -v
```

测试会在本机临时端口启动 Mock Robokit TCP 服务，覆盖帧格式、半包读取、断网置位/恢复清除、warning 模式、`auto_clear=false`、SRC 重连、急停读码上升沿/去抖/冷却/同码不重复/设备过滤/非急停忽略、`6030` 上传编码和配置校验。
