#!/usr/bin/env python3
"""
PixMob 审批灯 hook 一键安装 / 卸载

    python install_hooks.py status
    python install_hooks.py install claude codex antigravity [--dry-run]
    python install_hooks.py uninstall claude [--dry-run]

支持的 agent:
    claude       Claude Code       → ~/.claude/settings.json（合并进已有的 hooks）
    codex        Codex CLI         → ~/.codex/hooks.json（合并）
    grok         Grok Build        → ~/.grok/hooks/pixmob.json（独立文件）
    antigravity  Google Antigravity → ~/.gemini/config/hooks.json（合并 pixmob-approval-light 一项）
    dsh          DeepSeek Harness  → 更新插件配置里的 Python 路径，并给出 dsh plugin 安装命令

安全约定:
    - 修改前把原文件备份为 <文件名>.pixmob-backup-<时间>
    - 只增删命令里调用 pixmob_hook 的条目，你自己的其他 hook 原样保留；重复安装不会重复添加
    - 原文件不是合法 JSON 时直接停止，不做任何修改
    - 命令使用当前 Python 解释器的绝对路径，避免 agent 运行 hook 时在 PATH 里找不到 python
    - 打包版桌面控制台没有 Python，改用随包附带的独立 hook 程序，安装时解压到 ~/.pixmob_hook/<版本>/
    - 不会打印配置文件的内容（里面可能有密钥），只显示要增删哪些事件
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

FROZEN = bool(getattr(sys, "frozen", False))  # 在打包版桌面控制台里运行
HERE = Path(sys._MEIPASS) / "agents" / "integrations" if FROZEN else Path(__file__).resolve().parent
HOOK_SCRIPT = HERE.parent / "pixmob_hook.py"
HOOK_ARCHIVE = HERE.parent / "pixmob_hook.tar.gz"  # 只有打包版里有，由 packaging/pixmob.spec 生成
HOOK_VERSION = HERE.parent / "pixmob_hook.version"  # 同上；hook 源码变了才会变
MARKER_RE = re.compile(r"""pixmob_hook(\.py|\.exe)?["']?(\s|$)""")  # 源码版和打包版的命令都能认出来
AG_KEY = "pixmob-approval-light"
AGENTS = ("claude", "codex", "grok", "antigravity", "dsh")

SAMPLES = {
    "claude": HERE / "claude-code.settings.json",
    "codex": HERE / "codex.hooks.json",
    "grok": HERE / "grok-build.pixmob.json",
    "antigravity": HERE / "antigravity.hooks.json",
}


class InstallError(Exception):
    pass


# ======================== 路径与命令 ========================

def _posix(p: Path | str) -> str:
    return str(p).replace("\\", "/")


def _no_space(p: Path | str) -> str:
    """路径带空格时换成 Windows 短路径（8.3 格式）；换不了就原样返回。"""
    if " " in str(p) and os.name == "nt":
        import ctypes

        buf = ctypes.create_unicode_buffer(1024)
        if 0 < ctypes.windll.kernel32.GetShortPathNameW(str(p), buf, len(buf)) < len(buf):
            return _posix(buf.value)
    return _posix(p)


def python_exe() -> Path:
    exe = Path(sys.executable)
    # 桌面控制台由 pythonw 启动，但 hook 要读写标准输入输出，必须用同目录的 python.exe
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        return exe.with_name("python.exe")
    return exe


def python_cmd() -> str:
    exe = _no_space(python_exe())
    # 解释器路径带空格时各家 shell 的引号规则不一致（PowerShell 需要 & 调用），退回 PATH 里的 python
    return "python" if " " in exe else exe


def bundled_hook_exe() -> Path:
    # 每个版本一个目录：旧版可能正被 agent 使用，Windows 上无法覆盖
    name = "pixmob_hook.exe" if os.name == "nt" else "pixmob_hook"
    return Path.home() / ".pixmob_hook" / HOOK_VERSION.read_text(encoding="ascii").strip() / name


def ensure_hook_runtime() -> None:
    """确认 hook 程序可用；打包版第一次接入时解压到用户目录。"""
    if not FROZEN:
        if not HOOK_SCRIPT.is_file():
            raise InstallError(f"找不到 {HOOK_SCRIPT}，请确认 integrations 目录还在 agents 下面")
        return
    if not (HOOK_ARCHIVE.is_file() and HOOK_VERSION.is_file()):
        raise InstallError("安装包里缺少 hook 程序，请重新下载桌面控制台")
    exe = bundled_hook_exe()
    if exe.is_file():
        return
    root = exe.parent.parent
    root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="tmp-", dir=root))
    try:
        with tarfile.open(HOOK_ARCHIVE) as tar:
            tar.extractall(tmp / "x", filter="data")
        os.replace(tmp / "x", exe.parent)  # 整个目录一次到位，不会留下解压一半的程序
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def hook_argv(agent: str) -> list[str]:
    """直接启动 hook 进程用的参数（不经过 shell）。"""
    if FROZEN:
        return [str(bundled_hook_exe()), agent]
    return [str(python_exe()), str(HOOK_SCRIPT), agent]


def hook_command(agent: str) -> str:
    """写进 agent 配置的命令行。"""
    target = _no_space(bundled_hook_exe() if FROZEN else HOOK_SCRIPT)
    if " " in target:
        target = f'"{target}"'
    return f"{target} {agent}" if FROZEN else f"{python_cmd()} {target} {agent}"


def target_path(agent: str) -> Path:
    home = Path.home()
    if agent == "claude":
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude") / "settings.json"
    if agent == "codex":
        return Path(os.environ.get("CODEX_HOME") or home / ".codex") / "hooks.json"
    if agent == "grok":
        return home / ".grok" / "hooks" / "pixmob.json"
    if agent == "antigravity":
        return home / ".gemini" / "config" / "hooks.json"
    if agent == "dsh":
        return HERE / "deepseek-harness" / "cordis.patch.yml"
    raise InstallError(f"不支持的 agent: {agent}")


def agent_detected(agent: str) -> bool:
    home = Path.home()
    probe = {
        "claude": Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude"),
        "codex": Path(os.environ.get("CODEX_HOME") or home / ".codex"),
        "grok": home / ".grok",
        "antigravity": home / ".gemini",
        "dsh": home / ".dsh",
    }[agent]
    return probe.exists()


# ======================== JSON 读写 ========================

def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8-sig")
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InstallError(f"{path} 不是合法 JSON（第 {exc.lineno} 行第 {exc.colno} 列），为避免弄坏它已停止，请先手动修好") from exc
    if not isinstance(data, dict):
        raise InstallError(f"{path} 顶层不是 JSON 对象，已停止")
    return data


def _backup(path: Path) -> Path | None:
    if not path.is_file():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.pixmob-backup-{stamp}")
    backup.write_bytes(path.read_bytes())
    return backup


def _write_json(path: Path, data: dict[str, Any]) -> Path | None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    json.loads(text)  # 写之前再校验一次
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = _backup(path)
    tmp = path.with_name(f"{path.name}.pixmob-tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return backup


# ======================== 生成我们的 hook 条目 ========================

def _with_command(node: Any, command: str) -> Any:
    """把样例里所有调用 pixmob_hook 的 command 换成本机的实际命令。"""
    if isinstance(node, dict):
        out = {k: _with_command(v, command) for k, v in node.items()}
        if isinstance(out.get("command"), str) and MARKER_RE.search(out["command"]):
            out["command"] = command
        return out
    if isinstance(node, list):
        return [_with_command(v, command) for v in node]
    return node


def our_block(agent: str) -> dict[str, Any]:
    sample = json.loads(SAMPLES[agent].read_text(encoding="utf-8"))
    return _with_command(sample, hook_command(agent))


def _is_ours(handler: Any) -> bool:
    return isinstance(handler, dict) and bool(MARKER_RE.search(str(handler.get("command", ""))))


def _strip_ours(hooks: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """去掉 hooks 里所有我们的条目；返回新 hooks 和被动过的事件名。"""
    out: dict[str, Any] = {}
    touched: list[str] = []
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            out[event] = groups
            continue
        kept_groups = []
        removed_any = False
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                handlers = group["hooks"]
                kept = [h for h in handlers if not _is_ours(h)]
                if len(kept) != len(handlers):
                    removed_any = True
                    if not kept:
                        continue
                    group = {**group, "hooks": kept}
            elif _is_ours(group):  # Antigravity 平铺式事件 / 不规范写法
                removed_any = True
                continue
            kept_groups.append(group)
        if removed_any:
            touched.append(event)
            if not kept_groups:
                continue
        out[event] = kept_groups
    return out, touched


def _has_ours(node: Any) -> bool:
    if isinstance(node, dict):
        return _is_ours(node) or any(_has_ours(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_ours(v) for v in node)
    return False


# ======================== 各 agent 的安装 / 卸载 ========================

def _merge_events(agent: str, install: bool, dry_run: bool) -> str:
    """Claude Code / Codex：settings 里的 hooks.{事件: [matcher 组]} 结构。"""
    path = target_path(agent)
    data = _load_json(path)
    existed = data is not None
    data = copy.deepcopy(data) if data else {}

    if agent == "codex":
        cfg = path.parent / "config.toml"
        # [hooks.state…] 只是 Codex 记录的信任状态，不是 hook 定义
        if install and cfg.is_file() and re.search(r"^\s*\[\[?hooks(?!\.state\b)[.\]]", cfg.read_text(encoding="utf-8", errors="replace"), re.M):
            raise InstallError(
                f"{cfg} 里已经有 [hooks] 配置。Codex 不建议同一层同时用 config.toml 和 hooks.json，"
                f"请参照 codex.hooks.json 手动把条目写成 TOML 加到 config.toml"
            )

    if "hooks" in data and not isinstance(data["hooks"], dict):
        raise InstallError(f"{path} 里的 hooks 不是 JSON 对象，为避免覆盖你的配置已停止，请手动合并")
    hooks, removed = _strip_ours(data.get("hooks") or {})
    added: list[str] = []
    if install:
        block = our_block(agent)
        for event, groups in block["hooks"].items():
            hooks.setdefault(event, [])
            hooks[event] = list(hooks[event]) + groups
            added.append(event)
        if agent == "codex" and "description" not in data and block.get("description"):
            data["description"] = block["description"]
    if hooks:
        data["hooks"] = hooks
    else:
        data.pop("hooks", None)

    if not install and not removed:
        return f"{path}：没有 PixMob 的 hook，无需卸载"
    summary = (f"添加事件 {', '.join(added)}" + (f"（先移除旧条目：{', '.join(removed)}）" if removed else "")) if install \
        else f"移除事件 {', '.join(removed)} 里的 PixMob 条目"
    if dry_run:
        return f"[演练] {path}：{summary}"
    backup = _write_json(path, data)
    note = f"，原文件备份为 {backup.name}" if backup else ("" if existed else "（新建文件）")
    return f"{path}：{summary}{note}"


def _antigravity(install: bool, dry_run: bool) -> str:
    path = target_path("antigravity")
    data = _load_json(path)
    existed = data is not None
    data = copy.deepcopy(data) if data else {}
    had = AG_KEY in data
    if install:
        data[AG_KEY] = our_block("antigravity")[AG_KEY]
        summary = "更新 pixmob-approval-light" if had else "添加 pixmob-approval-light"
    else:
        if not had:
            return f"{path}：没有 PixMob 的 hook，无需卸载"
        data.pop(AG_KEY)
        summary = "移除 pixmob-approval-light"
    if dry_run:
        return f"[演练] {path}：{summary}"
    if not install and not data and existed:
        backup = _backup(path)
        path.unlink()
        return f"{path}：{summary}，文件已空，已删除（备份 {backup.name if backup else '-'}）"
    backup = _write_json(path, data)
    note = f"，原文件备份为 {backup.name}" if backup else ("" if existed else "（新建文件）")
    return f"{path}：{summary}{note}"


def _grok(install: bool, dry_run: bool, force: bool) -> str:
    path = target_path("grok")
    if install:
        claude_data = _load_json(target_path("claude"))
        if claude_data and _has_ours(claude_data.get("hooks")) and not force:
            return (f"跳过：Grok Build 会读取 {target_path('claude')} 里已装好的 PixMob hook，"
                    f"不需要再装一份（坚持要装加 --force，只会重复触发、结果一样）")
        if dry_run:
            return f"[演练] {path}：写入 PixMob hook 文件"
        backup = _write_json(path, our_block("grok"))
        return f"{path}：已写入" + (f"，原文件备份为 {backup.name}" if backup else "")
    if not path.is_file():
        return f"{path}：不存在，无需卸载"
    if dry_run:
        return f"[演练] 删除 {path}"
    path.unlink()
    return f"已删除 {path}"


def _dsh(install: bool, dry_run: bool, profile: str) -> str:
    plugin_dir = _posix(HERE / "deepseek-harness")
    lines = []
    if install:
        patch = target_path("dsh")
        text = patch.read_text(encoding="utf-8")
        new = re.sub(r"(?m)^(\s*python:\s*).*$", lambda m: m.group(1) + python_cmd(), text)
        new = re.sub(r"(?m)^(\s*hookScript:\s*).*$", lambda m: m.group(1) + _posix(HOOK_SCRIPT), new)
        if new != text and not dry_run:
            patch.write_text(new, encoding="utf-8")
            lines.append(f"已把 {patch.name} 里的 python / hookScript 改成本机路径")
        lines += [
            "DeepSeek Harness 需要用它自己的插件命令安装，请运行（dsh 不在 PATH 里就把 dsh 换成 npx @deepseek-ai/dsh）：",
            f"    dsh plugin --profile {profile} add {plugin_dir}",
            f"    dsh --profile {profile} --dump-config      # 能看到 pixmob-approval 一行即安装成功",
        ]
    else:
        lines += [
            "DeepSeek Harness 请运行：",
            f"    dsh plugin --profile {profile} remove dsh-pixmob-approval",
        ]
    return "\n".join(lines)


def run(action: str, agent: str, dry_run: bool, force: bool, profile: str) -> str:
    install = action == "install"
    if install and not dry_run:
        ensure_hook_runtime()
    if agent in ("claude", "codex"):
        msg = _merge_events(agent, install, dry_run)
        if agent == "codex" and install and not dry_run:
            msg += "\n    下一步：在 Codex 里运行 /hooks，逐条审核并信任这些 hook，否则 Codex 会跳过它们"
        if agent == "claude" and install and not dry_run:
            msg += "\n    下一步：重启 Claude Code（桌面 App 里新开一个会话），新会话才会加载这些 hook"
        return msg
    if agent == "antigravity":
        msg = _antigravity(install, dry_run)
        if install and not dry_run:
            msg += "\n    下一步：重启 Antigravity；高风险命令（rm -rf、git push 等）此后一定会弹确认"
        return msg
    if agent == "grok":
        return _grok(install, dry_run, force)
    if agent == "dsh":
        return _dsh(install, dry_run, profile)
    raise InstallError(f"不支持的 agent: {agent}")


def _our_commands(hooks: Any) -> set[tuple[str, str]]:
    """{(事件, 命令)}：只比较这两样，用户自己调过的 matcher / timeout 不算差异。"""
    found: set[tuple[str, str]] = set()

    def walk(event: str, node: Any) -> None:
        if isinstance(node, list):
            for v in node:
                walk(event, v)
        elif isinstance(node, dict):
            if _is_ours(node):
                found.add((event, node["command"]))
            walk(event, node.get("hooks"))

    for event, groups in (hooks.items() if isinstance(hooks, dict) else ()):
        walk(event, groups)
    return found


def hook_state(agent: str) -> str:
    """claude / codex / antigravity / grok 的接入状态。

    'installed' 已接入；'stale' 有 PixMob 条目，但不完整、被停用或指向另一份程序；'missing' 未接入。
    配置文件读不了时抛 InstallError。
    """
    data = _load_json(target_path(agent)) or {}
    wanted = our_block(agent)
    if agent == "antigravity":
        have, wanted = data.get(AG_KEY), wanted[AG_KEY]
        if have is None:
            return "missing"
        if not isinstance(have, dict) or have.get("enabled") is False:
            return "stale"
    else:
        have, wanted = data.get("hooks"), wanted["hooks"]
        if not _has_ours(have):
            return "missing"
    return "installed" if _our_commands(have) == _our_commands(wanted) else "stale"


def status() -> str:
    lines = [
        f"hook 命令：{hook_command('<agent>')}",
        f"hook 脚本：{'存在' if HOOK_SCRIPT.is_file() else '缺失！'} {_posix(HOOK_SCRIPT)}",
        "",
    ]
    for agent in AGENTS:
        if agent == "dsh":
            lines.append(f"{'dsh':<12} 插件目录 {_posix(HERE / 'deepseek-harness')}（用 dsh plugin 安装，这里无法检测）")
            continue
        path = target_path(agent)
        try:
            state = {"installed": "已安装", "stale": "需要重装", "missing": "未安装"}[hook_state(agent)]
        except InstallError as exc:
            state = f"无法读取：{exc}"
        found = "检测到" if agent_detected(agent) else "未检测到"
        lines.append(f"{agent:<12} {found:<5} {state:<5} {path}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="PixMob 审批灯 hook 一键安装 / 卸载")
    p.add_argument("action", choices=["status", "install", "uninstall"])
    p.add_argument("agents", nargs="*", help="claude / codex / grok / antigravity / dsh，可写多个")
    p.add_argument("--dry-run", action="store_true", help="只显示会改什么，不写文件")
    p.add_argument("--force", action="store_true", help="已装 Claude Code 配置时仍然为 Grok Build 单独安装")
    p.add_argument("--profile", default="web", help="DeepSeek Harness 的 profile 名（默认 web）")
    args = p.parse_args(argv)

    if args.action == "status":
        print(status())
        return 0

    agents = args.agents
    if not agents:
        found = [a for a in AGENTS if a != "dsh" and agent_detected(a)]
        print(f"请写明要{('安装' if args.action == 'install' else '卸载')}哪几个 agent，例如：{args.action} {' '.join(found) or 'claude codex'}")
        print(f"本机检测到：{', '.join(found) or '无'}（dsh 需要手动指定）")
        return 1
    bad = [a for a in agents if a not in AGENTS]
    if bad:
        print(f"不支持的 agent：{', '.join(bad)}（可选 {', '.join(AGENTS)}）")
        return 1
    if not HOOK_SCRIPT.is_file():
        print(f"找不到 {HOOK_SCRIPT}，请确认 integrations 目录还在 agents 下面")
        return 1

    failed = False
    for agent in agents:
        try:
            print(f"[{agent}] {run(args.action, agent, args.dry_run, args.force, args.profile)}")
        except InstallError as exc:
            failed = True
            print(f"[{agent}] 未修改：{exc}")
        except OSError as exc:
            failed = True
            print(f"[{agent}] 写文件失败，未修改：{exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
