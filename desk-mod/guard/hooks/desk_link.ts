// Identical in both sealed plugin roots; the suite checks the pair.
import type { EngineInterface, On } from 'claude-code'

export type Fields = Record<string, unknown>
export type DeskTool = 'mod_hello' | 'command_take' | 'command_step' | 'command_status' |
  'command_result' | 'command_check' | 'command_step_done'
export const unavailable = 'command not available'
// Identity distinguishes local transport loss from a channel's deliberate refusal.
export const noAnswer = Object.freeze({ ok: false, reason: unavailable })
export const working = 'Claude was working'
export const changed = 'session changed'
export const record = (value: unknown): value is Fields =>
  typeof value === 'object' && value !== null && !Array.isArray(value)
export const id32 = (value: unknown): value is string =>
  typeof value === 'string' && value.length === 32 && /^[a-f0-9]+$/.test(value)
export const sessionId = (value: unknown): value is string => typeof value === 'string' &&
  value.length === 36 && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(value)
export const errorClass = (error: unknown): string => {
  const name = error instanceof Error ? error.constructor.name : ''
  return /^[a-zA-Z_$][a-zA-Z0-9_$]{0,63}$/.test(name) ? name : 'Error'
}

// The engine's text field joins the MCP result's text blocks. Reject a deny,
// an error or an absent/malformed answer rather than looking for usable scraps.
async function call($: EngineInterface, tool: DeskTool, fields: Fields): Promise<Fields> {
  try {
    const answer = await $.tool.call({ ...fields, tool: `mcp__desk__${tool}` })
    if (answer.deny === undefined && !answer.isError && typeof answer.text === 'string' && answer.text.length <= 16384) {
      const obj: unknown = JSON.parse(answer.text)
      if (record(obj) && (obj.ok === true || (obj.ok === false && typeof obj.reason === 'string'))) return obj
    }
  } catch { /* An undiscovered or disconnected MCP tool isn't evidence. */ }
  return noAnswer
}

export function deskIO($: EngineInterface) {
  return {
    request: (tool: DeskTool, fields: Fields) => call($, tool, fields),
    after: (ms: number, fn: () => void) => $.clock.after(ms, fn),
    session: () => $.session.id(),
  }
}
export type DeskIO = ReturnType<typeof deskIO>

export class DeskLink {
  private key = ''
  private instance = ''
  constructor(private role: 'runner' | 'guard', private running: () => string,
              private retry: (io: DeskIO) => Promise<void>) {}

  async start(io: DeskIO) {
    if (this.instance) return
    this.instance = Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('')
    await this.beat(io)
  }

  private async beat(io: DeskIO) {
    try {
      const h = await io.request('mod_hello', { role: this.role, version: 1, instance: this.instance, running: this.running() })
      this.key = h.ok === true && typeof h.key === 'string' && h.key.length > 0 && h.key.length <= 256 ? h.key : ''
      if (this.key) await this.retry(io)
    } finally {
      io.after(this.key ? 2000 : 250, () => { void this.beat(io).catch(() => {}) })
    }
  }

  request(io: DeskIO, tool: Exclude<DeskTool, 'mod_hello'>, fields: Fields) {
    return this.key ? io.request(tool, { ...fields, key: this.key }) : Promise.resolve<Fields>(noAnswer)
  }
}

// Hold the exact payload until the original or a replacement channel receipts
// it. A heartbeat racing the first delivery must not replace a later receipt.
export class Report {
  constructor(private tool: 'command_step_done' | 'command_result', private fields: Fields) {}
  async send(io: DeskIO, link: DeskLink) {
    const a = await link.request(io, this.tool, this.fields)
    return a.ok === true && (a.receipt === 'ok-unknown' || (a.receipt === 'ok' && typeof a.status === 'string' && !!a.status))
  }
}

export class MainTurns {
  private open = new Set<string>()
  revision = 0
  get busy() { return this.open.size > 0 }
  start(id: string) { this.open.add(id); this.revision++ }
  end(id: string) { this.open.delete(id); this.revision++ }
}

export function commonHooks(on: On, turns: MainTurns) {
  on('turn.start', (_, e, next) => {
    if (e.agentId === undefined) turns.start(e.turnId)
    return next(e)
  }).catch((_, e, next) => next.called ? next(e) : { turnId: e.turnId })
  on('turn.complete', (_, e, next) => {
    if (e.agentId === undefined) turns.end(e.turnId)
    return next(e)
  }).catch((_, e, next) => next.called ? next(e) : { text: e.answer })
  on('tool.offer', (_, e, next) => /^mcp__desk__(mod_|command_)/.test(e.tool) ? { isOffered: false } : next(e))
    .catch((_, e, next) => next.called ? next(e) : { isOffered: false })
}
