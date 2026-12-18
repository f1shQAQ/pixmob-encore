# 安装指南：把手环审批灯和提醒灯装进 agent

以下命令都在仓库根目录运行，Windows 用 PowerShell，macOS / Linux 用终端并把 `python` 换成 `python3`。

> **不想用命令行：** 在桌面控制台点右上角「🤖 接入 Agent」，可以一键完成第 2 步的安装和卸载（Claude Code、Codex、Antigravity），打包版不需要 Python。装完仍要做 2.2 里各 agent 的收尾。

## 先看要装什么

| 步骤 | 装完得到什么 | 要不要装 |
| :--- | :--- | :--- |
| 第 1 步：准备 | 确认手环链路和后台控制进程能用 | 必须 |
| 第 2 步：装 hook | agent 弹出权限确认时手环自动亮琥珀灯，批准变绿、拒绝变红 | 想要审批灯就装 |
| 第 3 步：装 MCP 和规则 | agent 能发提醒灯，在对话里用文字请你批准时也会亮灯 | 可选 |
| 第 4 步：排错 | 出问题时按表查 | 需要时看 |

本机装了哪些 agent，用第 2 步的 `install_hooks.py status` 查看。

---

## 第 1 步：准备

这一步不涉及任何 agent，先确认手环这一端是好的，后面出问题才好定位。

**1. 检查 Python。** 需要 3.9 以上：

```powershell
python --version
```

**2. 检查手环链路。** 先在桌面控制台保存过巴法云配置，ESP32 已通电、连上 Wi-Fi、没有锁（`LOCK=0`），然后运行：

```powershell
python agents/pixmob_cloud_client.py test
```

手环应该亮 3 秒赛博青呼吸灯。

- 返回里的 `online_subscribers` 不能用来判断 ESP32 在不在线：实测 ESP32 在线时它也可能是 0。
- 返回 `ok` 但手环没亮：手环睡着时会先唤醒，约 40 秒后才亮。还不亮就运行 `python agents/pixmob_cloud_client.py approval status` 看 `esp_problem`，再检查手环电池。

**3. 检查后台控制进程。** 依次运行下面三条，每条之后看一眼手环：

```powershell
python agents/pixmob_cloud_client.py approval start --reason "安装测试"
```

1 秒内亮起琥珀色缓慢呼吸。

```powershell
python agents/pixmob_cloud_client.py approval status
```

返回里 `status` 是 `waiting`，`controller_running` 是 `true`。等 30 秒，琥珀灯应该一直亮着，不会在 20 秒时灭掉。

```powershell
python agents/pixmob_cloud_client.py approval resolve approved
```

变成翠绿呼吸 4 秒后熄灭。

三步都对，第 1 步就完成了。琥珀灯没亮的话，看 `~/.pixmob_state/controller.log`。

---

## 第 2 步：安装 hook（审批灯）

### 2.1 一条命令安装

先看状态，确认脚本找到了哪些 agent：

```powershell
python agents/integrations/install_hooks.py status
```

演练一遍，只显示会改哪些事件，不写文件：

```powershell
python agents/integrations/install_hooks.py install claude codex antigravity --dry-run
```

确认没问题后正式安装：

```powershell
python agents/integrations/install_hooks.py install claude codex antigravity
```

这个脚本会做这些事：

- **先备份。** 每个要改的文件都会先存一份 `<文件名>.pixmob-backup-<时间>`，放在原文件旁边。
- **只动自己的条目。** 只增删命令里调用 `pixmob_hook` 的条目，你已有的 hook 原样保留。重复运行不会重复添加。
- **用绝对路径。** 命令里写的是 Python 解释器的完整路径，agent 运行 hook 时不依赖 PATH。
- **遇到坏文件就停。** 原文件不是合法 JSON 时，什么都不改并提示你。
- **会重排格式。** 合并后的 JSON 统一用 2 空格缩进，内容不变；介意的话备份文件里有原样。

### 2.2 每个 agent 装完后的收尾和测试

#### Claude Code

1. **收尾：** hook 在会话开始时加载，所以要在桌面 App 里新开一个会话（命令行版就重启 `claude`）。
2. **测试：** 在新会话里说「在当前目录新建 pixmob_test.txt，内容写 hello」。弹出权限确认约 1 秒后，手环亮琥珀灯；点允许，变绿灯。
   - 没弹确认：说明你开了自动接受编辑。换成让它运行一个没加入允许列表的命令，例如 `python -c "print(42)"`。
3. **测试任务完成灯：** 交给它一个要干一分钟以上的任务，例如「读一遍 agents 目录下的所有 .py 文件，写一份 300 字的结构总结」。它停下时手环应紫色慢闪三下；几秒钟就答完的问题不会闪。Codex、Grok Build、Antigravity 也一样。
4. **其他说明：**
   - 在 Claude Code 里接 DeepSeek 等模型时，用的是同一套 hook，不用另外装。
   - 以后装了 Grok Build，它也会读这份配置，不用为它再装。

#### Codex

1. **收尾：** 打开 Codex 运行 `/hooks`，把 6 条 PixMob hook 逐条审核并信任。**不信任的 hook 会被 Codex 直接跳过**，以后重新运行安装脚本后也要再信任一次。
2. **测试：** 让它运行一个需要批准的操作，例如「运行 `curl -I https://example.com`」。默认沙箱禁止联网，它会请求批准。手环亮琥珀灯，批准后变绿。
   - 它没请求就直接运行了：说明你的审批模式是自动放行，切回需要批准的模式再测。
3. **拒绝时的表现：** 拒绝后这一轮结束时变红灯；按 Esc 中断则直接熄灭。

#### Antigravity

1. **收尾：** 重启 Antigravity。IDE、App 和命令行版都读 `~/.gemini/config/hooks.json`。
2. **注意它的行为会变：** Antigravity 没有「正在请求权限」的事件，这里的做法是让命中高风险规则的命令**一定弹确认**并亮灯。即使你开了 Turbo，或之前点过「始终允许」，这些命令也会弹确认。规则包括：
   - `rm -rf`、`Remove-Item -Recurse`
   - `git push`、`git reset --hard`
   - `kubectl delete`、`terraform apply`、`npm publish`、`DROP TABLE` 等

   其他命令完全照旧，Antigravity 因为别的原因弹出的确认也不会亮灯。
3. **测试：** 让它运行 `git push --dry-run`。这条命中规则，但不会真的推送。应该弹确认并亮琥珀灯，允许后变绿。
4. **调整规则（可选）：** 在 `~/.pixmob_config.json` 里追加键。例如把 `vercel deploy` 也算作高风险：

   ```json
   "approval_risk_patterns_extra": ["\\bvercel\\s+deploy\\b"]
   ```

   规则是正则表达式，大小写不敏感，JSON 里反斜杠要写两个。控制台保存配置时会保留这些键。

#### DeepSeek Harness

下面用 `npx @deepseek-ai/dsh` 运行；装了全局 `dsh` 命令的话直接用 `dsh`。

**1. 更新插件配置。** 把插件配置里的 Python 改成本机绝对路径，脚本会顺便打印后面要用的命令：

```powershell
python agents/integrations/install_hooks.py install dsh
```

**2. 把插件装进 `web` profile：**

```powershell
npx @deepseek-ai/dsh plugin --profile web add "$PWD/agents/integrations/deepseek-harness"
```

**3. 确认已加载。** 输出里能看到 `pixmob-approval` 这一行：

```powershell
npx @deepseek-ai/dsh --profile web --dump-config
```

**4. 启动并测试：**

```powershell
npx @deepseek-ai/dsh web
```

在网页里让它运行一个命令，弹出审批时手环亮琥珀灯，允许变绿、拒绝变红。权限预设要用默认的 `workspace-write`；`danger-full-access` 不会发起审批，手环也就不会亮。

这个插件只在模拟环境里测过。没亮灯时，先看 `hook.log` 里有没有 `generic` 开头的行：

- 一行都没有：插件没加载，回到第 3 小步检查。
- 有 `start` 行却没亮：说明 1 秒内就有了结果，比如被自动审批了。

#### Grok Build

如果 Claude Code 的 hook 已经装好，什么都不用做，它会读同一份配置。没装 Claude Code 的话，运行：

```powershell
python agents/integrations/install_hooks.py install grok
```

---

## 第 3 步（可选）：提醒灯和文字审批

第 2 步的 hook 只管工具权限弹窗。如果还想要下面两样，就需要给 agent 挂上 MCP Server，并加一段使用规则：

- agent 盯着某件事（CI、某个话题、服务告警）时用手环提醒你；
- agent 在对话里用文字问你「可以吗」时也亮灯。

### 3.1 挂上 MCP Server

把下面的 `/path/to/pixmob-encore` 换成仓库的实际路径。agent 找不到 `python` 时，换成 Python 解释器的完整路径。

**Claude Code：** 有 `claude` 命令时运行：

```powershell
claude mcp add --scope user pixmob -- python "$PWD/agents/mcp_server.py"
```

只用桌面 App、没有 `claude` 命令时，在你常用的项目根目录建 `.mcp.json`：

```json
{
  "mcpServers": {
    "pixmob": {
      "command": "python",
      "args": ["/path/to/pixmob-encore/agents/mcp_server.py"]
    }
  }
}
```

**Codex：** 在 `~/.codex/config.toml` 末尾追加：

```toml
[mcp_servers.pixmob]
command = "python"
args = ["/path/to/pixmob-encore/agents/mcp_server.py"]
```

**Antigravity：** 打开 `~/.gemini/config/mcp_config.json`，在 `mcpServers` 里加一项。注意和前一项之间的逗号：

```json
"pixmob": {
  "command": "python",
  "args": ["/path/to/pixmob-encore/agents/mcp_server.py"]
}
```

**DeepSeek Harness：** 先把 `mcp.patch.yml` 里的 `/path/to/pixmob-encore` 换成仓库的实际路径，再在启动时加上这个 patch：

```powershell
npx @deepseek-ai/dsh web --patch "$PWD/agents/integrations/deepseek-harness/mcp.patch.yml"
```

想长期生效，就把 `mcp.patch.yml` 里的那一行并入 `$DSH_HOME/cordis.patch.yml`。

MCP Server 读取 `~/.pixmob_config.json` 里的巴法云凭证，不需要在 agent 里配置环境变量。

### 3.2 加上使用规则

把 [AGENT_RULES.md](AGENT_RULES.md) 的内容追加到下面对应的文件里。文件不存在就新建：

| agent | 文件 |
| :--- | :--- |
| Claude Code | `~/.claude/CLAUDE.md`（所有项目生效）或项目里的 `CLAUDE.md` |
| Codex | `~/.codex/AGENTS.md` |
| Antigravity | `~/.gemini/GEMINI.md`，或项目里的 `AGENTS.md` |
| DeepSeek Harness | 存成技能 `~/.agents/skills/pixmob-wristband/SKILL.md`，开头加上下面的 frontmatter |

DeepSeek Harness 技能文件的开头：

```markdown
---
name: pixmob-wristband
description: 用户手腕上的 LED 手环：在对话里请用户批准前亮审批灯；用户让你盯着的事有重要变化时发提醒灯
---
```

### 3.3 测试

对 agent 说：「用手环发一条 info 提醒，key 用 install-test」。手环应该冰蓝双闪两组。再说一遍，它应该回复被去重跳过了（`sent: false`）。

---

## 第 4 步：排错

先在这几个地方找线索：

- `~/.pixmob_state/hook.log`：每个 hook 事件一行，写着识别出的 agent、事件名、收到的字段名，以及做了什么。
- `~/.pixmob_state/controller.log`：琥珀灯亮起、结果灯、熄灯、发送失败的记录。
- `python agents/pixmob_cloud_client.py approval status`：现在哪些 agent 在等、等了多久、控制进程是否在运行。

| 现象 | 可能原因 | 处理 |
| :--- | :--- | :--- |
| 弹了确认，手环没亮，`hook.log` 也没有新行 | hook 没被加载 | Claude Code：新开会话；Codex：在 `/hooks` 里信任；Antigravity：重启；再用 `install_hooks.py status` 确认已安装 |
| `hook.log` 有 `start` 行，但手环没亮 | 1 秒内就批准了，属于正常；或者控制进程、巴法云出错 | 看 `controller.log`；按第 1 步重新测一遍链路 |
| `hook.log` 里是 `出错` 开头的行 | 适配器异常（已自动放行，不影响 agent） | 提 issue 时附上那几行 |
| 批准后琥珀灯不灭 | 没收到「工具开始执行」的事件 | 在 `hook.log` 里找有没有 PostToolUse 行；临时处理用 `approval resolve approved --all` |
| 拒绝后琥珀灯又亮了很久 | 拒绝是推断的：要等这一轮结束或你发下一条消息才熄 | 属于已知限制；着急可以运行 `python agents/pixmob_cloud_client.py off` |
| Antigravity 普通命令也被要求确认 | 高风险规则太宽 | 调整 `approval_risk_patterns` 或 `approval_risk_patterns_extra` |
| 同一事件在 `hook.log` 里出现两次 | Grok Build 同时读到了两份配置 | 无害；不想重复就卸载其中一份 |
| 长任务结束没闪紫灯 | 本轮不到 60 秒、中途有被拒的请求、处于免打扰时段，或 1 分钟内刚闪过 | `hook.log` 里 Stop 那一行会写明原因；阈值用 `done_min_turn_s` 调 |
| 紫灯闪得太频繁 | 你的任务普遍超过 60 秒 | 把 `done_min_turn_s` 调大（如 `180`），或设为 `0` 关闭 |
| `install_hooks.py` 提示不是合法 JSON | 配置文件本身有语法错误 | 先修好文件（或从备份恢复）再装 |

---

## 卸载

**卸载 hook：** 只删 PixMob 的条目，你自己的 hook 保留。

```powershell
python agents/integrations/install_hooks.py uninstall claude codex antigravity
```

**卸载 DeepSeek Harness 插件：**

```powershell
npx @deepseek-ai/dsh plugin --profile web remove dsh-pixmob-approval
```

**其他：**

- **MCP 和规则：** 删掉第 3 步加的那几段。
- **从备份恢复：** 配置文件旁边的 `*.pixmob-backup-*` 都是安装前的原样，复制回去就能还原。
- **打包版的 hook 程序：** 放在 `~/.pixmob_hook`，卸载所有 agent 的 hook 并重启它们之后可以删除。
- **清空运行状态：** 先运行 `python agents/pixmob_cloud_client.py off`，再删除 `~/.pixmob_state` 目录。
