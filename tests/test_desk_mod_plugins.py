"""Exercise both sealed Claude plugin roots through the installed engine."""

import json
from pathlib import Path
import shutil
import subprocess
import unittest


MOD = Path(__file__).resolve().parents[1] / "desk-mod"
CLAUDE = shutil.which("claude") or shutil.which(str(Path.home() / ".local/bin/claude"))


class DeskModPlugins(unittest.TestCase):
    def test_sealed_roots_agree_on_channel_transport(self):
        # The engine doesn't load a module from outside a plugin's root.
        path = Path("hooks/desk_link.ts")
        self.assertEqual((MOD / "runner" / path).read_bytes(), (MOD / "guard" / path).read_bytes())

    def test_runner_uses_the_canonical_rule_vectors(self):
        # Even inside its own root, the engine refuses a JSON module import.
        hooks = MOD / "runner" / "hooks"
        mirror = (hooks / "test_rule_vectors.ts").read_text().split("\nexport default ", 1)[1]
        self.assertEqual(json.loads(mirror), json.loads((hooks / "command_rule_cases.json").read_text()))

    @unittest.skipUnless(CLAUDE, "Claude Code is not installed; plugin test and validate require its engine")
    def test_plugins_in_the_engine(self):
        for role in ("runner", "guard"):
            for action in ("test", "validate"):
                with self.subTest(plugin=role, action=action):
                    proc = subprocess.run([CLAUDE, "plugin", action, str(MOD / role)], capture_output=True,
                                          text=True, timeout=120, check=False)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    if action == "test":
                        self.assertRegex(proc.stdout + proc.stderr, r"\b[1-9]\d* pass\b")
