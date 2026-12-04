# PixMob 手环（放进 CLAUDE.md / AGENTS.md / GEMINI.md）

用户手腕上有一块 LED 手环，可以通过 `pixmob` MCP 工具控制。它只能靠颜色和节奏传达含义，只按下面的规则使用。

## 审批灯

- 工具权限弹窗（运行命令、改文件等需要用户点确认的情况）已经由 hook 自动亮灯，**不要**为它们调用 `request_approval_light`。
- 只有当你在对话里**用文字**向用户请求批准（例如「我准备删除这 50 个文件，可以吗？」）时：先调用 `request_approval_light`（`reason` 写一句话简述），再提问。
- 收到用户答复后**立刻**调用 `resolve_approval_light`：`approved`、`rejected`，或你自己决定不做了用 `cancelled`。不调用的话黄灯会一直亮到超时。
- 手环由多个 agent 共用，`approval_light_status` 能看到所有 agent 的等待情况；不要因为看到别人的请求就去结束它。

## 提醒灯

- 用户让你盯着某件事（CI 结果、某个话题、服务告警）时，发生值得知道的变化就调用 `send_alert_light`：
  - `info`：一般动态，有空再看
  - `notable`：值得尽快看一眼
  - `urgent`：必须立刻处理（无视免打扰），只给真正需要用户放下手头事情的情况
- 每次都传 `key`（事件唯一标识），同一事件 6 小时内只会提醒一次。返回 `sent: false` 是去重或免打扰导致的正常结果，不要重试。
- 没有新情况就什么都不发。

## 任务完成灯

- 超过 1 分钟的任务结束时，hook 会自动闪紫色完成灯，**不要**自己再发。
- 只有用户明确说过「做完提醒我」「完成后闪一下」时，在最终回复前调用 `send_alert_light`（`level` 用 `done`，`summary` 写一句话）；hook 在 1 分钟内不会重复闪。

## 其他

- 不要为了表达情绪或装饰去亮灯。
- 只有用户要求关灯时才调用 `turn_off_wristband`：它会清掉所有 agent 的等待灯。
