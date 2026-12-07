import { expect, test } from 'claude-code/testing'
import { complete, event, ID, setup, ticket, turn, type Options } from './runner_fixture'

test('drops the envelope immediately, runs only on timer, relays direct text not hidden context', async ($, on) => {
  const f = await setup($, on, {name:'compact',arg:'',text:'Not enough messages to compact.'})
  expect(await $.prompt.submit(event)).toEqual({drop:'desk command'})
  expect(f.runs).toEqual([])
  await f.clock.advance(0)
  expect(f.runs).toEqual(['compact '])
  expect(f.results[0]).toEqual(expect.objectContaining({outcome:'done',texts:{0:'Not enough messages to compact.'}}))
})

test('content and other sources never intercept an ordinary prompt', async ($, on) => {
  on('prompt.submit', (_, e) => ({text:e.text}))
  for (const e of [{...event, text:`<channel source="desk" kind="message">\n${event.text}`},
    {...event, origin:{kind:'channel' as const, server:'other'}},
    {...event, text:event.text.replace('kind="command"','note="kind=&quot;command&quot;"')},
    {...event, text:event.text.replace('ticket="ab','ticket="AB')}]) expect((await $.prompt.submit(e)).text).toBe(e.text)
})

for (const when of ['turnId', 'open', 'between', 'subagent']) test(`turns at notice and before take: ${when}`, async ($, on) => {
  const f = await setup($, on)
  if (when === 'open') await $.turn.start(turn)
  await $.prompt.submit(when === 'turnId' ? {...event, turnId: 'running'} : event)
  if (when === 'between' || when === 'subagent') {
    const agent = when === 'subagent' ? {agentId:'worker'} : {}
    await $.turn.start({...turn, ...agent}); await $.turn.complete({...complete, ...agent})
  }
  await f.clock.advance(0)
  expect(f.calls.includes('command_take')).toBe(when === 'subagent')
  expect(f.results[0]?.[when === 'subagent' ? 'outcome' : 'reason']).toBe(when === 'subagent' ? 'done' : 'Claude was working')
})

test('a new ticket waits behind the previous result receipt without dropping or replaying work', async ($, on) => {
  const next = 'cd'.repeat(16), attempt: string[] = []
  const f = await setup($, on, {name:'e',arg:'m',alter:(tool, fields, answer) => {
    if (tool === 'command_take') attempt.push(`take:${fields.ticket}`)
    if (tool === 'command_result') {
      attempt.push(`result:${fields.ticket}`)
      if (fields.ticket === ticket) return attempt.length === 2 ? 'lost receipt' : {ok:true,receipt:'ok-unknown'}
    }
    return answer
  }})
  await f.send()
  expect(f.runs).toEqual(['effort medium'])
  const following = {...event,text:event.text.replace(ticket,next)}
  expect(await $.prompt.submit(following)).toEqual({drop:'desk command'})
  expect(await $.prompt.submit(following)).toEqual({drop:'desk command'})
  await f.clock.advance(0)
  expect(attempt).toEqual([`take:${ticket}`,`result:${ticket}`,`result:${ticket}`,`take:${next}`,`result:${next}`])
  expect(f.runs).toEqual(['effort medium','effort medium'])
  expect(f.results.map(x=>x.outcome)).toEqual(['done','done','done'])
})

const builtin = {name:'clear',description:'',source:'builtin' as const}
const failures: [string, Options, string][] = [
  ['wrong session', {id:'different'}, 'session changed'],
  ['missing provider',{providers:[]}, 'built-in command unavailable'],
  ['shadow provider',{providers:[builtin, {...builtin,source:'plugin'}]}, 'built-in command unavailable'],
  ['wrong provider',{providers:[{...builtin,source:'plugin'}]}, 'built-in command unavailable'],
  ['bad rule',{name:'clear',arg:'arg'}, 'not on the list'],
  ['status is hub-only',{name:'status'}, 'not on the list'],
  ['resolver exit',{name:'m',arg:'h',exitCode:1,stderr:'x'.repeat(220)+'\nprivate line'}, "can't resolve h"],
  ['resolver timeout',{name:'m',arg:'h',timedOut:true}, "can't resolve h"],
  ['resolver junk',{name:'m',arg:'h',stdout:'model\neffort\n'}, "can't resolve h"],
  ['resolver effort differs from shortcut',{name:'m',arg:'hl',stdout:'haiku\nmax\n'}, "can't resolve hl"],
]
for (const [label,opts,reason] of failures) test(`refuses ${label}`, async ($, on) => {
  const f = await setup($,on,opts); await f.send()
  expect(f.runs).toEqual([]); expect(f.results[0]?.reason).toBe(reason)
  if (label === 'resolver exit') {
    expect(f.results[0]?.diagnostic).toBe('x'.repeat(200))
    expect(f.argvs[0]).toEqual(expect.objectContaining({argv:['/usr/bin/python3','-I','-B','/fixture/config/shared/model-selection/resolve.py','claude','h','--model-only'], init:{timeoutMs:5000}}))
  }
})

for (const age of [-1, null, 3000, 2750]) test(`freshness is checked for step two: ${age}`, async ($, on) => {
  const f = await setup($,on,{name:'m',arg:'hl',alter:(n,_,a) => n === 'command_status' && Array.isArray(a.steps) && a.steps.length === 2 ? {...a,guard_heartbeat_age_ms:age} : a})
  await f.send(); expect(f.runs).toEqual(age === 2750 ? ['model haiku','effort low'] : ['model haiku'])
})
test('main turn between expanded steps prevents even the second declaration', async ($,on) => {
  const f = await setup($,on,{name:'m',arg:'hl', onRun:async () => { await $.turn.start(turn); await $.turn.complete(complete) }})
  await f.send(); expect(f.steps.length).toBe(1); expect(f.results[0]?.reason).toBe('Claude was working')
})
test('an unguarded return is not guarded success or a reason to start step two', async ($,on) => {
  const f = await setup($,on,{name:'m',arg:'hl', alter:(n,_,a,calls) => n==='command_status' && calls.filter(x=>x===n).length === 2 ? {...a,steps:[{...(a.steps as object[])[0],status:'declared'}]} : a})
  await f.send(); expect(f.runs).toEqual(['model haiku']); expect(f.results[0]?.outcome).not.toBe('done')
})

test('failed hello and lost result responses retry the same instance and final payload', async ($, on) => {
  let h = 0, r = 0
  const f = await setup($,on,{alter:(n,_,a) => n === 'mod_hello' && ++h === 1 || n === 'command_result' && ++r === 1 ? 'not JSON' : a})
  await f.clock.advance(250); await f.send(); await f.clock.advance(2000); await f.clock.advance(2000)
  expect(f.runs).toEqual(['clear ']); expect(f.results.length).toBe(2); expect(f.results[1]).toEqual(f.results[0])
  expect(new Set(f.hellos.map(h=>h.instance)).size).toBe(1)
  expect(f.hellos.map(h=>h.running)).toEqual(['','',f.results[0]!.ticket,''])
})

test('a valid envelope still drops when the receipt hook throws on malformed busy evidence', async ($,on) => {
  let passed = false
  on('prompt.submit',(_,e) => {passed=true;return {text:e.text}})
  expect(await $.prompt.submit({...event,turnId:4 as unknown as string})).toEqual({drop:'desk command'})
  expect(passed).toBe(false)
})

for (const evidence of ['unsafe','wrong-step','missing-stamp','already-checked','bad-frame','no-heartbeat']) test(`no run without safe declaration: ${evidence}`, async ($,on) => {
  const f = await setup($,on,{alter:(tool,_,a) => {
    if (tool !== 'command_status') return a
    const step = (a.steps as object[])[0]
    if (evidence === 'bad-frame') return 'null'
    if (evidence === 'unsafe') return {...a, safe:false}
    if (evidence === 'no-heartbeat') return {...a,guard_heartbeat_age_ms:null}
    return {...a,steps:[{...step,...({'already-checked':{status:'checked'},'wrong-step':{command:'compact'},'missing-stamp':{declared_at_ms:null}}[evidence])}]}
  }})
  await f.send(); expect(f.runs).toEqual([])
  expect(f.results[0]).toEqual(expect.objectContaining({outcome:'declined',reason:'command pre-run check refused'}))
})
test('waits for a guard retry without re-running a checked step', async ($,on) => {
  const f = await setup($,on,{name:'m',arg:'hl',alter:(n,_,a,calls) => n==='command_status' && calls.filter(x=>x===n).length === 2 ? {...a,steps:[{...(a.steps as object[])[0],status:'checked'}]} : a})
  await f.send(); expect(f.runs).toEqual(['model haiku']); expect(f.results.length).toBe(0)
  await f.clock.advance(2000)
  expect(f.runs).toEqual(['model haiku','effort low']); expect(f.results[0]?.outcome).toBe('done')
})
test('a lost final status retries the read, never the built-in or an invented decline', async ($, on) => {
  let reads = 0
  const f = await setup($, on, {text: 'direct result', alter: (tool, _, a) =>
    tool === 'command_status' && ++reads === 2 ? 'truncated' : a})
  await f.send()
  expect(f.runs).toEqual(['clear ']); expect(f.results).toEqual([])
  await f.clock.advance(2000)
  expect(reads).toBe(3); expect(f.runs).toEqual(['clear '])
  expect(f.results[0]).toEqual(expect.objectContaining({outcome: 'done', texts: {0: 'direct result'}}))
  expect(f.results[0]?.pre_queue_index).toBe(undefined)
})

test('a readable incomplete completion retries the read without rerunning or declining', async ($, on) => {
  let reads = 0
  const f = await setup($, on, {alter: (tool, _, answer) =>
    tool === 'command_status' && ++reads === 2 ? {ok: true} : answer})
  await f.send()
  expect(f.runs).toEqual(['clear ']); expect(f.results).toEqual([])
  await f.clock.advance(2000)
  expect(reads).toBe(3); expect(f.runs).toEqual(['clear '])
  expect(f.results[0]?.outcome).toBe('done')
})

test('a caller rejection after guard completion stops the rest of the plan', async ($, on) => {
  const f = await setup($, on, {name: 'm', arg: 'hl', rejectAfterFinish: true})
  await f.send()
  expect(f.runs).toEqual(['model haiku'])
  expect(f.results[0]).toEqual(expect.objectContaining({outcome: 'failed', reason: 'command caller failed'}))
})

test('a lost declaration reply replays the exact declaration before any built-in', async ($, on) => {
  const declarations: unknown[] = []
  const f = await setup($, on, {alter: (tool, request, a) => {
    if (tool !== 'command_step') return a
    declarations.push(request)
    return declarations.length === 1 ? 'truncated' : a
  }})
  await f.send()
  expect(declarations).toHaveLength(2); expect(declarations[0]).toEqual(declarations[1])
  expect(f.steps).toHaveLength(1); expect(f.runs).toEqual(['clear '])
  expect(f.results[0]?.outcome).toBe('done')
})

for (const change of ['main turn', 'session']) test(`declares but does not queue after a ${change} change during status`, async ($, on) => {
  let current = ID
  const f = await setup($, on, {session: () => current, alter: async (tool, _, a) => {
    if (tool === 'command_status') {
      if (change === 'session') current = 'abcd1234-1000-0000-0000-000000000000'
      else { await $.turn.start(turn); await $.turn.complete(complete) }
    }
    return a
  }})
  await f.send()
  expect(f.steps).toHaveLength(1); expect(f.runs).toEqual([])
  const reason = change === 'session' ? 'session changed' : 'Claude was working'
  expect(f.results[0]).toEqual(expect.objectContaining({outcome: 'declined', reason, pre_queue_index: 0}))
})

test('a non-finished previous status bars the second built-in', async ($,on) => {
  const f = await setup($,on,{name:'m',arg:'hl',alter:(n,fields,a) => n === 'command_step' && fields.index === 1 ? {...a,previous_status:'checked'} : a})
  await f.send(); expect(f.runs).toEqual(['model haiku'])
  expect(f.results[0]).toEqual(expect.objectContaining({outcome:'declined',reason:'command declaration refused'}))
})

test('a lost take response is reported, never repeated or treated as a command', async ($,on) => {
  const f = await setup($,on,{alter:(n,_,a)=> n==='command_take' ? 'truncated' : a})
  await f.send(); expect(f.runs).toEqual([]); expect(f.calls.filter(n=>n==='command_take').length).toBe(1)
  expect(f.results[0]).toEqual(expect.objectContaining({outcome:'declined',reason:'command take refused'}))
})
for (const [name,arg,stdout,run] of [['e','M','','effort max'], ['m','h','haiku\n','model haiku']]) test(`runs the single-step expansion for /${name}`,async ($,on) => {
  const f = await setup($,on,{name,arg,stdout}); await f.send()
  expect(f.runs).toEqual([run]); expect(f.results[0]?.outcome).toBe('done')
})
