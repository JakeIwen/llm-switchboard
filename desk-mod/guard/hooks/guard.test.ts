import { expect, mock, test, type Engine } from 'claude-code/testing'
import type { On } from 'claude-code'
import type { Fields } from './desk_link'
import { executionRefusal } from './guard'

const ID = '11111111-2222-3333-4444-555555555555', NEXT = 'abcd1234-2222-3333-4444-555555555555', ticket = 'cd'.repeat(16)
const runner = {kind:'plugin', name:'desk-commands-runner'} as const
const run = {command:'model', args:'haiku', origin:runner, presentation:{isFullscreen:false,columns:80}}
const switchEvent = {source:'command' as const, session_id: ID, requested_model:'haiku', from_model:'sonnet',to_model:'haiku',
  context_tokens:1,prompt_cache_warm:true,cache_ttl:'5m' as const,estimated_cache_write_usd:0,pricing:'catalog' as const}
const turn = {turnId:'work',text:''}
type Options = {session?:string, age?:number, model_switch?:string, refuse?:string, missing?:boolean, delay?:boolean,
  next?:()=>Promise<void>, receipt?:()=>Fields}
async function setup($: Engine, on: On, opts: Options = {}) {
  const clock = mock.clock(on), hits: string[] = [], reports: Fields[] = [], hellos: Fields[] = [], checks: Fields[] = []
  on('env.get', () => ({value: opts.delay ? '3000' : undefined}))
  on('session.start', (_,e) => ({cwd:e.cwd})); on('session.id', () => ({value: opts.session ?? ID}))
  on('turn.start', (_, e) => ({turnId:e.turnId})); on('turn.complete', (_,e) => ({text:e.answer}))
  on('command.run', async (_,e) => {hits.push(e.command); await opts.next?.(); return {text:'engine result'}})
  on('classic.PreModelSwitch', () => ({}))
  on('tool.call', (_, e) => {
    const f: Fields = {...e}; delete f.tool_use_id
    let a: Fields = {ok:false,reason:'no declared step'}
    if (e.tool === 'mcp__desk__mod_hello') { hellos.push(f); a = opts.missing ? {ok:false,reason:'instance busy'} : {ok:true,key:'guard-key'} }
    else if (e.tool === 'mcp__desk__command_check' && f.key === 'guard-key') {
      checks.push(f)
      a = opts.refuse ? {ok:false,reason:opts.refuse} : {ok:true, ticket,index:0,expected_session:ID, model_switch:opts.model_switch ?? 'allowed', declared_at_ms:Date.now() - (opts.age ?? 500)}
    } else if (e.tool === 'mcp__desk__command_step_done' && f.key === 'guard-key') {
      reports.push(f); a = opts.receipt?.() ?? {ok:true,receipt:'ok',status:f.outcome}
    }
    return {result:{},text:JSON.stringify(a)}
  })
  await $.session.start({cwd:'/fixture',surface:'terminal',isInteractive:true})
  return {hits,checks,reports,clock,hellos}
}
test('composer and other plugins pass untouched without inspecting a declaration', async ($,on) => {
  const f = await setup($,on)
  for (const origin of [{kind:'composer'} as const,{kind:'plugin',name:'elsewhere'} as const]) expect((await $.command.run({...run,origin})).text).toBe('engine result')
  expect(f.checks).toEqual([]); expect(f.hits).toEqual(['model','model'])
})
for (const [label, opts] of Object.entries({unknown:{refuse:'no declared step'}, unsafe:{refuse:'unsafe'},
  reloaded:{missing:true}, wrongConversation:{session:NEXT}, delayed:{age:2100}, negative:{age:-2000}, openTurn:{}, badEvidence:{model_switch:'other'}})) {
  test(`declines without running: ${label}`,async ($,on) => {
    const f = await setup($,on,opts)
    if (label === 'openTurn') await $.turn.start(turn)
    await $.command.run(run); expect(f.hits).toEqual([])
    if (['delayed','negative','openTurn','wrongConversation'].includes(label)) {
      const reason = label === 'wrongConversation' ? 'session changed' : label === 'openTurn' ? 'Claude was working' : 'command execution outside timing window'
      expect(f.reports[0]).toEqual(expect.objectContaining({outcome:'declined', reason}))
    } else expect(f.reports).toEqual([])
  })
}
test('exact two-second delay is inclusive; a completed intervening turn does not bar a timely run', async ($,on) => {
  expect(executionRefusal(false,1000,3000)).toBeUndefined()
  expect(executionRefusal(false,1000,3001)).toBe('command execution outside timing window')
  const f = await setup($,on)
  await $.turn.start(turn); await $.turn.complete({...turn,answer:'',reason:'answer',isAborted:false,durationMs:0})
  await $.command.run(run); expect(f.hits).toEqual(['model']); expect(f.checks[0]).toEqual(expect.objectContaining({command:'model',args:'haiku'}))
  expect(f.reports[0]).toEqual(expect.objectContaining({outcome:'finished',session_after:ID}))
})
for (const mode of ['allowed','terminal']) test(`only one matching switch in an open, qualified run: ${mode}`,async ($,on) => {
  const decisions = [] as (string | undefined)[]
  const f = await setup($,on,{model_switch:mode,next:async ()=>{
    for (const fields of [{source:'sdk' as const},{source:'picker' as const},{requested_model:'other'},{session_id:NEXT}]) {
      decisions.push((await $.classic.PreModelSwitch({...switchEvent,...fields})).permissionDecision)
    }
    decisions.push((await $.classic.PreModelSwitch(switchEvent)).permissionDecision)
    decisions.push((await $.classic.PreModelSwitch(switchEvent)).permissionDecision)
  }})
  await $.command.run(run); expect(f.hits).toEqual(['model']); expect(f.reports[0]?.outcome).toBe('finished')
  decisions.push((await $.classic.PreModelSwitch(switchEvent)).permissionDecision)
  expect(decisions).toEqual([undefined,undefined,undefined,undefined,mode === 'allowed' ? 'allow' : undefined,undefined,undefined])
})
test('session_after is sampled after a clear; a lost receipt is retried without running again', async ($,on) => {
  let first = true
  const opts: Options = {next:async()=>{opts.session=NEXT},receipt:()=>{if (first) {first=false; return {ok:false,reason:'error'}} return {ok:true,receipt:'ok-unknown'}}}
  const f = await setup($,on,opts)
  await $.command.run({...run,command:'clear',args:''}); await f.clock.advance(4000)
  expect(f.hits).toEqual(['clear']); expect(f.reports.length).toBe(2); expect(f.reports[1]).toEqual(f.reports[0]); expect(f.reports[0]?.session_after).toBe(NEXT)
  expect(f.hellos.map(h=>h.running)).toEqual(['',ticket,''])
})
test('hides internal tools but not desk replies or another server', async ($,on) => {
  on('tool.offer',()=>({isOffered:true}))
  for (const tool of ['mcp__desk__mod_hello','mcp__desk__command_future','mcp__desk__reply','mcp__else__command_take']) {
    for (const purpose of ['list','call'] as const) expect((await $.tool.offer({tool,for:purpose,provider:{plugin:'engine',tier:'core'}})).isOffered).toBe(tool.includes('reply') || tool.includes('else'))
  }
})

test('a hook exception before next cannot run the command', async ($, on) => {
  let ran = false
  on('command.run', () => {ran = true; return {text:'executed'}})
  // Deliberately break the engine input contract so origin inspection throws.
  await $.command.run({...run, origin:null!})
  expect(ran).toBe(false)
})

test('qualification holds exactly the matching decision open for 3 seconds and cannot grant twice', async ($,on) => {
  const decisions: (string | undefined)[] = []
  const f = await setup($,on,{delay:true,next:async()=>{decisions.push((await $.classic.PreModelSwitch(switchEvent)).permissionDecision)}})
  const command = $.command.run(run)
  await f.clock.settle(); expect(f.hits).toEqual(['model'])
  expect((await $.classic.PreModelSwitch(switchEvent)).permissionDecision).toBeUndefined()
  await f.clock.advance(2999); expect(decisions).toEqual([]); expect(f.reports.length).toBe(0)
  await f.clock.advance(1); await command
  expect(decisions).toEqual(['allow']); expect(f.reports[0]?.outcome).toBe('finished')
})
