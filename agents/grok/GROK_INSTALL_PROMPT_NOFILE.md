# 发给 Grok Bot 的一键安装提示词（免附件版）

把下面整段（四个反引号之间的全部内容）复制给 Grok，发之前替换 `<你的巴法云私钥UID>`、`<桌面控制台生成的32位HMAC密钥>`，Topic 不是 `pixmob002` 的也一并改掉。
内嵌脚本与仓库里的 [`pixmob_ctl.py`](pixmob_ctl.py) 完全一致；改了脚本后运行 `python agents/grok/build_grok_prompts.py` 重新生成。
已经装过、只想升级的，用 [`GROK_UPDATE_PROMPT.md`](GROK_UPDATE_PROMPT.md)，不用再发密钥。

````markdown
请在你的运行环境里为自己安装一个叫 `pixmob-wristband` 的技能，用来控制我手腕上的 PixMob LED 手环（ESP32 + CC1101，通过巴法云 + HMAC-SHA256 签名驱动）。只用 Python 标准库，不需要 pip。

### 第一步：写入配置
保存到 `~/.pixmob_config.json`，设置权限 600，之后不要在任何回复里回显其中的密钥：
```json
{
  "bemfa_uid": "<你的巴法云私钥UID>",
  "bemfa_topic": "pixmob002",
  "hmac_secret": "<桌面控制台生成的32位HMAC密钥>",
  "alert_quiet_hours": "23:00-08:00",
  "alert_utc_offset": 8
}
```

### 第二步：确定安装目录
如果存在 `~/.agents/skills`、`~/.claude/skills` 或当前工作区的 `skills/`，就用其中的 `pixmob-wristband/` 目录，否则创建 `~/pixmob-wristband/`。下文用 `<skill_dir>` 指代它的绝对路径。

### 第三步：原样写入 `<skill_dir>/pixmob_ctl.py`（一个字都不要改）
```python
#!/usr/bin/env python3
"""PixMob 手环：审批等待灯 + 实时提醒灯 + 任务完成灯（纯 Python 标准库，巴法云 HMAC-SHA256 签名）"""
import argparse, hashlib, hmac, json, os, ssl, subprocess, sys, time, urllib.request, uuid
from pathlib import Path

CFG = Path.home() / ".pixmob_config.json"
STATE = Path(os.environ.get("PIXMOB_STATE_DIR") or Path.home() / ".pixmob_state")
AP = STATE / "approval.json"
URL = "https://apis.bemfa.com/va/postJsonMsg"
REFRESH = 17.0          # 每 17 秒续发一次 20 秒的等待灯（固件单条上限 20 秒）
DEDUPE = 6 * 3600       # 同一 key 6 小时内只提醒一次
WAIT = "pulse:FFA200,20000,{}"
OUTCOME = {
    "approved": "pulse:00FF55,4000,750",
    "rejected": "strobe:FF0018,3500,160",
    "expired": "show:FFA200@400,000000@400,FFA200@400,000000@400,FFA200@400",
    "cancelled": "off",
}
ALERT = {
    "info": ("show:00C8FF@250,000000@250,00C8FF@250,000000@1250,00C8FF@250,000000@250,00C8FF@250", 2.75),
    "notable": ("showL:6000:FFB800@200,000000@200,FFB800@200,000000@200,FFB800@200,000000@1000", 6.0),
    "urgent": ("strobe:FF0018-DCE2F0,10000,120", 10.0),
    "done": ("show:B400FF@500,000000@250,B400FF@500,000000@250,B400FF@1000", 2.5),  # 任务完成：紫色慢闪三下
}


_CTX = None


def https_ctx():
    """证书校验照常开启；额外加载 certifi 和 macOS 系统根证书，避免 Mac 上 CERTIFICATE_VERIFY_FAILED。"""
    global _CTX
    if _CTX is None:
        ctx = ssl.create_default_context()
        try:
            import certifi
            ctx.load_verify_locations(cafile=certifi.where())
        except Exception:
            pass
        if sys.platform == "darwin":
            try:
                pem = subprocess.run(["/usr/bin/security", "find-certificate", "-a", "-p",
                                      "/System/Library/Keychains/SystemRootCertificates.keychain"],
                                     capture_output=True, text=True, timeout=10, check=True).stdout
                if "BEGIN CERTIFICATE" in pem:
                    ctx.load_verify_locations(cadata=pem)
            except Exception:
                pass
        _CTX = ctx
    return _CTX


def rj(p):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def wj(p, d):
    STATE.mkdir(parents=True, exist_ok=True)
    t = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    t.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    os.replace(t, p)


def cfg():
    c = rj(CFG)
    for env, key in (("BEMFA_UID", "bemfa_uid"), ("BEMFA_TOPIC", "bemfa_topic"), ("PIXMOB_SECRET", "hmac_secret")):
        if os.environ.get(env):
            c[key] = os.environ[env]
    return c


def send(cmd):
    """签名并推送；跨进程保证间隔 >= 0.6 秒（固件 500ms 冷却）且时间戳严格递增（固件防重放）。"""
    stamp = STATE / "last_send.json"
    last = rj(stamp)
    wait = float(last.get("ts", 0)) + 0.6 - time.time()
    if wait > 0:
        time.sleep(min(wait, 0.6))
    ts = max(int(time.time() * 1000), int(last.get("ms", 0)) + 1)
    wj(stamp, {"ts": time.time(), "ms": ts})
    c = cfg()
    body = f"v1|{ts}|{cmd}"
    sig = hmac.new(c["hmac_secret"].encode(), body.encode(), hashlib.sha256).hexdigest()[:16]
    if os.environ.get("PIXMOB_DRY_RUN") == "1":
        return {"ok": True, "dry_run": True, "cmd": cmd}
    data = json.dumps({"uid": c["bemfa_uid"], "topic": c["bemfa_topic"], "type": 3, "msg": f"{body}|{sig}"}).encode()
    req = urllib.request.Request(URL, data=data, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
    with urllib.request.urlopen(req, timeout=6, context=https_ctx()) as r:
        res = json.loads(r.read().decode("utf-8"))
    if res.get("code") != 0:
        raise RuntimeError(f"巴法云返回错误: {res}")
    return {"ok": True, "cmd": cmd, "online_subscribers": res.get("data", 0)}


def log(hid, msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{hid}] {msg}", flush=True)


# ---------------- 审批等待灯 ----------------

def approval_start(reason, ttl):
    ttl = max(30, min(1800, ttl))
    esc = 120 if 120 < ttl else ttl // 2
    hid = uuid.uuid4().hex[:12]
    st = {"id": hid, "status": "waiting", "reason": reason, "started_at": time.time(),
          "ttl_s": ttl, "escalate_after_s": esc, "resume_at": 0}
    wj(AP, st)  # 先写状态：旧的续灯进程看到 id 变化会自行退出
    try:
        first = send(WAIT.format(950))
    except Exception:
        st["status"] = "failed"
        wj(AP, st)
        raise
    kw = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    with open(STATE / "approval_runner.log", "a", encoding="utf-8") as fp:
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "_run", hid],
                             stdin=subprocess.DEVNULL, stdout=fp, stderr=fp, **kw)
    return {"ok": True, "hold_id": hid, "ttl_s": ttl, "escalate_after_s": esc, "runner_pid": p.pid, "first_send": first}


def approval_run(hid):
    st = rj(AP)
    if st.get("id") != hid or st.get("status") != "waiting":
        return
    start, nxt, esc_done, seen = st["started_at"], st["started_at"] + REFRESH, False, 0.0
    log(hid, f"开始续灯 ttl={st['ttl_s']}s")
    while True:
        cur = rj(AP)
        if not cur:  # 文件正被替换，下一轮再读
            time.sleep(0.25)
            continue
        if cur.get("id") != hid or cur.get("status") != "waiting":
            log(hid, f"续灯结束: {cur.get('status')}")
            return
        now = time.time()
        el = now - start
        if el >= st["ttl_s"]:
            cur.update(status="expired", resolved_at=now)
            wj(AP, cur)
            send(OUTCOME["expired"])
            log(hid, "续灯结束: expired")
            return
        escalated = el >= st["escalate_after_s"]
        if escalated and not esc_done:
            esc_done, nxt = True, min(nxt, now)
            log(hid, "无人答复，切换为急促呼吸")
        pause = float(cur.get("resume_at") or 0)
        if pause != seen:
            seen = pause
            if pause > now:
                nxt = pause  # 提醒灯播完立即补回等待灯
        if now >= seen and now >= nxt:
            try:
                send(WAIT.format(450 if escalated else 950))
                nxt = now + REFRESH
            except Exception as e:
                log(hid, f"续发失败: {e}，3 秒后重试")
                nxt = now + 3
        time.sleep(0.25)


def mark(status):
    st = rj(AP)
    had = st.get("status") == "waiting"
    if had:
        st.update(status=status, resolved_at=time.time())
        wj(AP, st)
        time.sleep(0.4)  # 让续灯进程先退出，避免结果灯之后又续一次琥珀
    return had, st.get("reason", "")


def approval_status():
    st = rj(AP) or {"status": "idle"}
    if st.get("status") == "waiting":
        st["waiting_seconds"] = int(time.time() - st["started_at"])
        st["note"] = "status 只读状态文件；续灯进程是否还活着请看 approval_runner.log 末尾"
    return st


# ---------------- 实时提醒灯 ----------------

def in_quiet(c):
    spec = str(c.get("alert_quiet_hours") or "")
    try:
        a, b = spec.replace(" ", "").split("-")
        s = int(a.split(":")[0]) * 60 + int(a.split(":")[1])
        e = int(b.split(":")[0]) * 60 + int(b.split(":")[1])
    except Exception:
        return False
    off = c.get("alert_utc_offset")
    t = time.localtime() if off in (None, "") else time.gmtime(time.time() + float(off) * 3600)
    m = t.tm_hour * 60 + t.tm_min
    if s == e:
        return False
    return s <= m < e if s < e else (m >= s or m < e)


def alert(level, key, summary, force):
    c, path = cfg(), STATE / "alerts.json"
    seen = rj(path)
    if not force:
        if level != "urgent" and in_quiet(c):
            return {"ok": True, "sent": False, "skipped": f"免打扰时段 {c.get('alert_quiet_hours')}"}
        if key and time.time() - float(seen.get(key, 0)) < DEDUPE:
            return {"ok": True, "sent": False, "skipped": f"key={key} 6 小时内已提醒过"}
    payload, dur = ALERT[level]
    res = send(payload)
    if key:
        now = time.time()
        seen = {k: v for k, v in seen.items() if now - float(v) < 7 * 86400}
        seen[key] = now
        wj(path, seen)
    st = rj(AP)
    if st.get("status") == "waiting":
        st["resume_at"] = time.time() + dur + 0.3
        wj(AP, st)
    return {**res, "sent": True, "level": level, "key": key, "summary": summary}


# ---------------- CLI ----------------

def main():
    p = argparse.ArgumentParser(description="PixMob 手环：审批等待灯 + 实时提醒灯 + 任务完成灯")
    sub = p.add_subparsers(dest="cmd", required=True)
    ap = sub.add_parser("approval").add_subparsers(dest="act", required=True)
    s = ap.add_parser("start")
    s.add_argument("--reason", default="")
    s.add_argument("--ttl", type=int, default=600)
    ap.add_parser("resolve").add_argument("outcome", choices=["approved", "rejected", "cancelled"])
    ap.add_parser("status")
    a = sub.add_parser("alert")
    a.add_argument("level", choices=list(ALERT))
    a.add_argument("--key", default="")
    a.add_argument("--summary", default="")
    a.add_argument("--force", action="store_true")
    d = sub.add_parser("done")  # 任务完成灯，等同 alert done
    d.add_argument("--summary", default="")
    d.add_argument("--key", default="")
    d.add_argument("--force", action="store_true")
    for name in ("test", "wake", "off", "sleep"):
        sub.add_parser(name)
    sub.add_parser("_run").add_argument("hid")
    args = p.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)

    try:
        if args.cmd == "_run":
            return approval_run(args.hid)
        if args.cmd == "approval":
            if args.act == "start":
                res = approval_start(args.reason, args.ttl)
            elif args.act == "resolve":
                had, reason = mark(args.outcome)
                res = {**send(OUTCOME[args.outcome]), "outcome": args.outcome, "had_pending_request": had, "reason": reason}
            else:
                res = approval_status()
        elif args.cmd == "alert":
            res = alert(args.level, args.key, args.summary, args.force)
        elif args.cmd == "done":
            res = alert("done", args.key, args.summary, args.force)
        elif args.cmd == "test":
            res = send("pulse:00F0D8,3000,900")
        elif args.cmd == "wake":  # 休眠手环需约 35 秒唤醒流，单条上限 20 秒，所以连发两条
            r1 = send("wake:18000")
            time.sleep(18.2)
            res = {"ok": True, "results": [r1, send("wake:18000")]}
        else:  # off / sleep：同时撤销等待灯
            had, _ = mark("cancelled")
            res = {**send(args.cmd), "cancelled_pending_approval": had}
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

### 第四步：写入 `<skill_dir>/SKILL.md`（把 `<skill_dir>` 替换成实际绝对路径）
```markdown
---
name: pixmob-wristband
description: Use the user's physical PixMob LED wristband as a glanceable signal. (1) Before asking the human to approve a risky action, turn on an amber light that stays on until they answer, then show the result. (2) When a monitored real-time event happens (mention, topic update, score change, service alert), flash a graded alert de-duplicated by event key. (3) When you finish a long-running task (about a minute or more of work) or the user asked to be told when it is done, flash the purple done light before your final reply.
---
# PixMob 手环：审批等待灯 + 实时提醒灯 + 任务完成灯

手环看不到文字，只能靠颜色和节奏区分含义，只使用下面的固定灯语。命令：`python3 <skill_dir>/pixmob_ctl.py ...`

## 审批等待灯
| 状态 | 灯语 |
| --- | --- |
| 等待答复 | 琥珀缓慢呼吸，一直亮到 resolve |
| 2 分钟没人理 | 琥珀急促呼吸 |
| 超时（默认 10 分钟） | 琥珀三连闪后熄灭 |
| 已批准 / 已拒绝 | 翠绿呼吸 4 秒 / 猩红急闪 3.5 秒 |

1. 遇到生产部署、删除数据、对外发消息、花钱等需要人确认的操作，先亮灯再提问：`approval start --reason "<一句话>" --ttl 600`
2. 在对话里列清楚待批准的操作，告诉用户手环已亮黄灯。
3. 收到答复后必须立刻调用 `approval resolve approved|rejected|cancelled`（cancelled = 你自己决定不做了），否则黄灯会一直亮到超时。
4. 不确定有没有遗留的等待灯：`approval status`。

## 实时提醒灯
| 级别 | 灯语 | 用途 |
| --- | --- | --- |
| info | 冰蓝双闪两组，约 3 秒 | 一般动态 |
| notable | 金色三连闪，6 秒 | 值得尽快看一眼 |
| urgent | 红白爆闪，10 秒，无视免打扰 | 必须立刻处理 |

`alert <level> --key "<事件唯一ID>" --summary "<一句话>"`
1. 每次都传 `--key`（帖子 ID、比赛+比分、告警 ID），同一 key 6 小时内只闪一次。
2. 返回 `"sent": false` 是因去重或免打扰被跳过，属正常结果，不要用 `--force` 重试；只有用户明确要求时才用 `--force`。
3. 拿不准就用 info；urgent 只给真正需要用户放下手头事情的情况。
4. 没有新事件就什么都不发。提醒灯会暂时盖住审批黄灯，播完自动补回。

## 任务完成灯
紫色慢闪三下（最后一下长，约 2.5 秒）= 你交代的耗时任务做完了。

`done --summary "<一句话说明做完了什么>"`
1. 只在两种情况发：这个任务你连续干了大约 1 分钟以上（跑了命令、查了大量资料、改了多个文件等）；或者用户说过「做完提醒我」「完成后闪一下」。普通问答、几秒钟就能答完的消息不要发。
2. 在最终回复之前发，发完再给出结果。
3. 没做完不要发：卡住了、失败了、在等用户批准或补充信息时都不算完成（等批准用审批灯）。
4. 返回 `"sent": false` 是因为处于免打扰时段，属正常结果，不要重试。
5. 定时任务每轮检查完不要发完成灯；有值得提醒的事才用 `alert`。

## 维护
- `test`：赛博青呼吸 3 秒，验收链路
- `wake`：唤醒休眠的手环（约 36 秒，期间不要发别的灯）
- `off`：立即关灯并撤销等待灯；`sleep`：关灯并让手环休眠省电

## 安全
- 不要在回复里输出 `~/.pixmob_config.json` 的内容。
- 脚本已自动保证两次指令间隔 ≥ 0.6 秒；单条特效最长 20 秒是固件硬限制。
```

### 第五步：验收
依次运行并把每一步的 `ok` / `status` 结果告诉我：
1. `python3 <skill_dir>/pixmob_ctl.py test`
2. `python3 <skill_dir>/pixmob_ctl.py approval start --reason "安装验收" --ttl 60`
3. 等 25 秒，运行 `python3 <skill_dir>/pixmob_ctl.py approval status`，并查看 `~/.pixmob_state/approval_runner.log` 末尾：状态应为 `waiting`，日志里不应出现"续灯结束"
4. `python3 <skill_dir>/pixmob_ctl.py approval resolve approved`
5. 等 5 秒，运行 `python3 <skill_dir>/pixmob_ctl.py done --summary "安装验收"`：手环应紫色慢闪三下

如果第 3 步发现续灯进程已经不在了（日志停在"开始续灯"之后又没有后续，或进程已退出），请明确告诉我"本环境不支持持续亮灯，审批灯每次只能亮约 20 秒"，以后提问时也照实说明。

### 之后的约定
- 任何需要我批准的操作：先 `approval start`，再提问；收到我的答复后立刻 `approval resolve`。
- 我让你盯着某个话题或账号时，按 SKILL.md 的分级规则用 `alert` 提醒我，每次都带 `--key`。
- 耗时大约 1 分钟以上的任务（或者我说了「做完提醒我」）做完时，在最终回复前运行 `done --summary "<一句话>"`；普通问答不要发。
````
