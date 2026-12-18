#!/usr/bin/env python3
"""
PixMob 审批灯 · agent harness hook 适配器

    python pixmob_hook.py <harness> [EventName]

harness: claude | codex | grok | antigravity | generic

把各家 agent 的「正在等人批准工具调用」事件映射到手环审批灯（多个 agent 共用，各占一个槽位）：

  claude       Claude Code（含接 DeepSeek 等 Anthropic 兼容模型时）：PermissionRequest 亮灯，
               PostToolUse/PostToolUseFailure=批准，Stop/UserPromptSubmit=拒绝（推断），
               SessionEnd / Notification(idle_prompt)=撤销
  codex        OpenAI Codex CLI：PermissionRequest 亮灯，PostToolUse=批准，Stop/UserPromptSubmit=拒绝（推断），
               Interrupt/SessionEnd=撤销
  grok         xAI Grok Build：Notification(permission_prompt) 亮灯，PostToolUse=批准，PermissionDenied=拒绝，
               Stop/UserPromptSubmit=拒绝（推断），StopCancelled/SessionEnd/Notification(idle_prompt)=撤销
               （Grok Build 也会读取 ~/.claude/settings.json 里的 hook，收到 Grok 格式的事件会自动识别）
  antigravity  Google Antigravity：没有权限请求事件，改为在 PreToolUse 里对命中高风险规则的命令
               返回 force_ask（保证一定弹确认）并亮灯；PostToolUse=批准（错误信息像拒绝时记为拒绝），
               下一次 PreInvocation=拒绝（推断），Stop=拒绝或撤销
  generic      任意自定义集成（如 DeepSeek Harness 插件）：stdin 传
               {"op":"start"|"resolve", "agent", "session", "slot", "tool", "reason", "outcome"}

任务完成灯（紫色慢闪三下）：claude / codex / grok 在用户发消息时开始计时（antigravity 在本轮第一次调用模型时），
本轮正常结束、没有被拒的请求、且持续时间 >= done_min_turn_s（默认 60 秒，设为 0 关闭）时自动闪一次；
遵守免打扰时段，1 分钟内不重复（模型自己发过 done 时 hook 不再发）。

设计约束：
  - 只改本地状态文件 (~/.pixmob_state/approvals.json) 并按需拉起后台控制进程，联网发灯由控制进程完成，
    hook 本身通常零点几秒内退出，不拖慢 agent。
  - 永远 exit 0，任何异常都不会阻断 agent；只有 Antigravity 的事件必须输出 JSON（PreToolUse 默认 allow）。
  - 命令内容只写进本地状态文件供 status 查看，不会发到巴法云或手环。
  - 每次事件在 ~/.pixmob_state/hook.log 记一行（事件名、字段名、动作），方便核对各家 harness 实际发来的字段。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

HARNESSES = ("claude", "codex", "grok", "antigravity", "generic")

# Grok Build 默认不弹确认的工具：它们的 PostToolUse 不代表「刚刚批准了什么」
GROK_AUTO_TOOLS = {
    "read_file", "list_dir", "grep", "web_search", "todo_write",
    "get_command_or_subagent_output", "kill_command_or_subagent",
    "Read", "Grep", "Glob", "ListDir", "WebSearch", "TodoWrite",
}

# Antigravity 高风险命令默认规则（大小写不敏感）；可在配置文件 approval_risk_patterns / approval_risk_patterns_extra 覆盖或追加
DEFAULT_RISK_PATTERNS = [
    r"\brm\s+(-[a-z]+\s+)*-[a-z]*[rf]",                 # rm -rf / rm -r / rm -f
    r"\bRemove-Item\b[^\n]*-Recurse",                    # PowerShell 递归删除
    r"\b(rmdir|rd)\s+/s\b",                              # cmd 递归删除目录
    r"\bdel\s+(/[a-z]\s+)*/[sq]\b",                      # cmd del /s /q
    r"\bgit\s+push\b",
    r"\bgit\s+reset\s+--hard\b",
    r"\bgit\s+clean\s+-[a-z]*f",
    r"\bgit\s+branch\s+(?-i:-D)\b",
    r"\b(kubectl|helm)\s+(delete|apply|upgrade|uninstall|rollout|scale)\b",
    r"\bterraform\s+(apply|destroy)\b",
    r"\b(drop|truncate)\s+(table|database|schema)\b",
    r"\b(npm|pnpm|yarn|cargo|twine|gem)\s+publish\b",
    r"\bdocker\s+(rm|rmi|system\s+prune|volume\s+rm)\b",
    r"\b(shutdown|reboot|poweroff)\b",
    r"\b(curl|wget|iwr|Invoke-WebRequest)\b[^\n|]*\|\s*(sh|bash|zsh|iex|Invoke-Expression)\b",
    r"\b(chmod|chown)\s+-R\b",
    r"\bmkfs(\.\w+)?\b",
]

DENIAL_RE = re.compile(r"den(y|ied)|reject|declin|not\s+approved|refus|cancel+ed|user\s+aborted", re.I)


# ======================== 通用工具 ========================

def _hook_log(line: str) -> None:
    try:
        from pixmob_cloud_client import _trim_log, state_dir

        path = state_dir() / "hook.log"
        _trim_log(path)
        with open(path, "a", encoding="utf-8") as fp:
            fp.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")
    except Exception:
        pass


def _fp(tool: str, tool_input: Any) -> str:
    raw = json.dumps([tool or "", tool_input], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _summary(tool: str, tool_input: Any) -> str:
    if isinstance(tool_input, dict):
        for k in ("command", "CommandLine", "cmd", "file_path", "path", "Path", "url"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                return f"{tool}: {' '.join(v.split())[:100]}"
    return tool or "tool"


def _pascal(name: str) -> str:
    if "_" in name or name.islower():
        return "".join(part[:1].upper() + part[1:] for part in name.split("_") if part)
    return name


def _event_name(payload: dict[str, Any], forced: str) -> str:
    if forced:
        return _pascal(forced)
    for key in ("hook_event_name", "hookEventName"):  # Grok Build 两种都给：前者 PascalCase，后者 snake_case
        val = payload.get(key)
        if isinstance(val, str) and val:
            return _pascal(val)
    return ""


def _detect(flag: str, payload: dict[str, Any]) -> str:
    """按事件内容识别真实来源：Grok Build 会复用 ~/.claude/settings.json 里的 hook。"""
    if "conversationId" in payload:
        return "antigravity"
    if "sessionId" in payload or "toolUseId" in payload:
        return "grok"
    return flag if flag in HARNESSES else "generic"


def _cfg() -> dict[str, Any]:
    try:
        from pixmob_cloud_client import load_local_config

        return load_local_config()
    except Exception:
        return {}


def _hook_ttl(cfg: dict[str, Any]) -> int:
    try:
        return int(cfg.get("hook_approval_ttl_s", 600))
    except (TypeError, ValueError):
        return 600


def _hook_grace(cfg: dict[str, Any]) -> float:
    try:
        return float(cfg.get("hook_grace_s", 1.0))
    except (TypeError, ValueError):
        return 1.0


def _ensure_controller() -> None:
    from pixmob_cloud_client import ensure_controller

    ensure_controller(
        channel=os.environ.get("PIXMOB_CHANNEL", "auto"),
        dry_run=os.environ.get("PIXMOB_DRY_RUN") == "1",
        config_path=os.environ.get("PIXMOB_CONFIG") or None,
    )


def _start(slot: str, **kwargs: Any) -> str:
    from pixmob_cloud_client import approval_start

    res = approval_start(slot, **kwargs)
    if res.get("started"):
        _ensure_controller()
        return f"start {slot}"
    return f"start skipped {slot} ({res.get('skipped')})"


def _resolve_res(outcome: str, **kwargs: Any) -> dict[str, Any]:
    from pixmob_cloud_client import approval_resolve

    res = approval_resolve(outcome, **kwargs)
    if res.get("flash"):
        _ensure_controller()
    return res


def _describe(res: dict[str, Any]) -> str:
    if res.get("resolved"):
        return f"{res['outcome']} {','.join(res['resolved'])}" + ("" if res.get("flash") else " (未亮过灯，静默结束)")
    return "无等待中的审批"


def _resolve(outcome: str, **kwargs: Any) -> str:
    return _describe(_resolve_res(outcome, **kwargs))


def _done_min_turn_s(cfg: dict[str, Any]) -> float:
    try:
        return float(cfg.get("done_min_turn_s", 60))
    except (TypeError, ValueError):
        return 60.0


def _turn_begin(agent: str, session: str, *, only_if_absent: bool = False) -> None:
    from pixmob_cloud_client import turn_begin

    turn_begin(agent, session, only_if_absent=only_if_absent)


def _turn_finish(agent: str, session: str, cfg: dict[str, Any], *, completed: bool, rejected_any: bool) -> str:
    """一轮结束：正常完成且没有被拒的请求时，按持续时间决定是否闪完成灯；否则只清掉计时。"""
    from pixmob_cloud_client import notify_turn_done, turn_end

    if not completed or rejected_any:
        turn_end(agent, session)
        return "本轮未正常完成，不闪完成灯" if not completed else "本轮有请求没等到执行（推断被拒），不闪完成灯"
    queued, text = notify_turn_done(agent, session, min_turn_s=_done_min_turn_s(cfg), cfg=cfg)
    if queued:
        _ensure_controller()
    return text


WORKING_EVENTS = {"UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "PreInvocation"}


def _keep_band_awake(harness: str, event: str, p: dict[str, Any]) -> str:
    """agent 在干活：提前叫醒手环 (约 35 秒，不发光)，做完时就能马上亮灯。"""
    if event not in WORKING_EVENTS or harness == "generic":
        return ""
    from pixmob_cloud_client import band_touch

    session = str(p.get("session_id") or p.get("sessionId") or p.get("conversationId") or "")
    if not band_touch(harness, session):
        return ""
    _ensure_controller()
    return "; 唤醒手环"


# ======================== 各 harness 的事件映射 ========================

def handle_claude_codex(agent: str, event: str, p: dict[str, Any]) -> tuple[Any, str]:
    session = str(p.get("session_id") or "")
    tool = str(p.get("tool_name") or "")
    tool_input = p.get("tool_input")
    cfg = _cfg()

    if event == "PermissionRequest":
        fp = _fp(tool, tool_input)
        action = _start(
            f"{agent}:{session[:16]}:{fp}",
            agent=agent, session=session, tool=tool, fp=fp,
            reason=_summary(tool, tool_input), ttl_s=_hook_ttl(cfg), grace_s=_hook_grace(cfg),
        )
        return None, action
    if event in ("PostToolUse", "PostToolUseFailure"):
        # 工具真的开始执行了 → 刚才的权限请求被批准（执行失败也算批准过）
        return None, _resolve("approved", agent=agent, session=session, tool=tool, fp=_fp(tool, tool_input), pick="one")
    if event == "UserPromptSubmit":
        # 用户发了新消息时还在等的请求没等到执行 → 推断为拒绝；同时开始给这一轮计时
        action = _resolve("rejected", agent=agent, session=session, pick="all")
        # 一轮进行中也会收到这个事件（中途补发消息、后台任务通知），不能把计时清零
        _turn_begin(agent, session, only_if_absent=True)
        return None, f"{action}; 开始计时"
    if event == "Stop":
        # 本轮结束时还在等的请求没等到执行 → 推断为拒绝；否则本轮够长就闪完成灯
        res = _resolve_res("rejected", agent=agent, session=session, pick="all")
        done = _turn_finish(agent, session, cfg, completed=True, rejected_any=bool(res["resolved"]))
        return None, f"{_describe(res)}; {done}"
    if event in ("SessionEnd", "Interrupt"):
        action = _resolve("cancelled", agent=agent, session=session, pick="all")
        _turn_finish(agent, session, cfg, completed=False, rejected_any=False)
        return None, f"{action}; 清除计时"
    if event == "Notification":
        ntype = str(p.get("notification_type") or "")
        if ntype == "idle_prompt":
            return None, _resolve("cancelled", agent=agent, session=session, pick="all")
        return None, f"忽略 Notification({ntype})：权限请求已由 PermissionRequest 处理"
    return None, "忽略"


def handle_grok(event: str, p: dict[str, Any]) -> tuple[Any, str]:
    session = str(p.get("sessionId") or p.get("session_id") or "")
    tool = str(p.get("toolName") or p.get("tool_name") or "")
    tool_input = p.get("toolInput") if "toolInput" in p else p.get("tool_input")
    cfg = _cfg()

    if event == "Notification":
        ntype = str(p.get("notificationType") or p.get("notification_type") or "")
        if ntype == "permission_prompt":
            reason = _summary(tool, tool_input) if tool else str(p.get("message") or "Grok Build 权限确认")
            return None, _start(
                f"grok:{session[:16]}",
                agent="grok", session=session, tool=tool, fp="",
                reason=reason, ttl_s=_hook_ttl(cfg), grace_s=_hook_grace(cfg),
            )
        if ntype == "idle_prompt":
            return None, _resolve("cancelled", agent="grok", session=session, pick="all")
        return None, f"忽略 Notification({ntype})"
    if event in ("PostToolUse", "PostToolUseFailure"):
        if tool in GROK_AUTO_TOOLS:
            return None, f"忽略只读工具 {tool}"
        return None, _resolve("approved", agent="grok", session=session, tool=tool or None, pick="one")
    if event == "PermissionDenied":
        return None, _resolve("rejected", agent="grok", session=session, pick="all")
    if event == "UserPromptSubmit":
        action = _resolve("rejected", agent="grok", session=session, pick="all")
        _turn_begin("grok", session, only_if_absent=True)
        return None, f"{action}; 开始计时"
    if event == "Stop":
        res = _resolve_res("rejected", agent="grok", session=session, pick="all")
        # reason=end_turn 是正常完成；channel_closed / shutdown 是会话关闭时补发的 Stop
        completed = str(p.get("reason") or "") not in ("channel_closed", "shutdown")
        done = _turn_finish("grok", session, cfg, completed=completed, rejected_any=bool(res["resolved"]))
        return None, f"{_describe(res)}; {done}"
    if event == "StopFailure":
        action = _resolve("rejected", agent="grok", session=session, pick="all")
        _turn_finish("grok", session, cfg, completed=False, rejected_any=False)
        return None, f"{action}; 本轮出错，不闪完成灯"
    if event in ("StopCancelled", "SessionEnd"):
        action = _resolve("cancelled", agent="grok", session=session, pick="all")
        _turn_finish("grok", session, cfg, completed=False, rejected_any=False)
        return None, f"{action}; 清除计时"
    return None, "忽略"


def _risk_patterns(cfg: dict[str, Any]) -> list[re.Pattern[str]]:
    base = cfg.get("approval_risk_patterns")
    patterns = list(base) if isinstance(base, list) and base else list(DEFAULT_RISK_PATTERNS)
    extra = cfg.get("approval_risk_patterns_extra")
    if isinstance(extra, list):
        patterns += extra
    compiled = []
    for pat in patterns:
        try:
            compiled.append(re.compile(str(pat), re.I))
        except re.error:
            continue
    return compiled


def _risk_text(name: str, args: Any) -> str:
    if isinstance(args, dict):
        for k in ("CommandLine", "command", "cmd"):
            if isinstance(args.get(k), str):
                return args[k]
        return f"{name} {json.dumps(args, ensure_ascii=False, default=str)}"
    return f"{name} {args}"


def handle_antigravity(event: str, p: dict[str, Any]) -> tuple[Any, str]:
    conv = str(p.get("conversationId") or "")
    call = p.get("toolCall") if isinstance(p.get("toolCall"), dict) else {}
    call_id = str(call.get("id") or "")
    name = str(call.get("name") or "")
    args = call.get("args")
    cfg = _cfg()

    if event == "PreToolUse":
        text = _risk_text(name, args)
        hit = next((pat.pattern for pat in _risk_patterns(cfg) if pat.search(text)), None)
        if not hit:
            return {"decision": "allow"}, f"放行（未命中高风险规则）{name}"
        decision = str(cfg.get("antigravity_risky_decision") or "force_ask")
        if decision not in ("force_ask", "ask"):
            decision = "force_ask"
        action = _start(
            f"antigravity:{conv[:16]}:{call_id or _fp(name, args)}",
            agent="antigravity", session=conv, tool=name, fp=call_id,
            reason=_summary(name, args), ttl_s=_hook_ttl(cfg), grace_s=_hook_grace(cfg),
        )
        out = {"decision": decision, "reason": "PixMob：高风险操作，手环已亮琥珀灯，请确认后继续"}
        return out, f"{decision}（命中 {hit}）; {action}"
    if event == "PostToolUse":
        err = str(p.get("error") or "")
        outcome = "rejected" if err and DENIAL_RE.search(err) else "approved"
        return {}, _resolve(outcome, agent="antigravity", session=conv, fp=call_id, pick="one", strict_fp=True)
    if event == "PreInvocation":
        # 模型被再次调用时等待中的工具仍没有执行结果 → 推断为被拒绝；本轮第一次调用模型时开始计时
        action = _resolve("rejected", agent="antigravity", session=conv, pick="all")
        _turn_begin("antigravity", conv, only_if_absent=True)
        return {}, action
    if event == "Stop":
        reason = str(p.get("terminationReason") or "")
        outcome = "cancelled" if reason == "USER_CANCELED" else "rejected"
        res = _resolve_res(outcome, agent="antigravity", session=conv, pick="all")
        normal_end = reason in ("NO_TOOL_CALL", "")
        if normal_end and not res["resolved"] and (p.get("fullyIdle") is False or p.get("continuationActive") is True):
            return {}, "还有后台任务或续跑，继续计时"
        done = _turn_finish("antigravity", conv, cfg, completed=normal_end, rejected_any=bool(res["resolved"]))
        return {}, f"{_describe(res)}; {done}"
    return {}, "忽略"


def handle_generic(_event: str, p: dict[str, Any]) -> tuple[Any, str]:
    op = str(p.get("op") or "")
    agent = str(p.get("agent") or "generic")[:32]
    session = str(p.get("session") or "")
    slot = f"{agent}:{p.get('slot') or session or 'default'}"
    cfg = _cfg()
    if op == "start":
        grace = p.get("grace_s")
        return None, _start(
            slot,
            agent=agent, session=session, tool=str(p.get("tool") or ""), fp="",
            reason=str(p.get("reason") or p.get("tool") or agent),
            ttl_s=p.get("ttl_s") or _hook_ttl(cfg),
            grace_s=_hook_grace(cfg) if grace is None else float(grace),
        )
    if op == "resolve":
        return None, _resolve(str(p.get("outcome") or "cancelled"), slot_id=slot, tombstone=True)
    if op == "end_session":
        return None, _resolve(str(p.get("outcome") or "cancelled"), agent=agent, session=session, pick="all")
    return None, f"未知 op: {op!r}"


def _default_output(harness: str, event: str) -> Any:
    if harness != "antigravity":
        return None
    return {"decision": "allow"} if event == "PreToolUse" else {}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if getattr(sys, "frozen", False) and "_controller" in argv:
        # 打包版只有这一个程序，后台控制进程也由它启动（见 ensure_controller）
        from pixmob_cloud_client import main as client_main

        return client_main(argv)
    flag = (argv[0] if argv else "generic").strip().lower()
    forced_event = argv[1] if len(argv) > 1 else ""

    payload: dict[str, Any] = {}
    try:
        # agent 发来的是 UTF-8；中文 Windows 的 sys.stdin 默认按 GBK 解码，遇到中文会读坏整个事件
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw) if raw.strip() else {}
        payload = parsed if isinstance(parsed, dict) else {}
    except Exception:
        payload = {}

    harness = _detect(flag, payload)
    event = _event_name(payload, forced_event)
    out = _default_output(harness, event)
    try:
        if harness in ("claude", "codex"):
            out, action = handle_claude_codex(harness, event, payload)
        elif harness == "grok":
            out, action = handle_grok(event, payload)
        elif harness == "antigravity":
            out, action = handle_antigravity(event, payload)
        else:
            out, action = handle_generic(event, payload)
        action += _keep_band_awake(harness, event, payload)
    except Exception as exc:
        action = f"出错（已放行，不影响 agent）: {exc!r}"

    via = "" if harness == flag else f" (配置为 {flag}，按事件内容识别)"
    _hook_log(f"{harness}{via} {event or '-'} | 字段={sorted(payload)[:14]} | {action}")
    if out is not None:
        sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
