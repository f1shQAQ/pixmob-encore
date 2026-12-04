// DeepSeek Harness (dsh) 插件：人类审批工具调用时点亮 PixMob 手环琥珀灯，答复后显示结果。
//
// 挂在官方的 `approval/request` waterfall 事件上：只旁观、不做决定——
// 先通知手环开始等待，然后调用 next() 把请求原样交给后面的人类审批界面，拿到结果后再通知手环。
// 结果映射：allowed-once → 批准(绿)，rejected → 拒绝(红)，cancelled / unavailable → 撤销(熄灭)。
// 自动审批 (auto reviewer) 在 1 秒内给出结果时不会亮灯，由 pixmob_hook.py 的 grace 机制过滤。

import { spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'

export const name = 'pixmob-approval'

function notify(config, message) {
  const script = config?.hookScript
  if (!script) return
  try {
    const child = spawn(config.python || 'python', [script, 'generic'], {
      stdio: ['pipe', 'ignore', 'ignore'],
      windowsHide: true,
    })
    child.on('error', () => {})
    child.stdin.on('error', () => {})
    child.stdin.end(JSON.stringify(message))
    child.unref()
  } catch {
    // 手环只是提示，任何失败都不能影响 agent 的审批流程
  }
}

export function apply(ctx, config = {}) {
  ctx.on(
    'approval/request',
    async function (req, next) {
      const agent = req?.agent ?? this
      const session = String(agent?.id ?? agent?.sessionId ?? agent?.name ?? 'dsh')
      const slot = String(req?.callId ?? randomUUID())
      notify(config, {
        op: 'start',
        agent: 'dsh',
        session,
        slot,
        tool: String(req?.toolName ?? ''),
        reason: String(req?.reason ?? req?.toolName ?? 'DeepSeek Harness 审批'),
      })
      let outcome = 'cancelled'
      try {
        outcome = await next()
        return outcome
      } finally {
        notify(config, { op: 'resolve', agent: 'dsh', session, slot, outcome: String(outcome) })
      }
    },
    // 必须排在人类审批界面之前，否则界面直接给出答复、不会调用到这里
    { prepend: true },
  )
}
