#!/usr/bin/env python3
"""
重新生成发给 Grok Bot 的提示词，让里面内嵌的脚本与 pixmob_ctl.py 保持一致。

    python agents/grok/build_grok_prompts.py

- GROK_INSTALL_PROMPT_NOFILE.md：替换「第三步」里内嵌的 pixmob_ctl.py（其余文字不动）
- GROK_UPDATE_PROMPT.md：用 pixmob_ctl.py 和安装提示词「第四步」里的 SKILL.md 重新生成
改了 pixmob_ctl.py 或安装提示词里的技能说明后运行一次即可。
"""

from __future__ import annotations

from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "pixmob_ctl.py"
INSTALL = HERE / "GROK_INSTALL_PROMPT_NOFILE.md"
UPDATE = HERE / "GROK_UPDATE_PROMPT.md"

UPDATE_TEMPLATE = """# 发给 Grok Bot 的更新提示词（已经装过 pixmob-wristband 技能时用）

**不用再发密钥。** 这份提示词只替换脚本和技能说明，Grok 那边的 `~/.pixmob_config.json` 保持不动。
当初用附件版还是免附件版安装的，都用这一份；附件版会顺带切换成免附件版的脚本。

把下面整段（四个反引号之间的全部内容）发到你当初安装技能的那个 Grok 环境里。

> 本文件由 `python agents/grok/build_grok_prompts.py` 根据 [`pixmob_ctl.py`](pixmob_ctl.py) 和
> [`GROK_INSTALL_PROMPT_NOFILE.md`](GROK_INSTALL_PROMPT_NOFILE.md) 生成，不要手动修改。

````markdown
请更新你之前安装的 `pixmob-wristband` 技能（控制我手腕上的 PixMob LED 手环）。这次新增「任务完成灯」：耗时任务做完时手环紫色慢闪三下。

### 第一步：找到安装目录
找到你之前安装这个技能的目录：里面有 `pixmob_ctl.py` 或 `pixmob_cloud_client.py`，常见位置是 `~/.agents/skills/pixmob-wristband/`、`~/.claude/skills/pixmob-wristband/`、工作区的 `skills/pixmob-wristband/` 或 `~/pixmob-wristband/`。下文用 `<skill_dir>` 指代它的绝对路径。找不到就停下来告诉我，不要新建。

**不要修改、重写或删除 `~/.pixmob_config.json`**，也不要在回复里显示它的内容。

### 第二步：原样写入 `<skill_dir>/pixmob_ctl.py`（覆盖旧文件，一个字都不要改）
```python
{{SCRIPT}}
```

### 第三步：用下面的内容覆盖 `<skill_dir>/SKILL.md`（把 `<skill_dir>` 替换成实际绝对路径）
```markdown
{{SKILL}}
```

目录里如果还有旧的 `pixmob_cloud_client.py`，保留不动即可，新的技能说明只用 `pixmob_ctl.py`。

### 第四步：验收
依次运行，并把结果告诉我：
1. `python3 <skill_dir>/pixmob_ctl.py done --summary "更新验收" --force`：应返回 `"sent": true`，手环紫色慢闪三下（`--force` 只是让验收不受免打扰时段影响，平时不要加）
2. `python3 <skill_dir>/pixmob_ctl.py approval status`：能正常返回状态

### 之后的约定（新增一条，之前的约定不变）
- 耗时大约 1 分钟以上的任务（或者我说了「做完提醒我」）做完时，在最终回复前运行 `done --summary "<一句话>"`；普通问答不要发。
````
"""


def _block(text: str, heading: str, fence: str) -> tuple[int, int]:
    """返回 heading 之后第一个 fence 代码块内容的 [start, end) 位置。"""
    at = text.index(heading)
    start = text.index(fence + "\n", at) + len(fence) + 1
    end = text.index("\n```", start)
    return start, end


def main() -> int:
    script = SCRIPT.read_text(encoding="utf-8").rstrip("\n")
    install = INSTALL.read_text(encoding="utf-8")

    s, e = _block(install, "### 第三步", "```python")
    install = install[:s] + script + install[e:]
    INSTALL.write_text(install, encoding="utf-8")

    s, e = _block(install, "### 第四步", "```markdown")
    skill = install[s:e]
    if not skill.startswith("---\nname: pixmob-wristband"):
        raise SystemExit("没在安装提示词「第四步」里找到 SKILL.md 内容，请检查 GROK_INSTALL_PROMPT_NOFILE.md 的结构")

    UPDATE.write_text(UPDATE_TEMPLATE.replace("{{SKILL}}", skill).replace("{{SCRIPT}}", script), encoding="utf-8")

    # 校验：两份提示词里内嵌的脚本都与 pixmob_ctl.py 逐字一致
    for doc, heading in ((INSTALL, "### 第三步"), (UPDATE, "### 第二步")):
        text = doc.read_text(encoding="utf-8")
        s, e = _block(text, heading, "```python")
        if text[s:e] != script:
            raise SystemExit(f"{doc.name} 里的脚本与 pixmob_ctl.py 不一致")
    print(f"已更新 {INSTALL.name} 与 {UPDATE.name}，内嵌脚本均与 pixmob_ctl.py 一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
