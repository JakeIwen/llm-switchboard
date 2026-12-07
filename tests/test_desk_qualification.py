import json
import tempfile
import unittest
from pathlib import Path

from llm_switchboard.desk.qualification import (
    MAX_VERSIONS,
    QualificationError,
    VersionQualification,
    read_qualifications,
    record_qualification,
)

DATE = "2026-12-07T09:00:00Z"


class QualificationRecordTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "desk" / "qualified-claude.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_file_qualifies_nothing(self):
        self.assertIsNone(read_qualifications(self.path).for_version("2.1.337"))

    def test_record_then_exact_lookup_only(self):
        record_qualification(self.path, VersionQualification("2.1.337", True, False, DATE))
        found = read_qualifications(self.path).for_version("2.1.337")
        self.assertEqual((found.commands, found.model), (True, False))
        self.assertIsNone(read_qualifications(self.path).for_version("2.1.338"))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_rerecord_replaces_and_keeps_newest_ten(self):
        for patch in range(MAX_VERSIONS + 3):
            record_qualification(self.path, VersionQualification(f"2.1.{patch}", True, True, DATE))
        record_qualification(self.path, VersionQualification("2.1.5", False, False, DATE))
        entries = read_qualifications(self.path).entries
        self.assertEqual(len(entries), MAX_VERSIONS)
        self.assertEqual(entries[-1].version, "2.1.5")
        self.assertFalse(entries[-1].commands)
        self.assertIsNone(read_qualifications(self.path).for_version("2.1.0"))

    def test_invalid_files_fail_closed(self):
        self.path.parent.mkdir(parents=True)
        bad = [
            b"not json",
            json.dumps({"version": 2, "claude": []}).encode(),
            json.dumps({"version": 1, "claude": [{"version": "2.1.x", "commands": True, "model": True, "date": DATE}]}).encode(),
            json.dumps({"version": 1, "claude": [{"version": "2.1.1", "commands": 1, "model": False, "date": DATE}]}).encode(),
            json.dumps({"version": 1, "claude": [{"version": "2.1.1", "commands": False, "model": True, "date": DATE}]}).encode(),
            json.dumps({"version": 1, "claude": [{"version": "2.1.1", "commands": True, "model": True, "date": DATE, "x": 1}]}).encode(),
            json.dumps({"version": 1, "claude": [{"version": "2.1.1", "commands": True, "model": True, "date": DATE}] * 2}).encode(),
            b"[" * 100 + b"]" * 100,
            # `true` and 1.0 equal 1 in Python but are not the integer schema version.
            b'{"version": true, "claude": []}',
            b'{"version": 1.0, "claude": []}',
            json.dumps({"version": 1, "claude": [{"version": "2.1.1", "commands": True, "model": True,
                                                  "date": "2026-02-31T09:00:00Z"}]}).encode(),
            json.dumps({"version": 1, "claude": [{"version": "2.1.1", "commands": True, "model": True,
                                                  "date": "2026-13-07T25:00:00Z"}]}).encode(),
        ]
        for payload in bad:
            with self.subTest(payload=payload[:40]):
                self.path.write_bytes(payload)
                with self.assertRaises(QualificationError):
                    read_qualifications(self.path)

    def test_record_replaces_an_invalid_file(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"garbage")
        record_qualification(self.path, VersionQualification("2.1.337", True, True, DATE))
        self.assertTrue(read_qualifications(self.path).for_version("2.1.337").model)


if __name__ == "__main__":
    unittest.main()
