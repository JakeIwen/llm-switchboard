import type { Register } from 'claude-code'
import { commonHooks } from './desk_link'
import { Guard, guardIO } from './guard'

export const register: Register = on => {
  const guard = new Guard()
  commonHooks(on, guard.turns)
  on('session.start', async ($, e, next) => {
    await guard.start(guardIO($))
    return next(e)
  }).catch((_, e, next) => next.called ? next(e) : {cwd: e.cwd})
  on('command.run', ($, e, next) => guard.run(guardIO($), e, next))
    .catch((_, e, next) => next.called ? next(e) : {})
  on('classic.PreModelSwitch', ($, e, next) => guard.switch(guardIO($), e, next))
    .catch((_, e, next) => next.called ? next(e) : {})
}
