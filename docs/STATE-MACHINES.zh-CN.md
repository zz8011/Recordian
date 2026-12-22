# 架构状态机判断备忘（精简版）

协议常量与状态集合已由 `src/recordian/protocol_constants.py` 与 `tests/test_repo_invariants.py` / `tests/test_tla_state_machine_regressions.py` 强制校验。以下为无法仅从类型推导的设计判断：

1. **三套状态词汇有意分离**：
   - 守护进程对外状态 `daemon` 使用 `transcribing`；托盘 `tray` 与悬浮球 `overlay` 使用 `processing`。`tests/test_desktop_control.py` 钉死了 `transcribing`，两套词汇不可合并或互相改写。
   - `src/recordian/tray_app.py` 的 `INCOMPLETE_UI_OUTCOMES` 有意排除 `"cancelled"`（用户取消时不误报丢失错误），而 `src/recordian/agent_entry.py` 的 `AGENT_REJECT_OUTCOMES` 包含 `"cancelled"`（绝不把已取消语音发给 Agent）；`src/recordian/postprocess_pipeline.py` 的 `FALLBACK_SUPPRESSING_OUTCOMES` 包含 `"cancelled"`（取消后绝不回退提交）。三处语义差异是有意的。
2. **保留测试钉死字段**：`_RealtimeASRWorkerHandle.session_stale` 与 `composition_active` 虽少被生产逻辑读取，但被现有测试直接构造或断言，不可删除。
3. **跨语言原生边界**：`fcitx/recordian-commit`（C++）与 `native/recordian-core`（Rust）变更需要独立重编插件/`librecordian_core.so`，且 `librecordian_core` 必须保留纯 Python fallback；修改状态模型须同步更新 [formal/tla/run_tlc.sh](formal/tla/run_tlc.sh) 校验。
4. **macOS 菜单栏就绪门禁为三层 fail-closed**：`PermissionSnapshot.recording_ready` = `hotkey_ready`（辅助功能 ∧ 输入监控）∧ 麦克风 `authorized`。麦克风 `not_determined`/`denied`/`restricted` 时状态机只停在 `permission_needed`、绝不启动守护线程也绝不盲跑 `ffmpeg`（否则未授权会让 `-list_devices` 误报「未检测到麦克风设备」）；用户授权后经轮询边沿触发 `on_permissions_restored` 自动拉起守护线程，无需重启 App。
