import json
import os
import tempfile
import time
import unittest
from contextlib import closing
from unittest import mock

import analytics
import app
import mailbox
import nightly
import state
from tools.forget_student import forget

MINE, THEIRS = "12345", "54321"


class ForgetStudentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        for target, name, value in [
            (mailbox, "CREDENTIALS_DIR", "credentials"), (app, "ARCHIVE_DIR", "archive"), (app, "RESULTS_DIR", "results"),
            (app, "OG_DIR", "og"), (nightly, "LATEST_DIR", "latest"), (app, "STATS_FILE", "stats.json"),
            (state, "DB_FILE", "state.db"), (analytics, "DB_FILE", "analytics.db"), (analytics, "SALT_FILE", "salt")]:
            patch = mock.patch.object(target, name, os.path.join(self.root, value))
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(analytics, "_salt", None)
        patch.start()
        self.addCleanup(patch.stop)
        self._write("stats.json", {"students": {MINE: {}, THEIRS: {}}, "past": {"2026-07-01": {MINE: {}, THEIRS: {}}}})
        for student, tag, share in ((MINE, "mine01", "A" * 12), (THEIRS, "their1", "B" * 12)):
            self._write(f"credentials/{tag}.json", {"username": "u", "password": "p", "student_id": student})
            self._write(f"archive/run-{student}.json", {"inbox": tag, "student_id": student})
            self._write(f"archive/shared-{student}.json", {"inbox": "shared", "student_id": student})
            self._write(f"results/{share}.json", {"metadata": {"student_id": student}})
            self._write(f"latest/2026-07-01-{student}.json", {})
            self._write(f"og/{share}.png", {})
            self._write(f"og/{share}--intro.png", {})
            analytics.save_student(student, f"abc{student}@obu.edu", "Pat")
            analytics.record("landing", visitor=analytics.visitor_id(tag))
            analytics.record("landing", visitor=analytics.visitor_id("shared"), student=student)
            with closing(state.connect()) as con:
                now = time.time()
                con.execute("INSERT INTO devices VALUES (?, ?, ?, 0, ?)", (student, tag, student, now))
                con.execute("INSERT INTO dining VALUES (?, '{}', ?, ?, ?, NULL)", (tag, student, now, now))
                con.execute("INSERT INTO nightly VALUES (?, '2026-12-22', '', 0)", (tag,))
                con.execute("INSERT INTO jobs VALUES (?, ?, 'done', 6, 6, '', NULL, ?, NULL, '')", (student, tag, share))
        self._write("credentials/newone.json", {"username": "u", "password": "p"})  # nobody's yet
        analytics.record("landing", visitor=analytics.visitor_id("shared"))

    def _write(self, name, value):
        path = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(value, f)

    def _left(self):
        files = sorted(os.path.relpath(os.path.join(folder, name), self.root)
                       for folder, _, names in os.walk(self.root) for name in names if ".db" not in name)
        rows = {}
        for connect, tables in ((state.connect, ("jobs", "devices", "dining", "nightly")), (analytics.connect, ("events", "students"))):
            with closing(connect()) as con:
                rows |= {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
        return files, rows

    def test_everything_of_one_student_goes_and_nothing_else(self):
        before = self._left()
        planned = forget(MINE)
        self.assertEqual(self._left(), before)
        self.assertEqual(forget(MINE, apply=True), planned)
        files, rows = self._left()
        self.assertEqual(files, sorted([
            "archive/run-54321.json", "archive/shared-54321.json", "credentials/newone.json", "credentials/their1.json",
            "latest/2026-07-01-54321.json", f"og/{'B' * 12}--intro.png", f"og/{'B' * 12}.png", f"results/{'B' * 12}.json",
            "salt", "stats.json"]))
        # The shared inbox's unlabelled visit can't be told apart, so it stays.
        self.assertEqual(rows, {"jobs": 1, "devices": 1, "dining": 1, "nightly": 1, "events": 3, "students": 1})
        self.assertEqual(list(app._read_stats()["students"]), [THEIRS])
        self.assertEqual(app._read_stats()["past"], {"2026-07-01": {THEIRS: {}}})
        self.assertEqual(set(forget(MINE).values()), {0})


if __name__ == "__main__":
    unittest.main()
