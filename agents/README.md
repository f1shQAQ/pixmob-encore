# 接入 AI agent

这里的工具都只用 Python 标准库，不需要安装依赖。手环在 agent 这边只做三件事：

1. **审批等待灯**：Agent 要执行高风险操作前先亮琥珀呼吸灯，**一直亮到你答复为止**（后台每 17 秒续发，绕开固件 20 秒上限；2 分钟没人理会自动加快呼吸，10 分钟超时三连闪熄灭），答复后显示绿/红结果。
2. **实时提醒灯**：配合 Grok 读 X / 实时信息，按 `info`（冰蓝双闪）/ `notable`（金色三连闪）/ `urgent`（红白爆闪）分级提醒；按事件 key 去重，支持免打扰时段。
3. **任务完成灯**：耗时任务做完时紫色慢闪三下。Grok Bot 按技能说明在长任务结束时自己发；装了 hook 的 agent（Claude Code / Codex / Grok Build / Antigravity）在一轮工作超过 60 秒后结束时自动发。

以上是默认灯效，可以在桌面控制台「接入 Agent → 灯效设置」里逐个修改。自定义只对读取本机 `~/.pixmob_config.json` 的工具生效，在云端运行的 Grok Bot 仍用默认灯效。

- **[`grok/SKILL.md`](grok/SKILL.md)**：给 Grok 的技能说明（灯语表、调用顺序、定时任务模板）。
- **免附件安装**：桌面控制台「接入 Agent → Grok Bot → 接入指南」可以一键复制填好参数的提示词（取自 [`grok/GROK_INSTALL_PROMPT_NOFILE.md`](grok/GROK_INSTALL_PROMPT_NOFILE.md)）。
- **[`grok/GROK_INSTALL_PROMPT.md`](grok/GROK_INSTALL_PROMPT.md)**：连同脚本作为附件发给 Grok 的一键安装提示词。
- **[`pixmob_cloud_client.py`](pixmob_cloud_client.py)**：单文件 CLI 与 SDK：
  ```powershell
  python agents/pixmob_cloud_client.py --channel cloud approval start --reason "重启集群"
  python agents/pixmob_cloud_client.py --channel cloud approval resolve approved
  python agents/pixmob_cloud_client.py --channel cloud alert notable --key post-123
  python agents/pixmob_cloud_client.py --channel cloud test
  ```
- **[`mcp_server.py`](mcp_server.py)**：标准 MCP Server（工具：`request_approval_light`、`resolve_approval_light`、`approval_light_status`、`send_alert_light`、`wake_wristband`、`turn_off_wristband`），支持：
  - **本地 `stdio` 挂载**（Cursor / Claude Desktop / Grok Desktop）：`python agents/mcp_server.py --channel cloud`
  - **Streamable HTTP 模式**（内置 Bearer 常量时间鉴权 + 令牌桶 `429` 限流）：`python agents/mcp_server.py --http --port 8766 --channel cloud`
- **[`integrations/`](integrations/README.md)**：给 Claude Code / Codex CLI / Grok Build / Antigravity / DeepSeek Harness 的接入配置。agent 弹出权限确认时由 hook（[`pixmob_hook.py`](pixmob_hook.py)）自动亮琥珀灯，不靠模型自觉；多个 agent 共用一块手环，各占一个审批槽位，任何一个还在等就保持亮灯。安装步骤见 [INSTALL.md](integrations/INSTALL.md)，一条命令完成（自动备份、保留你已有的 hook）。

脱离桌面控制台使用时加 `--channel cloud`；不加则巴法云失败时会尝试回退到本机控制台。
