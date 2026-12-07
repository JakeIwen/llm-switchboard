import type { Args, CommandRunInput, EngineInterface, Next } from 'claude-code'
import { changed, deskIO, type DeskIO, DeskLink, errorClass, id32, MainTurns, Report, sessionId, unavailable, working, type Fields } from './desk_link'

type Checked = {ticket: string, index: number, expected_session: string, declared_at_ms: number, model_switch: 'allowed' | 'terminal'}
type Held = {check: Checked, report?: Report}
function checked(a: Fields): a is Fields & Checked {
  return a.ok === true && id32(a.ticket) && (a.index === 0 || a.index === 1) && sessionId(a.expected_session) &&
    Number.isSafeInteger(a.declared_at_ms) && (a.model_switch === 'allowed' || a.model_switch === 'terminal')
}
export function guardIO($: EngineInterface) {
  return {...deskIO($),
    delaySetting: () => $.env.get('LLM_SWITCHBOARD_DESK_GUARD_SWITCH_DELAY_MS'),
    wait: (signal: AbortSignal) => $.clock.sleep(3000, {signal}),
  }
}
type GuardIO = ReturnType<typeof guardIO>
export function executionRefusal(busy: boolean, declared: number, now: number) {
  if (busy) return working
  const elapsed = now - declared
  if (elapsed < 0 || elapsed > 2000) return 'command execution outside timing window'
}
export class Guard {
  readonly turns = new MainTurns()
  private held?: Held
  private checking = false
  private allow?: {model: string, session: string, used: boolean}
  private delay = false
  readonly link = new DeskLink('guard', () => this.held?.check.ticket ?? '', io => this.retry(io))
  async start(io: GuardIO) {
    this.delay = await io.delaySetting().catch(() => undefined) === '3000'
    await this.link.start(io)
  }
  private async retry(io: DeskIO) {
    const h = this.held
    if (h?.report && await h.report.send(io, this.link) && this.held === h) this.held = undefined
  }
  private async settle(io: GuardIO, h: Held, fields: Fields) {
    h.report = new Report('command_step_done', {ticket: h.check.ticket, index: h.check.index, ...fields})
    await this.retry(io)
  }
  async run(io: GuardIO, e: CommandRunInput, next: Next<'command.run'>) {
    if (e.origin.kind !== 'plugin' || e.origin.name !== 'desk-commands-runner') return next(e)
    if (this.checking) return {}
    this.checking = true
    let h: Held
    try {
      // A lost receipt can already be recorded remotely; resend exactly that
      // report before considering the next declaration, never re-run its step.
      if (this.held?.report) await this.retry(io)
      if (this.held) return {}
      const check = await this.link.request(io, 'command_check', {command: e.command, args: e.args})
      if (!checked(check)) return {}
      h = this.held = {check}
    } finally { this.checking = false }
    const {expected_session, declared_at_ms, model_switch} = h.check
    let reason: string | undefined
    try {
      if (await io.session() !== expected_session) reason = changed
      if (!reason) reason = executionRefusal(this.turns.busy, declared_at_ms, Date.now())
    } catch { reason = unavailable }
    if (reason || next.signal.aborted) {
      await this.settle(io, h, { outcome: 'declined', reason: reason || unavailable })
      return {}
    }
    if (e.command === 'model' && model_switch === 'allowed') this.allow = {model: e.args, session: expected_session, used: false}
    let result
    try { result = await next(e) }
    catch (err) {
      this.allow = undefined
      await this.settle(io, h, {outcome: 'failed', reason: errorClass(err)})
      return {}
    } finally { this.allow = undefined }
    const after = await io.session().catch(() => '')
    await this.settle(io, h, {outcome: 'finished', session_after: sessionId(after) ? after : ''})
    return result
  }
  async switch(io: GuardIO, e: Args<'classic.PreModelSwitch'>, next: Next<'classic.PreModelSwitch'>) {
    const a = this.allow
    if (!a || a.used || e.source !== 'command' || e.requested_model !== a.model || e.session_id !== a.session) return next(e)
    a.used = true
    if (this.delay) await io.wait(next.signal)
    return this.allow === a && !next.signal.aborted ? { permissionDecision: 'allow' as const } : {}
  }
}
