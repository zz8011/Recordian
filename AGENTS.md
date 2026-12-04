# Recordian

- 运行测试：`uv run --frozen --extra dev pytest -m "not integration" --basetemp=/tmp/rec-t -q`（避开过长 `$TMPDIR` 的 `AF_UNIX path too long`）。
- 修改状态/协议前阅读：[docs/STATE-MACHINES.zh-CN.md](docs/STATE-MACHINES.zh-CN.md)（仅含无法从类型推导的跨层语义差异与原生边界）。
