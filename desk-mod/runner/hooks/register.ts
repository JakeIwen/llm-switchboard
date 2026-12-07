import type { Register } from 'claude-code'
import { commonHooks } from './desk_link'
import { runnerIO } from './steps'
import { notice, Runner } from './runner'

export const register: Register = on => {
  const runner = new Runner()
  commonHooks(on, runner.turns)
  on('session.start', async ($, e, next) => {
    await runner.link.start(runnerIO($))
    return next(e)
  }).catch((_, e, next) => next.called ? next(e) : {cwd: e.cwd})
  on('prompt.submit', ($, e, next) => {
    const ticket = notice(e)
    if (!ticket) return next(e)
    runner.accept(runnerIO($), ticket, e.turnId)
    return { drop: 'desk command' }
  }).catch((_, e, next) => next.called ? next(e) : { drop: 'desk command' })
}
