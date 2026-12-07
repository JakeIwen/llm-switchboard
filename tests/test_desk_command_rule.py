import json
from pathlib import Path
import unittest

from llm_switchboard.desk.command_rule import (
    COMMANDS, MAX_COMPACT_LENGTH, ParsedCommand, expected_steps, parse_command, step_fits, validate_resolver_output,
)
from llm_switchboard.desk.refusals import Refusal
from llm_switchboard.desk.terminal_status import MAX_STATUS_COLUMNS, MAX_STATUS_ROWS, status_rows
from llm_switchboard.desk.text_rule import check_text
from llm_switchboard.session_names import MAX_TITLE_LEN

CASES = Path(__file__).resolve().parents[1] / "desk-mod/runner/hooks/command_rule_cases.json"


class CommandRuleTest(unittest.TestCase):
    def test_shared_parse_cases(self):
        seen = set()
        for case in json.loads(CASES.read_text())["parse"]:
            text, expected = case["text"], case["expected"]
            with self.subTest(text=text):
                actual = parse_command(text)
                if "reason" in expected:
                    self.assertIsInstance(actual, Refusal)
                    self.assertEqual(actual, expected["reason"])
                else:
                    self.assertIsInstance(actual, ParsedCommand)
                    self.assertEqual(dict(name=actual.name, arg=actual.arg, required=actual.required), expected)
                    seen.add(actual.name)
        self.assertEqual(seen, COMMANDS.keys())

    def test_shared_resolver_cases(self):
        for case in json.loads(CASES.read_text())["resolver"]:
            with self.subTest(case=case):
                actual = validate_resolver_output(case["spec"], case["stdout"])
                self.assertEqual(actual._asdict() if actual else None, case["expected"])

    def test_raw_argument_caps(self):
        for name, cap in (("compact", MAX_COMPACT_LENGTH), ("rename", MAX_TITLE_LEN), ("model", 64)):
            with self.subTest(name=name):
                self.assertIsInstance(parse_command(f"/{name} " + "a" * cap), ParsedCommand)
                self.assertIs(parse_command(f"/{name} " + "a" * (cap + 1)), Refusal.COMMAND_ARGUMENT_INVALID)
        self.assertIs(parse_command("/rename A" + " " * MAX_TITLE_LEN + "B"), Refusal.COMMAND_ARGUMENT_INVALID)

    def test_step_contracts(self):
        for text, steps in (("/Clear", (("clear", ""),)), ("/compact", (("compact", ""),)),
                            ("/compact One Two", (("compact", "One Two"),)), ("/rename New", (("rename", "New"),)),
                            ("/e M", (("effort", "max"),)), ("/effort auto", (("effort", "auto"),)),
                            ("/model Haiku", (("model", "Haiku"),)), ("/status", ())):
            with self.subTest(text=text):
                parsed = parse_command(text)
                self.assertEqual(expected_steps(parsed), steps)
                for index, (name, arg) in enumerate(steps):
                    self.assertTrue(step_fits(parsed, index, name, arg))
                    self.assertFalse(step_fits(parsed, index, name, arg + "X"))
        command = parse_command("/m hM")
        self.assertEqual(expected_steps(command), (("model", None), ("effort", "max")))
        self.assertEqual(expected_steps(command, "haiku"), (("model", "haiku"), ("effort", "max")))
        self.assertTrue(step_fits(command, 0, "model", "haiku"))
        self.assertFalse(step_fits(command, 0, "model", "haiku\n/clear"))
        self.assertFalse(step_fits(command, 1, "effort", "medium"))
        self.assertFalse(step_fits(command, True, "effort", "max"))
        self.assertFalse(step_fits(parse_command("/m h"), 1, "effort", "max"))

    def test_prompt_rule_does_not_send_commands(self):
        for text in ("/Clear", "/status", "+cp", "!echo hello"):
            self.assertIs(check_text(text), Refusal.COMMAND_CHARACTER)


class TerminalStatusTest(unittest.TestCase):
    def test_last_editor_with_two_full_width_rules(self):
        rule = '─' * 8
        capture = f"{rule}\n❯ First\n{rule}\nOld footer\n{rule}\n❯ Second\n{rule}\n new footer\n\nmode\n  \n"
        self.assertEqual(status_rows(capture, 8), [" new footer", "", "mode"])
        self.assertEqual(status_rows(f"{rule}\n❯\n{rule}\n", 8), [])

    def test_only_full_width_editor_brackets_count(self):
        self.assertIsNone(status_rows("───\n❯\n──\nsmaller lower rule", 3))
        self.assertIsNone(status_rows("───\n❯\n───\nwrong pane width", 4))
        self.assertIsNone(status_rows("───\n❯ Not bracketed below\nEsc to close", 3))
        self.assertIsNone(status_rows("───\n ❯ indented\n───\nEsc to close", 3))
        self.assertIsNone(status_rows("───\nSwitch model?\n───\n 1. Yes\n 2. No", 3))

    def test_status_below_titled_editor_from_200_column_capture(self):
        # The idle Pi capture had 171 rule characters before the title and
        # one after it. The title and working directory are replaced here.
        footer = "  /example/work · Fable 5.2 high · Fast off · ctx 15%"
        upper = "─" * 171 + " Example session title here ─"
        lower = "─" * 200
        self.assertEqual(status_rows(f"{upper}\n❯\N{NO-BREAK SPACE}\n{lower}\n{footer}", 200), [footer])
        self.assertIsNone(status_rows(f"{upper}\n❯ A modal choice\nEsc to close\n{footer}", 200))
        self.assertIsNone(status_rows(f"{upper[:-2]}\n❯\n{lower}\n{footer}", 200))

    def test_titled_rule_must_span_the_pane_in_display_cells(self):
        lower = "─" * 200
        self.assertIsNone(status_rows(f"─── x ─\n❯ choose\n{lower}\nnot a status line", 200))
        wide = "─" * 195 + " 界 ─"
        self.assertEqual(status_rows(f"{wide}\n❯\n{lower}\nfooter", 200), ["footer"])
        ambiguous = "─" * 196 + " · ─"
        self.assertIsNone(status_rows(f"{ambiguous}\n❯\n{lower}\nnot a status line", 200))

    def test_status_rows_and_columns_are_bounded(self):
        footer = "界" * (MAX_STATUS_COLUMNS + 1)
        capture = "───\n❯\n───\n" + "\n".join([footer] * (MAX_STATUS_ROWS + 1))
        self.assertEqual(status_rows(capture, 3), [footer[:MAX_STATUS_COLUMNS]] * MAX_STATUS_ROWS)
