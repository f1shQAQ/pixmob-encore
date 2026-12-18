#!/usr/bin/env python3
"""
PixMob Wave2 Gen3 (922.36 MHz) — 零外部依赖标准 MCP (Model Context Protocol) Server
只提供两类能力: 审批等待灯 (持续亮到人类答复) 与实时提醒灯 (分级 + 去重 + 免打扰)。
同时支持:
  1. 本地 stdio 模式 (默认): 供 Grok Desktop / Cursor / Claude / Antigravity / 本地 Bot 直接挂载
  2. Streamable HTTP 模式 (--http --port 8766): 内置 Bearer Token 常量时间鉴权 (401) + 令牌桶限流 (429)

自动加载 ~/.pixmob_config.json (或环境变量 BEMFA_UID / BEMFA_TOPIC / PIXMOB_SECRET)，
优先通过巴法云 HTTPS 签名推送控制手环 (ESP32 插充电宝脱机可用)，未配云时自动回退本机 127.0.0.1:8765。
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

from pixmob_cloud_client import (  # noqa: E402
    ALERT_LEVELS,
    APPROVAL_OUTCOMES,
    HOLD_DEFAULT_ESCALATE_S,
    HOLD_DEFAULT_TTL_S,
    HOLD_MAX_TTL_S,
    HOLD_MIN_TTL_S,
    PixMobCloudClient,
    approval_cancel_all,
    approval_resolve,
    approval_start,
    approval_status,
    ensure_controller,
    load_local_config,
    make_sender,
    note_external_fx,
    send_alert,
    wake_full,
)

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {
    "name": "pixmob-wave2-grok-mcp",
    "version": "2.1.0",
}

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "request_approval_light",
        "description": (
            "在你用文字向人类提出需要批准的问题【之前】调用：用户手腕上的手环会亮起琥珀色呼吸灯，"
            "并一直亮到你调用 resolve_approval_light 为止（超过 escalate_after_seconds 无人理会会加快呼吸，"
            "超过 ttl_seconds 自动三连闪熄灭）。适用于生产部署、删除数据、对外发消息、花钱等需要人确认的操作。"
            "手环由多个 agent 共用，你只占自己的一个槽位，再次调用会替换你自己上一个请求。"
            "如果你所在的工具已经配置了 PixMob 权限 hook（工具权限弹窗会自动亮灯），不要为工具权限弹窗再调用本工具。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "待审批事项的一句话简述，只用于状态查询，不会显示在手环上。",
                },
                "ttl_seconds": {
                    "type": "integer",
                    "minimum": HOLD_MIN_TTL_S,
                    "maximum": HOLD_MAX_TTL_S,
                    "default": HOLD_DEFAULT_TTL_S,
                    "description": "最长等待秒数，超时自动熄灭。",
                },
                "escalate_after_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": HOLD_MAX_TTL_S,
                    "default": HOLD_DEFAULT_ESCALATE_S,
                    "description": "多少秒无人回应后切换为急促呼吸以引起注意（不传时默认 120 秒，ttl 更短则取 ttl 的一半）。",
                },
            },
        },
    },
    {
        "name": "resolve_approval_light",
        "description": (
            "收到人类答复后【必须】调用，否则琥珀灯会一直亮到超时："
            "approved=翠绿呼吸 4 秒，rejected=猩红急闪 3.5 秒，cancelled=直接熄灭（你主动撤回请求时用）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "outcome": {
                    "type": "string",
                    "enum": sorted(APPROVAL_OUTCOMES.keys() - {"expired"}),
                    "description": "人类的答复结果。",
                },
            },
            "required": ["outcome"],
        },
    },
    {
        "name": "send_alert_light",
        "description": (
            "用手环提醒用户发生了值得关注的实时事件（如被提及、关注的话题出现新进展、比赛进球、服务告警）。"
            "级别：info=冰蓝双闪两组（一般动态），notable=金色三连闪（尽快看一眼），"
            "urgent=红白爆闪 10 秒（必须立刻处理，无视免打扰）；"
            "done=紫色慢闪三下（用户明确要求「做完提醒我」的任务完成时，在最终回复前发；"
            "装了 PixMob hook 的工具会在超过 1 分钟的任务结束时自动发，不要重复发）。"
            "务必传 key（事件唯一标识，如帖子 ID）：同一 key 默认 6 小时内只提醒一次，定时任务重复检查时不会反复闪。"
            "返回 sent=false 表示因去重或免打扰被跳过，这是正常结果。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "level": {
                    "type": "string",
                    "enum": list(ALERT_LEVELS),
                    "description": "提醒级别。拿不准时用 info，urgent 只用于真正需要立刻处理的事，done 表示任务完成。",
                },
                "key": {
                    "type": "string",
                    "description": "事件唯一标识，用于去重。",
                },
                "summary": {
                    "type": "string",
                    "description": "一句话说明发生了什么（只回显给你，不显示在手环上）。",
                },
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": "为 true 时忽略去重与免打扰，仅在用户明确要求时使用。",
                },
            },
            "required": ["level"],
        },
    },
    {
        "name": "approval_light_status",
        "description": "查看所有 agent 当前等待中的审批（每个请求已等待多少秒、灯是否已亮）以及后台控制进程是否在运行。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "wake_wristband",
        "description": (
            "唤醒已休眠的手环（ESP32 重新上电后或之前发过 sleep 时需要）。"
            "过程约 36 秒，立即返回。一般不需要调用：发灯时 ESP32 会自动先唤醒手环。"
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "turn_off_wristband",
        "description": "立即熄灭手环，并撤销所有 agent 正在等待的审批灯（默认保留防休眠心跳，下次指令可秒亮；sleep_power_save=true 则彻底休眠省电）。仅在用户要求关灯时使用。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sleep_power_save": {
                    "type": "boolean",
                    "default": False,
                    "description": "为 true 时停止防休眠心跳，手环约 15 秒后深度休眠（下次发灯会自动唤醒，约晚 38 秒）。",
                }
            },
        },
    },
]

class TokenBucketLimiter:
    """线程安全令牌桶限流器，保护 HTTP MCP 端点不被脚本或失控 Agent 刷爆。"""

    def __init__(self, capacity: float = 5.0, refill_per_sec: float = 1.5) -> None:
        self.capacity = max(1.0, float(capacity))
        self.refill_per_sec = max(0.1, float(refill_per_sec))
        self._tokens = self.capacity
        self._last_ts = time.monotonic()
        self._lock = threading.Lock()

    def allow(self, cost: float = 1.0) -> bool:
        now = time.monotonic()
        with self._lock:
            elapsed = max(0.0, now - self._last_ts)
            self._last_ts = now
            self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_per_sec)
            if self._tokens >= cost:
                self._tokens -= cost
                return True
            return False


class PixMobMcpDispatcher:
    """标准 MCP JSON-RPC 2.0 协议路由与工具执行器。"""

    def __init__(
        self,
        config_path: Path | str | None = None,
        channel: str = "auto",
        dry_run: bool = False,
    ) -> None:
        self._config_path = config_path
        self.channel = channel
        self.dry_run = dry_run
        # 每次发送都重新加载配置，用户在桌面控制台刚点保存即可无需重启 MCP Server 立即生效
        self._send = make_sender(config_path, prefer=channel, dry_run=dry_run)
        self.client_name = "mcp"

    @property
    def slot_id(self) -> str:
        # 每个 MCP 客户端进程一个审批槽位，多个 agent 同时等待互不覆盖
        return f"mcp:{self.client_name}:{os.getpid()}"

    def _ensure_controller(self) -> None:
        ensure_controller(channel=self.channel, dry_run=self.dry_run, config_path=self._config_path)

    def _wake_in_background(self) -> None:
        def worker() -> None:
            try:
                wake_full(self._send)
            except Exception as exc:
                sys.stderr.write(f"[唤醒] 失败: {exc}\n")

        threading.Thread(target=worker, name="PixMobWake", daemon=True).start()

    def execute_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        args = arguments or {}
        if name == "request_approval_light":
            res = approval_start(
                self.slot_id,
                agent=f"mcp:{self.client_name}",
                reason=str(args.get("reason", "")),
                ttl_s=args.get("ttl_seconds"),
                escalate_after_s=args.get("escalate_after_seconds"),
                grace_s=0.0,
            )
            self._ensure_controller()
            return res

        if name == "resolve_approval_light":
            res = approval_resolve(str(args["outcome"]), slot_id=self.slot_id, flash_if_none=True)
            if res["flash"]:
                self._ensure_controller()
            return res

        if name == "approval_light_status":
            return approval_status()

        if name == "send_alert_light":
            # send_alert 内部会让审批控制进程暂停，提醒播完立即补回琥珀灯
            return send_alert(
                self._send,
                str(args["level"]),
                key=str(args.get("key", "")),
                summary=str(args.get("summary", "")),
                force=bool(args.get("force", False)),
                cfg=load_local_config(self._config_path),
            )

        if name == "wake_wristband":
            note_external_fx(38.0)
            self._wake_in_background()
            return {"ok": True, "started": True, "expected_seconds": 37}

        if name == "turn_off_wristband":
            cancelled = approval_cancel_all("turn_off_wristband")
            sleep_mode = bool(args.get("sleep_power_save", False))
            res = self._send("sleep" if sleep_mode else "off")
            return {**res, "cancelled_pending_approvals": cancelled}

        raise KeyError(f"未知的 MCP Tool: {name!r}")

    def handle_rpc_object(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """处理单条 JSON-RPC 2.0 消息；对于 Notification (无 id) 返回 None。"""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return {
                "jsonrpc": "2.0",
                "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }

        method = msg.get("method", "")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # JSON-RPC Notification (例如 notifications/initialized) 不返回响应体
        if not has_id:
            return None

        if method == "initialize":
            client_info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
            raw_name = str(client_info.get("name") or "mcp")
            self.client_name = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in raw_name)[:32] or "mcp"
            client_proto = params.get("protocolVersion")
            negotiated = client_proto if isinstance(client_proto, str) and client_proto else MCP_PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": TOOLS_SCHEMA},
            }

        if method == "tools/call":
            tool_name = str(params.get("name", ""))
            tool_args = params.get("arguments") or {}
            if tool_name not in {t["name"] for t in TOOLS_SCHEMA}:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {tool_name}"},
                }
            try:
                outcome = self.execute_tool(tool_name, tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(outcome, ensure_ascii=False),
                            }
                        ],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
                            }
                        ],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


# ======================== Transport 1: 标准 stdio 模式 ========================

def run_stdio_server(dispatcher: PixMobMcpDispatcher) -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    while True:
        line = sys.stdin.readline()
        if not line:
            break

        stripped = line.strip()
        if not stripped:
            continue

        # 兼容极少数带 Content-Length 头的客户端
        if stripped.lower().startswith("content-length:"):
            length = int(stripped.split(":", 1)[1].strip())
            while True:
                hdr = sys.stdin.readline()
                if not hdr or hdr in ("\r\n", "\n"):
                    break
            raw_body = sys.stdin.read(length)
        else:
            raw_body = stripped

        try:
            parsed = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        if isinstance(parsed, list):
            batch_out = [r for item in parsed if (r := dispatcher.handle_rpc_object(item)) is not None]
            if batch_out:
                sys.stdout.write(json.dumps(batch_out, ensure_ascii=False) + "\n")
                sys.stdout.flush()
        else:
            resp = dispatcher.handle_rpc_object(parsed)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()

    return 0


# ======================== Transport 2: Streamable HTTP 模式 ========================

class _McpThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_http_mcp_server(
    dispatcher: PixMobMcpDispatcher,
    host: str,
    port: int,
    bearer_token: str,
    rate_burst: float = 5.0,
    rate_per_sec: float = 1.5,
) -> ThreadingHTTPServer:
    limiter = TokenBucketLimiter(capacity=rate_burst, refill_per_sec=rate_per_sec)
    session_id = secrets.token_hex(12)
    expected_bytes = bearer_token.encode("utf-8")

    class McpHttpHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[MCP-HTTP] {self.address_string()} - {fmt % args}\n")

        def _write_json(self, status: int, body: Any, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Mcp-Session-Id", session_id)
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(raw)

        def _check_bearer_auth(self) -> bool:
            auth = self.headers.get("Authorization", "").strip()
            token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            if not token or not hmac.compare_digest(token.encode("utf-8"), expected_bytes):
                self._write_json(
                    401,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32001, "message": "Unauthorized: missing or invalid Bearer token"},
                    },
                    extra_headers={"WWW-Authenticate": 'Bearer realm="PixMob-MCP"'},
                )
                return False
            return True

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Mcp-Session-Id")
            self.end_headers()

        def do_GET(self) -> None:
            if self.path.startswith("/health"):
                self._write_json(200, {"ok": True, "server": SERVER_INFO["name"]})
                return
            if not self._check_bearer_auth():
                return
            self._write_json(200, {"ok": True, "transport": "streamable-http", "serverInfo": SERVER_INFO})

        def do_DELETE(self) -> None:
            if not self._check_bearer_auth():
                return
            self._write_json(200, {"ok": True, "terminated": True})

        def do_POST(self) -> None:
            if self.path.split("?", 1)[0] not in ("/mcp", "/"):
                self._write_json(404, {"error": "Not Found (use POST /mcp)"})
                return

            # 1. 先执行常量时间鉴权，防止未授权请求消耗合法用户的令牌桶配额!
            if not self._check_bearer_auth():
                return

            # 2. 令牌桶限流校验 (超速返回 HTTP 429)
            if not limiter.allow(1.0):
                self._write_json(
                    429,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32029, "message": "Too Many Requests: rate limit exceeded"},
                    },
                    extra_headers={"Retry-After": "1"},
                )
                return

            content_len = int(self.headers.get("Content-Length", "0") or 0)
            if content_len <= 0 or content_len > 32768:
                self._write_json(
                    400,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid body size"}},
                )
                return

            raw_body = self.rfile.read(content_len).decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_body)
            except json.JSONDecodeError as exc:
                self._write_json(
                    400,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                )
                return

            if isinstance(parsed, list):
                responses = [r for item in parsed if (r := dispatcher.handle_rpc_object(item)) is not None]
                if not responses:
                    self.send_response(202)
                    self.send_header("Mcp-Session-Id", session_id)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._write_json(200, responses)
            else:
                resp = dispatcher.handle_rpc_object(parsed)
                if resp is None:
                    self.send_response(202)
                    self.send_header("Mcp-Session-Id", session_id)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._write_json(200, resp)

    return _McpThreadingHTTPServer((host, port), McpHttpHandler)


def resolve_http_bearer_token(explicit_token: str, config_path: Path | str | None) -> str:
    if explicit_token.strip():
        return explicit_token.strip()
    if os.environ.get("PIXMOB_MCP_TOKEN", "").strip():
        return os.environ["PIXMOB_MCP_TOKEN"].strip()
    client = PixMobCloudClient.from_config(config_path)
    if client.hmac_secret:
        return client.hmac_secret
    generated = secrets.token_hex(16)
    sys.stderr.write(
        f"[MCP安全提示] 未检测到 ~/.pixmob_config.json 中的 hmac_secret，已自动生成本次会话随机 Bearer Token:\n"
        f"  Authorization: Bearer {generated}\n"
    )
    return generated


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="PixMob Wave2 Gen3 标准 MCP Server (stdio / Streamable HTTP)")
    p.add_argument("--http", action="store_true", help="以 Streamable HTTP 模式启动 (默认使用 stdio 模式)")
    p.add_argument("--host", default="127.0.0.1", help="HTTP 监听地址 (默认 127.0.0.1)")
    p.add_argument("--port", type=int, default=8766, help="HTTP 监听端口 (默认 8766)")
    p.add_argument("--token", default="", help="HTTP Bearer 鉴权密钥 (默认复用 PIXMOB_SECRET / ~/.pixmob_config.json)")
    p.add_argument("--rate-burst", type=float, default=5.0, help="HTTP 令牌桶突发容量 (默认 5)")
    p.add_argument("--rate-per-sec", type=float, default=1.5, help="HTTP 令牌桶每秒恢复速率 (默认 1.5)")
    p.add_argument("--channel", choices=["auto", "cloud", "local"], default="auto", help="底层发送通道策略")
    p.add_argument("--config", default="", help="可选指定配置文件路径 (默认 ~/.pixmob_config.json)")
    p.add_argument("--dry-run", action="store_true", help="演练模式：校验签名与参数但不实际外发网络请求")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    cfg_path = args.config if args.config else None
    dispatcher = PixMobMcpDispatcher(
        config_path=cfg_path,
        channel=args.channel,
        dry_run=args.dry_run,
    )

    if not args.http:
        return run_stdio_server(dispatcher)

    token = resolve_http_bearer_token(args.token, cfg_path)
    httpd = create_http_mcp_server(
        dispatcher=dispatcher,
        host=args.host,
        port=args.port,
        bearer_token=token,
        rate_burst=args.rate_burst,
        rate_per_sec=args.rate_per_sec,
    )
    sys.stderr.write(
        f"[PixMob MCP] Streamable HTTP Server 已启动: http://{args.host}:{args.port}/mcp\n"
        f"[PixMob MCP] Bearer 常量时间鉴权已开启 | 令牌桶限流 burst={args.rate_burst}, rate={args.rate_per_sec}/s\n"
    )
    sys.stderr.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
