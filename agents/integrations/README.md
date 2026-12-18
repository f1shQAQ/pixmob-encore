# 把手环接到其他 agent：Claude Code / Codex / Grok Build / Antigravity / DeepSeek Harness

两个功能，两种接法：

- **审批灯用 hook。** 由 agent 工具本身在「真的弹出权限确认」时触发，不靠模型记得调用，最可靠。
- **提醒灯（以及模型在对话里用文字向你请求批准）用 MCP 或命令行**，再把 [AGENT_RULES.md](AGENT_RULES.md) 里的规则放进 agent 的说明文件。

所有 hook 都调用同一个适配器 [`../pixmob_hook.py`](../pixmob_hook.py)，它只改本地状态文件、按需拉起后台控制进程，自己约 0.1 秒就退出，不会拖慢 agent；任何出错都只记日志、不阻断 agent。

## 各家支持情况

| agent | 何时亮琥珀灯 | 怎么判断批准 | 怎么判断拒绝 | 配置文件 → 放到哪里 |
| :--- | :--- | :--- | :--- | :--- |
| **Claude Code**（接 DeepSeek 等 Anthropic 兼容模型时同样适用） | `PermissionRequest`：权限弹窗出现时 | 该工具开始执行（`PostToolUse` / `PostToolUseFailure`） | 推断：本轮结束（`Stop`）或你发了新消息时仍没执行 | [claude-code.settings.json](claude-code.settings.json) → `~/.claude/settings.json` |
| **Codex CLI** | `PermissionRequest`：Codex 请求批准时 | 该工具开始执行（`PostToolUse`） | 推断：`Stop` / 你发新消息时仍没执行；按 Esc 中断（`Interrupt`）直接熄灭 | [codex.hooks.json](codex.hooks.json) → `~/.codex/hooks.json` |
| **Grok Build** | `Notification`（`permission_prompt`）：确认界面在等你时 | 之后有非只读工具开始执行 | `PermissionDenied`；或推断：`Stop` / 你发新消息 | [grok-build.pixmob.json](grok-build.pixmob.json) → `~/.grok/hooks/pixmob.json` |
| **Antigravity** | `PreToolUse`：命令命中高风险规则时，hook 返回 `force_ask` 强制弹确认并亮灯 | 该命令执行完（`PostToolUse`） | `PostToolUse` 带拒绝信息；或推断：模型被再次调用（`PreInvocation`）时仍没执行 | [antigravity.hooks.json](antigravity.hooks.json) → `~/.gemini/config/hooks.json` |
| **DeepSeek Harness** | 官方 `approval/request` 事件：请求交给人类审批时 | 结果为 `allowed-once` | 结果为 `rejected` | [deepseek-harness/](deepseek-harness/) 插件 |
| **Grok Bot**（网页 / App） | 没有 hook，只能靠技能说明约束模型 | | | [../grok/GROK_INSTALL_PROMPT.md](../grok/GROK_INSTALL_PROMPT.md) |

灯语和之前一样：琥珀缓慢呼吸 = 有请求在等你；急促呼吸 = 有请求等了超过 2 分钟；绿 = 批准；红 = 拒绝；琥珀三连闪 = 等了 10 分钟没人答复，自动作废；**紫色慢闪三下 = 耗时任务做完了**。

### 任务完成灯

装了 hook 的 agent，一轮工作（从你发消息到它停下）超过 60 秒、正常结束、并且中途没有被拒的请求时，自动紫色慢闪三下，告诉离开屏幕的你「做完了，轮到你看结果」。几秒钟的普通问答不会闪。

| agent | 从什么时候开始计时 | 什么算正常结束 |
| :--- | :--- | :--- |
| Claude Code / Codex | 你发消息（`UserPromptSubmit`） | `Stop`（你按 Esc 中断的不算） |
| Grok Build | 你发消息（`UserPromptSubmit`） | `Stop` 且不是会话关闭时补发的；`StopFailure` 不算 |
| Antigravity | 本轮第一次调用模型（`PreInvocation`） | `Stop` 的原因是 `NO_TOOL_CALL`，且没有后台任务在跑 |
| DeepSeek Harness | 暂不支持自动判断 | 可以挂 MCP，让模型在你要求时发 `done` |
| Grok Bot（网页 / App） | 没有 hook | 由技能说明约束模型在长任务结束时运行 `done` |

- **时长阈值：** 用 `done_min_turn_s` 调整，设为 `0` 关闭自动完成灯。
- **免打扰：** 遵守免打扰时段。
- **去重：** 1 分钟内不重复闪；模型自己发过 `done` 时，hook 不会再发一次。

### 几个 agent 同时在等

每个待批请求占一个槽位。只要还有任何一个在等，琥珀灯就一直亮；某一个结束时先播放它的结果灯，其余仍在等就回到琥珀灯。**1 秒内就结束的请求不亮灯、也不播结果**（自动放行、或者你本来就盯着屏幕秒批的），避免手环一直闪。

```bash
python agents/pixmob_cloud_client.py approval status
```

```bash
python agents/pixmob_cloud_client.py off
```

第一条查看每个 agent 在等什么、等了多久、后台控制进程是否在运行；第二条立即关灯并清掉所有等待。

---

## 安装

一步步的安装、测试、排错和卸载见 **[INSTALL.md](INSTALL.md)**。核心是一条命令，它会先备份、只合并 PixMob 自己的条目、保留你已有的 hook：

```powershell
python agents/integrations/install_hooks.py install claude codex antigravity
```

装之前需要知道的几点行为差异：

- **Claude Code：** `PermissionRequest` 同步执行（约 0.1 秒），其余事件都是 `async`，不占用你的等待时间。Grok Build 也会读取 `~/.claude/settings.json` 里的 hook，适配器按事件内容自动识别，装了这一份 Grok Build 就不用再装。
- **Codex：** hook 必须在 `/hooks` 里审核并信任，否则会被跳过；改过配置后要重新信任。
- **Antigravity：** 没有「正在请求权限」的事件，所以**会改变它的确认行为**：
  - 命中高风险规则的命令（`rm -rf`、`Remove-Item -Recurse`、`git push`、`git reset --hard`、`kubectl delete`、`terraform apply`、`npm publish`、`DROP TABLE` 等，完整列表见 `pixmob_hook.py` 的 `DEFAULT_RISK_PATTERNS`）**一定会弹确认**，即使你开了 Turbo / always-proceed 或之前点过「始终允许」，同时手环亮灯。
  - 其他命令返回 `allow`，完全按 Antigravity 原来的规则走；它因为别的原因弹出的确认**不会亮灯**。
  - 默认只检查终端命令（matcher 是 `run_command`）。想把 MCP 工具也纳入，把两处 matcher 改成 `run_command|call_mcp_tool|mcp_.*`。
  - `PreInvocation` 在每次调用模型前都会跑一次 hook（约 0.1 秒），用来尽早发现「被拒绝了」。介意这点延迟可以删掉它，代价是拒绝要等到本轮结束才熄灯。
- **DeepSeek Harness：** 插件挂在官方的 `approval/request` 事件上，并排在人类审批界面之前（`prepend`）：只旁观、不做决定，结果是精确的，不需要推断。权限预设是 `danger-full-access`（审批策略 `never`）时根本不会发起审批，手环也就不会亮。

提醒灯和对话中的文字审批需要另外挂 MCP Server，并加上 [AGENT_RULES.md](AGENT_RULES.md) 里的规则，见 INSTALL.md 第 3 步。

---

## 可调设置

写在 `~/.pixmob_config.json`（控制台保存时会保留这些键）：

| 键 | 默认 | 作用 |
| :--- | :--- | :--- |
| `hook_approval_ttl_s` | `600` | hook 触发的请求最长等多久（秒），超时三连闪作废 |
| `hook_grace_s` | `1.0` | 请求存在超过多少秒才亮灯 |
| `approval_risk_patterns` | 内置列表 | Antigravity 高风险规则（正则列表，大小写不敏感），**替换**内置列表 |
| `approval_risk_patterns_extra` | 无 | 在内置列表基础上**追加**规则 |
| `antigravity_risky_decision` | `force_ask` | 改成 `ask` 则尊重你之前点过的「始终允许」，但那时就不一定弹窗了 |
| `light_scenes` | 无 | 自定义每个场景的灯效，建议在桌面控制台「接入 Agent → 灯效设置」里改；没写的场景用默认灯效 |
| `done_min_turn_s` | `60` | 一轮工作超过多少秒，结束时才自动闪完成灯；`1` 每次做完都闪，`0` 关闭 |
| `alert_quiet_hours` / `alert_utc_offset` | 无 | 提醒灯免打扰时段（`urgent` 不受限） |

## 验证与排错

每个 agent 的测试方法和常见问题对照表见 [INSTALL.md](INSTALL.md) 第 2 步和第 4 步。排查时先看 `~/.pixmob_state/hook.log`（每个 hook 事件一行）和 `~/.pixmob_state/controller.log`（灯的每次变化）。

## 已知限制

- **拒绝是推断出来的**（Claude Code、Codex、Grok Build、Antigravity）：这些工具都没有「用户点了拒绝」的事件。拒绝后如果 agent 继续干别的，黄灯会一直亮到本轮结束；在 Claude Code 里按 Esc 拒绝后什么都不发，黄灯会亮到你发下一条消息（或 10 分钟超时）。
- **Antigravity 只覆盖命中规则的命令。**
- **Grok Build 的确认通知何时触发文档没写**；如果像 Claude Code 一样要等几秒才发，你很快批准的请求就不会亮灯。
- **以上全部基于 2026 年 12 月的官方文档**，用模拟事件测过适配器和插件逻辑，还没在这几个真实的 agent 里跑过。第一次接上时请看一眼 `hook.log`。
- **隐私：** 命令内容只写进本地状态文件，发往巴法云和手环的只有灯效指令。
