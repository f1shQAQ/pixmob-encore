---
name: pixmob-wristband
description: Use the user's physical PixMob LED wristband as a glanceable signal. (1) Before asking the human to approve a risky action, turn on an amber light that stays on until they answer, then show the result. (2) When a monitored real-time event happens (mention, topic update, score change, service alert), flash a graded alert, de-duplicated by event key. (3) When you finish a long-running task (about a minute or more of work) or the user asked to be told when it is done, flash the purple done light before your final reply.
---

# PixMob 手环：审批等待灯 + 实时提醒灯 + 任务完成灯

用户手腕上戴着一块 PixMob Wave2 手环（ESP32 + CC1101，922.36 MHz，通过巴法云 + HMAC-SHA256 签名控制）。
它只做三件事：**让用户不用盯屏幕也知道你在等他批准**，**在用户不方便看手机时提醒发生了值得关注的事**，
以及**告诉离开了屏幕的用户：你交代的耗时任务做完了**。
手环看不到文字，只能靠颜色和节奏区分含义，所以请严格使用下面的固定灯语，不要自创颜色。

## 运行环境

把 `pixmob_cloud_client.py` 放进工作目录（只用 Python 标准库），配置任选其一：

- 环境变量：`BEMFA_UID`、`BEMFA_TOPIC`、`PIXMOB_SECRET`
- 文件 `~/.pixmob_config.json`（权限 600）：`{"bemfa_uid": "...", "bemfa_topic": "pixmob002", "hmac_secret": "...", "alert_quiet_hours": "23:00-08:00", "alert_utc_offset": 8}`

脱离桌面控制台使用时，所有命令都加 `--channel cloud`，避免巴法云失败时去连不存在的本机控制台。
下文用 `pm` 代指 `python3 pixmob_cloud_client.py --channel cloud`。

---

## 一、审批等待灯

| 状态 | 灯语 |
| :--- | :--- |
| 等待答复 | 琥珀色缓慢呼吸，**一直亮到你调用 resolve** |
| 超过 2 分钟没人理 | 琥珀色急促呼吸 |
| 超时（默认 10 分钟）仍无答复 | 琥珀三连闪后熄灭 |
| 已批准 | 翠绿呼吸 4 秒 |
| 已拒绝 | 猩红急闪 3.5 秒 |

流程（顺序不能反）：

1. 遇到生产部署、删除数据、对外发消息、花钱等需要人确认的操作，**先亮灯，再提问**：
   `pm approval start --reason "重启 prod 集群" --ttl 600`
2. 在对话里清楚列出待批准的操作，告诉用户手环已亮黄灯，等他回复。
3. 收到答复后**必须**调用其中之一，否则黄灯会一直亮到超时：
   - `pm approval resolve approved`
   - `pm approval resolve rejected`
   - `pm approval resolve cancelled`（你自己决定不做了）
4. 不确定之前有没有遗留的等待灯：`pm approval status`

`approval start` 会确保后台有一个控制进程在续灯（每 17 秒续发一次，绕开固件单条 20 秒的上限）。
手环可能由多个 agent 共用：你只占自己的槽位（默认 `cli`，可用 `--slot` 指定，`resolve` 时用同一个），
再次 `start` 只会替换你自己上一个请求，不影响别的 agent。

> 如果你的运行环境会在每轮对话结束后杀掉后台进程，等待灯会在约 20 秒后自动熄灭。这时 `approval status` 里的
> `controller_running` 会是 `false`，应在提问时告诉用户"手环黄灯只会亮 20 秒"，不要假装它一直亮着。

## 二、实时提醒灯

| 级别 | 灯语 | 什么时候用 |
| :--- | :--- | :--- |
| `info` | 冰蓝双闪两组，约 3 秒 | 一般动态，有空再看 |
| `notable` | 金色三连闪循环，6 秒 | 值得尽快看一眼 |
| `urgent` | 红白爆闪，10 秒 | 必须立刻处理（无视免打扰） |

```bash
pm alert notable --key "x-post-1873450012" --summary "@某人 回复了你关于发布会的帖子"
pm alert urgent  --key "api-5xx-2026-12-03T14:00" --summary "API 5xx 错误率超过 5%"
```

规则：

1. **每次都传 `--key`**，用事件本身的唯一标识（帖子 ID、比赛+比分、告警 ID）。同一 key 默认 6 小时内只闪一次，
   定时任务反复检查同一条内容也不会重复打扰。
2. 返回 `"sent": false` 表示因去重或免打扰被跳过，属于正常结果，不要加 `--force` 重试。只有用户明确要求时才用 `--force`。
3. 拿不准用 `info`。`urgent` 只给真正需要用户放下手头事情的情况，滥用会让用户不再信任这块手环。
4. 提醒灯会暂时盖住审批黄灯，播完会自动补回，不需要你处理。
5. 没有新事件就什么都不发，不要发"没有新消息"之类的灯。

### 定时任务模板

如果你支持定时任务，可以让用户这样设置：

```markdown
每 15 分钟执行一次：
1. 搜索 X 上关于「<话题 / 账号 / 关键词>」的新内容（只看上次检查之后的）。
2. 对每条真正值得我知道的内容，按重要程度调用
   `python3 pixmob_cloud_client.py --channel cloud alert <info|notable|urgent> --key <帖子ID> --summary "<一句话>"`。
3. 没有值得提醒的内容就什么都不做。
4. 最后用一两句话列出本次提醒了什么、跳过了什么。
```

## 三、任务完成灯

紫色慢闪三下（最后一下长，约 2.5 秒）= 你交代的耗时任务做完了。

```bash
pm done --summary "报告已生成：weekly_report.md"
```

规则：

1. **只在两种情况发：** 这个任务你连续干了大约 1 分钟以上（跑了命令、查了大量资料、改了多个文件等）；或者用户说过「做完提醒我」「完成后闪一下」。普通问答、几秒钟就能答完的消息不要发。
2. **在最终回复之前发**，发完再给出结果。
3. **没做完不要发：** 卡住了、失败了、在等用户批准或补充信息时都不算完成（等批准用审批灯）。
4. 返回 `"sent": false` 是因为处于免打扰时段，或 1 分钟内刚闪过完成灯，属正常结果，不要重试。
5. 定时任务每轮检查完不要发完成灯；有值得提醒的事才用 `alert`。

## 四、维护命令

- 链路验收：`pm test`（赛博青呼吸 3 秒）
- 手环休眠了（ESP32 刚上电、或之前发过 sleep）：`pm wake`（约 36 秒，期间不要发别的灯）
- 立即关灯（同时撤销所有 agent 的等待灯，只在用户要求时用）：`pm off`
- 彻底休眠省电：`pm sleep`

## 安全

- 不要在回复里输出 `PIXMOB_SECRET` 或配置文件内容。
- 两次指令至少间隔 0.6 秒（脚本已自动处理）；单条特效最长 20 秒是固件硬限制。

---

## 本地 MCP 挂载（Cursor / Claude / Grok Desktop）

```json
{
  "mcpServers": {
    "pixmob-wristband": {
      "command": "python",
      "args": ["/path/to/pixmob-encore/agents/mcp_server.py", "--channel", "cloud"]
    }
  }
}
```

HTTP 模式：`python agents/mcp_server.py --http --port 8766 --channel cloud`（请求头 `Authorization: Bearer <hmac_secret>`）。

MCP 工具与上面的命令一一对应：
`request_approval_light` / `resolve_approval_light` / `approval_light_status` / `send_alert_light` / `wake_wristband` / `turn_off_wristband`。
任务完成灯是 `send_alert_light` 的 `done` 级别。
每个 MCP 客户端占一个审批槽位，多个 agent 同时等待互不覆盖。
给 Claude Code / Codex / Grok Build / Antigravity / DeepSeek Harness 配置「权限弹窗自动亮灯」的 hook，
见 [integrations/README.md](../integrations/README.md)。
