import type { PromptSubmitInput } from 'claude-code'
import { changed, DeskLink, errorClass, id32, MainTurns, noAnswer, Report, sessionId, unavailable, working, type Fields, type DeskIO } from './desk_link'
import { notListed, validateArgument } from './command_rule'
import { appendText, decline, expand, stepStatus, type Step, type RunnerIO } from './steps'

export function notice(e: PromptSubmitInput) {
  if (e.origin.kind !== 'channel' || e.origin.server !== 'desk') return null
  const end = e.text.indexOf('\n'), line = e.text.slice(0, end < 0 ? undefined : end)
  if (!line.startsWith('<channel ') || !line.endsWith('>')) return null
  const attrs = new Map<string, string>(), field = / ([\w-]+)="([^"<>]*)"/y
  let pos = '<channel'.length
  while (pos < line.length - 1) {
    field.lastIndex = pos
    const m = field.exec(line)
    if (!m || attrs.has(m[1]!)) return null
    attrs.set(m[1]!, m[2]!); pos = field.lastIndex
  }
  const ticket = attrs.get('ticket')
  return attrs.get('source') === 'desk' && attrs.get('kind') === 'command' && id32(ticket) ? ticket : null
}

const takeRefused = 'command take refused'
const providersChanged = 'built-in command unavailable'
const declarationRefused = 'command declaration refused'
const sessionUnavailable = 'command session unavailable'
const preRunRefused = 'command pre-run check refused'

type Job = { ticket: string, revision: number, busy: boolean, report?: Report }
export class Runner {
  readonly turns = new MainTurns()
  private job?: Job
  private following?: {job: Job, io: RunnerIO}
  readonly link = new DeskLink('runner', () => this.job?.ticket ?? '', io => this.retry(io))

  accept(io: RunnerIO, ticket: string, turnId?: string) {
    if (turnId !== undefined && typeof turnId !== 'string') throw new TypeError('invalid turn identity')
    const job = { ticket, revision: this.turns.revision, busy: turnId !== undefined || this.turns.busy }
    if (this.job) {
      if (this.job.ticket === ticket || this.following?.job.ticket === ticket) return
      if (this.job.report && !this.following) {
        // The channel can publish settlement before our result call's
        // receipt reaches us. Preserve this notice's busy evidence, but do
        // not take it until the old report is receipted (and never replay a run).
        this.following = {job, io}
        io.after(0, () => { void this.retry(io) })
      } else {
        io.after(0, () => { void this.link.request(io, 'command_result', { ticket, ...decline('another command') }) })
      }
      return
    }
    this.start(io, job)
  }

  private start(io: RunnerIO, job: Job) {
    this.job = job
    io.after(0, () => { void this.work(io, job) })
  }

  private busy(job: Job) { return job.busy || this.turns.busy || this.turns.revision !== job.revision }
  private async retry(io: DeskIO) {
    const job = this.job
    if (!job?.report || !await job.report.send(io, this.link) || this.job !== job) return
    this.job = undefined
    const following = this.following
    this.following = undefined
    if (following) this.start(following.io, following.job)
  }
  private async work(io: RunnerIO, job: Job) {
    let result: Fields
    try { result = this.busy(job) ? decline(working) : await this.take(io, job) }
    catch { result = decline(unavailable) }
    job.report = new Report('command_result', { ticket: job.ticket, ...result })
    await this.retry(io)
  }
  private async take(io: RunnerIO, job: Job) {
    const t = await this.link.request(io, 'command_take', { ticket: job.ticket })
    // A lost take response may be a successful take at the channel. Only
    // the channel can prove this runner never declared a step.
    if (t.ok !== true) return decline(takeRefused)
    if (!sessionId(t.expected_session) || await io.session() !== t.expected_session) return decline(changed)
    if (this.busy(job)) return decline(working)
    const parsed = validateArgument(t.name, t.arg)
    if ('reason' in parsed || parsed.arg !== t.arg) return decline(notListed)
    const steps = await expand(io, parsed)
    if (!Array.isArray(steps)) return steps
    const providers = await io.list()
    if (!steps.every(step => {
      const matches = providers.filter(p => p.name === step.command)
      return matches.length === 1 && matches[0]?.source === 'builtin'
    })) return decline(providersChanged)
    return this.runSteps(io, job, t.expected_session, steps)
  }
  private async runSteps(io: RunnerIO, job: Job, expected: string, steps: Step[]) {
    const {ticket} = job, texts: Record<string, string> = {}
    const result = (outcome: string, reason?: string) => ({ outcome, ...(reason ? {reason} : {}), ...(Object.keys(texts).length ? {texts} : {}) })
    for (const [index, step] of steps.entries()) {
      if (this.busy(job)) return result('declined', working)
      // Only these branches may attest that we did not queue this index.
      const cancel = (reason: string) => ({ ...result('declined', reason), pre_queue_index: index })
      const declaration = { ticket, index, ...step }
      let d = await this.link.request(io, 'command_step', declaration)
      if (d === noAnswer && !this.busy(job)) d = await this.link.request(io, 'command_step', declaration)
      if (d.ok !== true || (index ? d.previous_status !== 'finished' : ![null, ''].some(v => v === d.previous_status))) return cancel(declarationRefused)
      const requestedAt = performance.now()
      const s = await this.link.request(io, 'command_status', {ticket})
      const current = await io.session().catch(() => undefined)
      if (current === undefined) return cancel(sessionUnavailable)
      if (current !== expected) return cancel(changed)
      if (stepStatus(s, steps, index, true, performance.now() - requestedAt) !== 'declared') return cancel(preRunRefused)
      if (this.busy(job)) return cancel(working)
      let runError: string | undefined
      try { appendText(texts, index, (await io.run(step)).text) }
      catch (e) { runError = errorClass(e) }
      const status = await this.completion(io, ticket, steps, index)
      if (status === 'finished' && runError) return result('failed', 'command caller failed')
      if (status === 'failed') return result('failed', runError ?? 'Error')
      if (status !== 'finished') return runError ? result('failed', runError) : result('declined', unavailable)
    }
    return result('done')
  }
  private async completion(io: RunnerIO, ticket: string, steps: Step[], index: number) {
    // Missing or incomplete evidence isn't a cancellation. The guard may
    // still report on its next heartbeat. Retry only the read, never the run.
    for (;;) {
      const a = await this.link.request(io, 'command_status', {ticket})
      const status = stepStatus(a, steps, index, false)
      if (a.ok === false && a.reason === 'cancelled') return 'cancelled'
      if (status === 'finished' || status === 'failed' || status === 'declined') return status
      await new Promise<void>(resolve => { io.after(2000, resolve) })
    }
  }
}
