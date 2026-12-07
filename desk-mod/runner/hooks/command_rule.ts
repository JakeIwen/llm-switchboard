// Mirror of desk/command_rule.py; command_rule_cases.json is the shared oracle.
export const letters: ReadonlyMap<string, string> = new Map(Object.entries({ l: 'low', m: 'medium', h: 'high', x: 'xhigh', M: 'max' }))
const levels = new Set([...letters.values(), 'auto'])
const model = /^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,63}$/
const spec = /^[a-z][lmhxM]?$/
const printable = (s: string) => !/[^ -~]/.test(s)
const strip = (s: string) => s.replace(/^[\p{White_Space}\x1c-\x1f]+|[\p{White_Space}\x1c-\x1f]+$/gu, '')
export const notListed = 'not on the list'
const rules = {
  clear: ['none', () => true], compact: ['optional', (s: string) => s.length <= 400],
  model: ['required', (s: string) => model.test(s)], effort: ['required', (s: string) => levels.has(s)],
  m: ['required', (s: string) => spec.test(s)], e: ['required', (s: string) => letters.has(s)],
  rename: ['required', (s: string) => s.length <= 120], status: ['none', () => true],
} as const
export type Name = keyof typeof rules
export type Parsed = {name: Name, arg: string, required: number}
export function validateArgument(name: unknown, arg: unknown): Parsed | { reason: string } {
  if (typeof name !== 'string' || !Object.prototype.hasOwnProperty.call(rules, name)) return { reason: notListed }
  if (typeof arg !== 'string' || !printable(arg)) return { reason: 'command must be one printable ASCII line' }
  const [mode, valid] = rules[name as Name]
  if (arg !== strip(arg)) return { reason: 'invalid command argument' }
  if (!arg && mode === 'required') return { reason: 'command needs an argument' }
  if (arg && mode === 'none') return { reason: 'command takes no argument' }
  if ((name === 'm' && /^[a-z]U$/.test(arg)) || (name === 'e' && arg === 'U')) return { reason: `${name}: Claude has no ultra effort; M is max.` }
  if (arg && !valid(arg)) return { reason: 'invalid command argument' }
  return { name: name as Name, arg: name === 'rename' ? arg.replace(/ +/g, ' ') : arg, required: name === 'm' && arg.length === 2 ? 2 : 1 }
}
export function parseCommand(text: unknown) {
  const s = typeof text === 'string' ? strip(text.replace(/\r\n?/g, '\n')) : ''
  if (!s) return { reason: 'empty' }
  if (!printable(s)) return { reason: 'command must be one printable ASCII line' }
  if (!s.startsWith('/')) return { reason: notListed }
  const i = s.indexOf(' ')
  return validateArgument(s.slice(1, i === -1 ? undefined : i).toLowerCase(), i === -1 ? '' : s.slice(i + 1))
}
export function readSelection(s: string, stdout: string) {
  if (!spec.test(s) || !printable(s) || typeof stdout !== 'string') return null
  const lines = strip(stdout).split('\n')
  if (lines.length !== s.length || !lines[0] || !printable(lines[0]) || !model.test(lines[0]) || (s.length === 2 && !levels.has(lines[1] ?? ''))) return null
  return { model: lines[0], effort: lines[1] ?? null }
}
