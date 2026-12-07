import type { EngineInterface } from 'claude-code'
import { letters, notListed, readSelection, type Parsed } from './command_rule'
import { deskIO, record, type Fields } from './desk_link'

export type Step = {command: string, args: string}
export type Decline = {outcome: 'declined', reason: string, diagnostic?: string}
export const decline = (reason: string): Decline => ({ outcome: 'declined', reason })

export function runnerIO($: EngineInterface) {
  return { ...deskIO($),
    home: () => $.env.get('HOME'),
    resolve: (argv: string[]) => $.process.run(argv, {timeoutMs: 5000}),
    list: () => $.command.list(), run: (step: Step) => $.command.run(step),
  }
}
export type RunnerIO = ReturnType<typeof runnerIO>
export async function expand(io: RunnerIO, {name, arg}: Parsed): Promise<Step[] | Decline> {
  if (name === 'status') return decline(notListed)
  if (name === 'e') return [{ command: 'effort', args: letters.get(arg)! }]
  if (name !== 'm') return [{ command: name, args: arg }]
  const failure = decline(`can't resolve ${arg}`)
  try {
    const home = await io.home()
    if (!home?.startsWith('/')) return failure
    const script = `${home.replace(/\/+$/, '')}/config/shared/model-selection/resolve.py`
    const argv = ['/usr/bin/python3', '-I', '-B', script, 'claude', arg]
    if (arg.length === 1) argv.push('--model-only')
    const r = await io.resolve(argv)
    const diagnostic = firstLine(r.stderr)
    if (diagnostic) failure.diagnostic = diagnostic
    const pick = r.exitCode === 0 && !r.isStdoutTruncated && readSelection(arg, r.stdout)
    if (!pick || (arg.length === 2 && pick.effort !== letters.get(arg.charAt(1)))) return failure
    return [{command: 'model', args: pick.model}, ...(pick.effort ? [{command: 'effort', args: pick.effort}] : [])]
  } catch { return failure }
}

export function stepStatus(a: Fields, steps: Step[], i: number, beforeRun: boolean, elapsedMs = 0) {
  if (a.ok !== true || !Array.isArray(a.steps) || a.steps.length !== i + 1 || a.fence !== 'busy') return null
  const age = a.guard_heartbeat_age_ms
  if (typeof a.safe !== 'boolean' || (age !== null && (typeof age !== 'number' || !Number.isSafeInteger(age) || age < 0))) return null
  // The stamp was already this old somewhere within our status round trip.
  if (beforeRun && (!a.safe || age === null || age + elapsedMs >= 3000)) return null
  for (let n = 0; n <= i; n++) {
    const s = a.steps[n]
    if (!record(s) || s.index !== n || s.command !== steps[n]!.command || s.args !== steps[n]!.args ||
        !Number.isSafeInteger(s.declared_at_ms) || (n < i && s.status !== 'finished')) return null
  }
  return a.steps[i].status
}

// Count UTF-8 bytes rather than JS code units. A lone surrogate cannot be
// represented in the channel's UTF-8 frame; omit it rather than split a pair.
export function appendText(texts: Record<string, string>, i: number, text: unknown) {
  if (typeof text !== 'string' || !text) return
  const enc = new TextEncoder()
  let room = 1024 - Object.values(texts).reduce((n, s) => n + enc.encode(s).length, 0), result = ''
  for (const ch of text) {
    if (ch.length === 1 && /[\ud800-\udfff]/.test(ch)) continue
    room -= enc.encode(ch).length
    if (room < 0) break
    result += ch
  }
  if (result) texts[i] = result
}

function firstLine(stderr: string) {
  let out = '', count = 0
  for (const ch of stderr) {
    const code = ch.codePointAt(0)!
    if ([10, 11, 12, 13, 28, 29, 30, 133, 8232, 8233].includes(code) || count++ === 200) break
    if (code < 0xd800 || code > 0xdfff) out += ch
  }
  return out
}
