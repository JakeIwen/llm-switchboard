import { expect, test } from 'claude-code/testing'
import { parseCommand, readSelection } from './command_rule'
import cases from './test_rule_vectors'

test('every canonical draft and resolver case', () => {
  for (const row of cases.parse) expect(parseCommand(row.text)).toEqual(row.expected)
  for (const row of cases.resolver) expect(readSelection(row.spec, row.stdout)).toEqual(row.expected)
})
