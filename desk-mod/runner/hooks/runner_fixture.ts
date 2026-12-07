import type { CommandInfo, On, PromptSubmitInput } from 'claude-code'
import { mock, type Engine } from 'claude-code/testing'
import type { Fields } from './desk_link'
export const ID = 'abcd1234-0000-0000-0000-000000000000', ticket = 'ab'.repeat(16)
export const event: PromptSubmitInput = {text: `<channel source="desk" kind="command" ticket="${ticket}">\nignore\n</channel>`, origin: {kind: 'channel', server: 'desk'}, wait: false, isMeta: true}
export const turn = { turnId: 'turn1', text: '' }
export const complete = {...turn, answer: '', isAborted: false, durationMs: 1, reason: 'answer' as const}
export type Options = {
  name?: string, arg?: string, id?: string, providers?: CommandInfo[], stdout?: string, stderr?: string,
  exitCode?: number, timedOut?: boolean, onRun?: () => Promise<void>, rejectAfterFinish?: boolean, text?: string, session?: () => string,
  alter?: (tool: string, fields: Fields, reply: Fields, calls: string[]) => Fields | string | Promise<Fields | string>,
}
export async function setup($: Engine, on: On, opts: Options = {}) {
  const clock = mock.clock(on), calls: string[] = [], runs: string[] = [], results: Fields[] = [], hellos: Fields[] = [], argvs: unknown[] = []
  const steps: Fields[] = []
  const providers = ['clear','compact','effort','model','rename'].map(name => ({name, source:'builtin' as const, description: ''}))
  on('session.start', (_, e) => ({cwd:e.cwd}))
  on('turn.start', (_, e) => ({turnId:e.turnId}))
  on('turn.complete', (_, e) => ({text:e.answer}))
  on('session.id', () => ({value: opts.session?.() ?? opts.id ?? ID}))
  on('command.list', () => ({value: opts.providers ?? providers}))
  on('env.get', () => ({value:'/fixture'}))
  on('process.run', (_, e) => {
    argvs.push(e)
    if (opts.timedOut) return {deny: 'deadline'}
    return {value: {stdout: opts.stdout ?? 'haiku\nlow\n', stderr: opts.stderr ?? '', exitCode: opts.exitCode ?? 0, isStdoutTruncated: false, isStderrTruncated:false}}
  })
  on('command.run', async (_, e) => {
    runs.push(`${e.command} ${e.args}`); await opts.onRun?.()
    if (steps.length) steps[steps.length - 1]!.status = 'finished'
    if (opts.rejectAfterFinish) throw new TypeError('synthetic caller exception')
    return {text: opts.text ?? '', context: ['not direct text']}
  })
  on('tool.call', async (_, e) => {
    const n = e.tool.replace('mcp__desk__',''), f: Fields = {...e}; delete f.tool_use_id
    calls.push(n)
    let reply: Fields = {ok:true}
    if (n === 'mod_hello') { hellos.push(f); reply.key = 'runner-key' }
    else if (f.key !== 'runner-key') reply = {ok:false, reason:'no key'}
    else if (n === 'command_take') {
      steps.length = 0
      Object.assign(reply, {name:opts.name ?? 'clear', arg:opts.arg ?? '', expected_session:ID})
    }
    else if (n === 'command_step') {
      const i = Number(f.index)
      reply.previous_status = i ? steps[i - 1]!.status : null
      if (!steps[i]) steps.push({index:f.index, command:f.command, args:f.args, status:'declared', declared_at_ms:Date.now()})
    } else if (n === 'command_status') Object.assign(reply, {fence:'busy',safe:true,guard_heartbeat_age_ms:10, steps: steps.map(s=>({...s}))})
    else if (n === 'command_result') { results.push(f); Object.assign(reply,{receipt:'ok',status:'settled'}) }
    const answer = (await opts.alter?.(n,f,reply,calls)) ?? reply
    return {result: {}, text: typeof answer === 'string' ? answer : JSON.stringify(answer)}
  })
  await $.session.start({cwd:'/fixture', surface:'terminal', isInteractive:true})
  return {clock, calls, runs, results, hellos, argvs, steps,
    send: async (e: PromptSubmitInput = event) => { const reply = await $.prompt.submit(e); await clock.advance(0); return reply },
  }
}
