<div align="center">

<img src="assets/logo.svg" width="144" height="144" alt="Recordian Logo"/>

# Recordian

**Linux 优先的本地流式语音输入与热词纠错引擎**

[![Python](https://img.shields.io/badge/Python-3.10+-blue.svg)](https://www.python.org/)
[![Rust Native Core](https://img.shields.io/badge/Native_Core-Rust_ABI1-orange.svg)](native/recordian-core/Cargo.toml)
[![TLA+ Verified](https://img.shields.io/badge/TLA%2B-7_Specs-brightgreen.svg)](formal/tla/run_tlc.sh)
[![Platform](https://img.shields.io/badge/Platform-Linux-lightgrey.svg)](https://www.linux.org/)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

</div>

Recordian 面向 Linux 桌面语音输入场景，将流式语音识别、热词纠错、口语规范化、可选二轮文本精炼与本地 Agent 触发整合于本地优先的工作流中，兼顾低延迟上屏、隐私边界与状态机可靠性。

## 核心能力

- **本地流式 ASR**：支持本机 Confucius4-R2T2 流式服务（GGUF Q4 CUDA / vLLM，默认 `ws://127.0.0.1:8321/asr_stream_api_v1`）、`Qwen3-ASR` 与 HTTP OpenAI 兼容服务；服务端具备 UTF-8 截断安全解码（`_Utf8SafeGenerateProxy`），客户端支持流中瞬时断开的受限恢复（连续听写最多自动恢复 2 次，遇到 `ConfuciusBusyRejected` 时保持 fail-closed）。
- **智能输入方式与自动检测 Electron 应用**：支持 `auto`、`auto-fallback`、`fcitx`、`wtype`、`xdotool`、`xdotool-clipboard` 等上屏后端，支持自动检测 Electron 应用（微信、VS Code、Obsidian、Typora、Discord、Slack 等）并自动选路与适配粘贴时序；配合 [`fcitx/recordian-commit`](fcitx/recordian-commit/README.md) 插件实现预编辑（preedit）与最终提交分离。
- **高性能热词纠错与口语规范化**：采用 SymSpell 1-delete 索引 + 有序二分保护区间 + LRU 拼音索引（510 热词 / 83 替换 / 1,140 字热路径实测 `0.57 ms/次`、`>110x` 加速）；提供幂等口语数字与 URL 点号规范化、重复片段去重；支持 `recordian-lex` 动态词库与按端点 locality 机械约束的隐私分级（`public` / `internal` / `confidential` / `owner_only`）。
- **可选二轮文本精炼**：统一通过 `local`、`cloud` 或 `llamacpp` 接入，内置 14 套预设提示词（支持在目录内新增 `.md` 文件自动识别），详见 [`src/recordian/presets/README.md`](src/recordian/presets/README.md)。
- **离线语音唤醒与本地 Agent 面板**：基于 `sherpa-onnx` + WebRTC VAD 实现本地关键词唤醒，可选主人声纹校验；内置本地 Agent 任务面板，支持发现并触发 Hermes 与 Claude Code。
- **可选 Rust 原生核心与 OpenAI 兼容适配生态**：[`native/recordian-core`](native/recordian-core/Cargo.toml) 负责音频量化、RMS、有界 PCM FIFO 与持久 GIO Fcitx D-Bus 调用（无原生库时自动回退纯 Python）；提供 OpenAI 兼容适配器 [`adapter/confucius_openai_adapter.py`](adapter/README.md)（`:8391`）与 [`server/confucius_openai_bridge.py`](server/README-confucius.md)（`:8322`）。

## 架构概览

```mermaid
flowchart LR
    Capture["采集与触发 (Audio / Hotkey / Wake)"] --> ASR["流式识别 (Confucius / Qwen3 / HTTP)"]
    ASR --> Post["热词纠错与口语规范化 (SymSpell / Bisect / Lexicon)"]
    Post --> Optional["可选二轮精炼 / Agent (Refine / Hermes / Claude Code)"]
    Optional --> Commit["上屏提交 (Fcitx5 Preedit / Auto-Fallback → Active App)"]
```

## 安装与快速开始

### 1. 系统依赖

在 Debian / Ubuntu 上安装桌面托盘、上屏与通知依赖：

```bash
sudo apt-get update
sudo apt-get install -y \
  python3-venv \
  python3-gi \
  gir1.2-appindicator3-0.1 \
  xdotool \
  xclip \
  libnotify-bin
```

若在 Wayland 下使用键盘模拟上屏，请额外安装 `wtype`：

```bash
sudo apt-get install -y wtype
```

> Omarchy / Arch 环境部署请参考 [`docs/OMARCHY-SETUP.zh-CN.md`](docs/OMARCHY-SETUP.zh-CN.md)。

### 2. 一键安装与手动安装

一键安装脚本会创建启用 `--system-site-packages` 的 `.venv`、安装桌面常用依赖并生成桌面启动器与 `recordian-launch.sh`：

```bash
git clone https://github.com/zz8011/Recordian.git
cd Recordian
./install.sh
```

脚本默认不拉取大模型；如需在安装时一并下载外部 ASR 模型（默认 `Qwen/Qwen3-ASR-1.7B`，可用 `--external-model-id` / `--external-model-dir` 覆盖）：

```bash
./install.sh --pull-external-model
```

如需手动安装或按需组合功能模块，可使用 `uv` 或 `pip`：

```bash
uv sync --extra gui --extra hotkey --extra qwen-asr --extra wake
# 或
pip install -e ".[gui,hotkey,qwen-asr,wake]"
```

可选 extras（共 7 个）：`gui`、`hotkey`、`qwen-asr`、`confucius-asr`、`correction`、`wake`、`dev`。

### 3. 可选 Rust 原生核心与 Fcitx5 插件

- **Rust 原生核心**：在已安装 Rust 工具链的 Linux 环境上，可于安装前运行 `python scripts/build_native_core.py`，或在构建 wheel 时设置 `RECORDIAN_BUILD_NATIVE=1`。运行时未编译原生库会默认回退纯 Python；可通过 `RECORDIAN_NATIVE_CORE=required` 强制启用原生核心，或通过 `RECORDIAN_NATIVE_CORE=python` 强制回退纯 Python。
- **Fcitx5 插件**：如需使用独立 preedit 预编辑通道与分段提交，请按 [`fcitx/recordian-commit/README.md`](fcitx/recordian-commit/README.md) 编译并安装插件。

### 4. 启动与默认热键

启动托盘程序：

```bash
recordian-tray
```

默认热键交互（可在「设置 → 快捷键」调整，配置落盘至 `~/.config/recordian/hotkey.json`）：

- **右 Ctrl**：按住说话（PTT），松开后完成识别并上屏
- **右 Alt**：单次点按开启或结束连续听写（配合 Fcitx5 插件实现分段预编辑与提交）
- **Ctrl+Alt+Q**：退出后台守护进程

## 设置窗口

从托盘右键菜单进入「设置」，GTK 3 原生窗口提供 10 个分类页面：

| 页面 | 配置范围 |
| --- | --- |
| 偏好设置 | 开机自启与常用设置入口 |
| 日常听写 | 触发方式、麦克风选择、识别语言、流式上屏与自动回车 |
| 文字与输入 | 上屏后端、常用词与显式替换规则 |
| 识别服务 | Confucius / Qwen / HTTP 服务来源、连接地址、本机模型与超时 |
| 文字润色 | 统一 API 地址与密钥配置、模型列表识别、预设与开关 |
| 快捷键 | PTT、连续听写开关、结束热键与触发冷却间隔 |
| 语音唤醒与声纹 | 唤醒前缀与称呼、静音结束阈值、主人声纹开关与注册向导 |
| Agent | Agent 与唤醒入口开关、本机程序发现（支持 Hermes 与 Claude Code） |
| 录音参数 | 采集后端、采样率、声道与单次录音时长 |
| 运行与诊断 | 预热、诊断日志、润色样本开关与配置校验 |

设置修改保留在窗口草稿中，「恢复默认」仅刷新草稿视图；点击保存时仅对变更字段做差异合并，并以原子写入（`0600` 权限，保留已有密钥与配对信息）写回配置文件。

## 命令行工具与常用命令

`pyproject.toml` 注册的 7 个命令行入口如下：

| 命令 | 作用 |
| --- | --- |
| `recordian-tray` | 托盘 GUI，日常交互主入口 |
| `recordian-hotkey-dictate` | 热键守护进程，支持 `--config-path` 加载指定 JSON 配置 |
| `recordian` | 单次音频文件识别（`--wav`） |
| `recordian-linux-dictate` | 命令行听写，按 `--duration` 录音后识别并提交 |
| `recordian-agent` | 本地 Agent 任务面板（`open` / `status`） |
| `recordian-remote-paste-agent` | 远程粘贴 Agent |
| `recordian-lex` | 动态词库管理与查询（`status` / `add` / `fix` / `block` / `unblock` / `search` / `clean-auto`） |

常用调用示例：

```bash
# 使用已保存配置启动热键守护进程
recordian-hotkey-dictate --config-path "$HOME/.config/recordian/hotkey.json"

# 启动本机 Confucius4-R2T2 流式 ASR 服务（完整参数见 server/README-confucius.md）
python server/confucius_streaming_server.py \
  --model-dir /path/to/Confucius4-R2T2 \
  --r2t2-source /path/to/Confucius4-R2T2

# 启动 OpenAI 兼容适配器（默认监听 127.0.0.1:8391，详见 adapter/README.md）
python adapter/confucius_openai_adapter.py

# 管理动态词库与显式纠错规则
recordian-lex status
recordian-lex fix "本理论→本体论" --contextual --meaning "知识图谱项目术语"
```

## 核心配置项

主配置文件位于 `~/.config/recordian/hotkey.json`，关键字段如下：

| 配置项 | 说明 |
| --- | --- |
| `hotkey` | PTT 按住说话触发键（默认 `<ctrl_r>`） |
| `toggle_hotkey` | 连续听写开关键（推荐 `<alt_r>`） |
| `exit_hotkey` | 退出守护进程快捷键（推荐 `<ctrl>+<alt>+q`） |
| `asr_provider` | 识别后端：`qwen-asr`（默认）/ `http-cloud` / `confucius-asr` |
| `commit_backend` | 上屏后端：`auto`（默认）/ `auto-fallback` / `fcitx` / `wtype` / `xdotool` / `xdotool-clipboard` / `stdout` / `none` |
| `enable_text_refine` | 是否开启二轮文本精炼 |
| `refine_provider` | 精炼后端：`local`（默认）/ `cloud` / `llamacpp` |
| `refine_preset` | 精炼预设名（不含 `.md`，默认 `default`） |
| `enable_auto_lexicon` | 自动词库学习开关（默认开启） |
| `enable_voice_wake` | 离线语音唤醒开关 |

配置示例参考：[`examples/hotkey.confucius-asr.local.json`](examples/hotkey.confucius-asr.local.json)（本机 Confucius 流式听写）、[`examples/hotkey.http-cloud.local-vllm.json`](examples/hotkey.http-cloud.local-vllm.json)（本地 vLLM HTTP + 唤醒与声纹）。

## 质量保障与形式化验证

Recordian 使用 TLA+ 模型检验、缩减属性测试（shrinking property tests）与状态机不变量回归门禁保障并发与协议边界正确性。

### TLA+ 形式化验证（7 套模型）

模型与运行脚本位于 [`formal/tla/run_tlc.sh`](formal/tla/run_tlc.sh)：

- `RecordingController`：采集锁、热键触发、输出静音与唤醒协调状态机
- `RealtimeCommitLifecycle`：短句 / 连续流式识别、Fcitx5 预编辑会话与后处理提交生命周期
- `ConfuciusWireProtocol`：Confucius v1 WebSocket 客户端与服务端线协议契约
- `StreamingCorrection`：流式热词/语气词纠错后台仲裁与代际/纪元栅栏
- `TrayBackendAgentUI`：托盘事件队列代数、后端重启、Agent 采集与辅助浮窗生命周期
- `ContinuousASRRecovery`：流中瞬时断线受限恢复与服务端 UTF-8 边界代理
- `SettingsDraftPersistence`：设置草稿数值解析、校验与原子持久化契约

```bash
# 全状态空间验证所有 7 套修复后模型（期望 0 violations）
./formal/tla/run_tlc.sh --verify

# 在修复前模型上复现具体 TLC 反例（FixEnabled = FALSE）
./formal/tla/run_tlc.sh --prove-bugs
```

### 测试、静态检查与文档校验

```bash
# 离线单测、缩减属性测试（tests/test_bug_properties.py）与 TLA+ 回归门禁
uv run --frozen --extra dev pytest -m "not integration" --basetemp=/tmp/rec-t -q

# 代码风格与静态类型检查
uv run --frozen --extra dev ruff check src/ tests/
uv run --frozen --extra dev mypy src/recordian --ignore-missing-imports --no-strict-optional

# 文档关键词校验
uv run --frozen --extra dev python tests/verify_docs.py
```

## 文档索引与许可证

完整索引见 [`docs/README.md`](docs/README.md)：

- 用户手册：[`docs/USER_GUIDE.md`](docs/USER_GUIDE.md)
- 一页速查：[`docs/QUICK-REFERENCE.md`](docs/QUICK-REFERENCE.md)
- 本机 Confucius 日常使用：[`docs/DESKTOP-QUICKSTART.zh-CN.md`](docs/DESKTOP-QUICKSTART.zh-CN.md)
- Omarchy 桌面环境适配：[`docs/OMARCHY-SETUP.zh-CN.md`](docs/OMARCHY-SETUP.zh-CN.md)
- 故障排查与降级链：[`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md)
- PyGObject 虚拟环境说明：[`docs/VENV_SETUP.md`](docs/VENV_SETUP.md)
- 状态词汇与架构备忘：[`docs/STATE-MACHINES.zh-CN.md`](docs/STATE-MACHINES.zh-CN.md)
- 服务端与适配器：[`server/README.md`](server/README.md) · [`server/README-confucius.md`](server/README-confucius.md) · [`adapter/README.md`](adapter/README.md)
- Fcitx5 流式插件与精炼预设：[`fcitx/recordian-commit/README.md`](fcitx/recordian-commit/README.md) · [`src/recordian/presets/README.md`](src/recordian/presets/README.md)
- 更新日志：[`CHANGELOG.md`](CHANGELOG.md)

本项目遵循 [MIT License](LICENSE) 开源许可。
