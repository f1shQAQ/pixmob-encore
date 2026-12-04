# 发给 Grok Bot 的一键安装提示词

**用法：** 把 [`pixmob_cloud_client.py`](../pixmob_cloud_client.py) 和 [`SKILL.md`](SKILL.md) 作为附件一起发给 Grok，
再把下面代码块里的 `<你的巴法云私钥UID>`、`pixmob002`、`<桌面控制台生成的32位HMAC密钥>` 替换成你自己的参数后整段发送。

> 旧版是把一段精简脚本直接贴进提示词、免传文件。新版的审批灯需要后台续灯、提醒灯需要去重和免打扰，
> 代码量超出了适合粘贴的范围，所以改为传附件。这样 Grok 用的就是仓库里同一份经过测试的脚本，不会出现两套实现不一致。

---

```markdown
请在你的运行环境里安装一个叫 `pixmob-wristband` 的技能，用来控制我手腕上的 PixMob LED 手环。附件里有 `pixmob_cloud_client.py`（纯 Python 标准库）和 `SKILL.md`。

### 第一步：写入配置（权限 600，不要在回复里回显密钥）
保存到 `~/.pixmob_config.json`：
- `bemfa_uid`: `<你的巴法云私钥UID>`
- `bemfa_topic`: `pixmob002`
- `hmac_secret`: `<桌面控制台生成的32位HMAC密钥>`
- `alert_quiet_hours`: `23:00-08:00`
- `alert_utc_offset`: `8`

### 第二步：安装文件
如果存在 `~/.agents/skills`、`~/.claude/skills` 或当前工作区的 `skills/`，就放到其中的 `pixmob-wristband/` 目录，否则创建 `~/pixmob-wristband/`。把两个附件原样放进去，并把 SKILL.md 里的 `pixmob_cloud_client.py` 路径替换为实际的绝对路径。

### 第三步：验收
依次运行：
1. `python3 <安装路径>/pixmob_cloud_client.py --channel cloud test`
2. `python3 <安装路径>/pixmob_cloud_client.py --channel cloud approval start --reason "安装验收" --ttl 60`
3. 等 25 秒后运行 `python3 <安装路径>/pixmob_cloud_client.py approval status`，确认 `status` 仍是 `waiting` 且 `controller_running` 为 `true`（说明你的环境能保留后台续灯进程）
4. `python3 <安装路径>/pixmob_cloud_client.py --channel cloud approval resolve approved`
5. 等 5 秒，运行 `python3 <安装路径>/pixmob_cloud_client.py --channel cloud done --summary "安装验收"`：手环应紫色慢闪三下

把每一步的 `ok` / `status` 结果告诉我。如果第 3 步时后台进程已经不在了，请明确告诉我"本环境不支持持续亮灯，审批灯每次只能亮约 20 秒"。

### 之后的约定
- 任何需要我批准的操作：先 `approval start`，再提问；收到我的答复后立刻 `approval resolve`。
- 我让你盯着某个话题或账号时，按 SKILL.md 里的分级规则用 `alert` 提醒我，每次都带 `--key` 去重。
- 耗时大约 1 分钟以上的任务（或者我说了「做完提醒我」）做完时，在最终回复前运行 `done --summary "<一句话>"`；普通问答不要发。
```
