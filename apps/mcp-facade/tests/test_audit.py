import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path

from glados_mcp.audit import RESULT_ERROR, RESULT_OK, RESULT_STARTED, AuditLog

FIELDS = ["datetime", "tool", "mode", "approved_by", "result", "error_code"]


class TestAuditLog(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "home" / "audit.log"
        self.audit = AuditLog(self.path)
        self.addCleanup(self.audit.close)

    def lines(self):
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines()]

    def test_line_has_exactly_the_documented_fields(self):
        self.assertTrue(self.audit.record("cancel_experiment", RESULT_OK))
        (line,) = self.lines()
        self.assertEqual(list(line), FIELDS)
        self.assertEqual(line["tool"], "cancel_experiment")
        self.assertEqual((line["mode"], line["approved_by"]), ("manual", "user"))
        self.assertEqual((line["result"], line["error_code"]), ("ok", None))
        self.assertIsNotNone(datetime.fromisoformat(line["datetime"]).tzinfo)

    def test_lines_are_appended_in_order(self):
        self.audit.record("a", RESULT_STARTED)
        self.audit.record("a", RESULT_ERROR, "NOT_FOUND")
        self.audit.record("b", RESULT_OK, mode="auto", approved_by="auto")
        self.assertEqual([(line["tool"], line["result"], line["error_code"], line["mode"]) for line in self.lines()],
                         [("a", "started", None, "manual"), ("a", "error", "NOT_FOUND", "manual"),
                          ("b", "ok", None, "auto")])

    def test_unknown_error_code_is_replaced(self):
        # An error code is the only free text a caller can pass, so it is checked against the fixed list
        self.audit.record("a", RESULT_ERROR, "upstream said: SECRET-RESULT-BYTES")
        self.assertEqual(self.lines()[0]["error_code"], "UPSTREAM_ERROR")
        self.assertNotIn("SECRET-RESULT-BYTES", self.path.read_text(encoding="utf-8"))

    def test_existing_lines_survive_a_restart(self):
        self.audit.record("first", RESULT_OK)
        self.audit.close()
        second = AuditLog(self.path)
        self.addCleanup(second.close)
        second.record("second", RESULT_OK)
        self.assertEqual([line["tool"] for line in self.lines()], ["first", "second"])

    @unittest.skipIf(sys.platform == "win32", "POSIX permissions only")
    def test_file_and_directory_are_private(self):
        self.audit.record("a", RESULT_OK)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.path.parent).st_mode), 0o700)

    @unittest.skipIf(sys.platform == "win32", "POSIX permissions only")
    def test_existing_file_is_tightened(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("", encoding="utf-8")
        os.chmod(self.path, 0o644)
        self.audit.record("a", RESULT_OK)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_write_failure_is_reported_and_the_next_call_reopens_the_file(self):
        self.audit.record("a", RESULT_OK)
        # Simulate the file going away under the open handler (for example a full or unmounted disk)
        self.audit._handler.stream.close()  # pylint: disable=protected-access
        self.assertFalse(self.audit.record("b", RESULT_OK))
        self.assertTrue(self.audit.record("c", RESULT_OK))
        self.assertEqual([line["tool"] for line in self.lines()], ["a", "c"])

    def test_concurrent_first_calls_write_each_line_once(self):
        # All threads start on an unopened log, which is when a second handler could be added
        barrier = threading.Barrier(16)

        def worker(index):
            barrier.wait()
            self.audit.record(f"tool-{index}", RESULT_OK)

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(line["tool"] for line in self.lines()), sorted(f"tool-{index}" for index in range(16)))

    def test_does_not_write_to_stderr_or_the_root_logger(self):
        with self.assertNoLogs(level="DEBUG"):
            self.audit.record("a", RESULT_OK)


class TestAuditLogUnavailable(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_returns_false_instead_of_raising(self):
        # The path is a directory, so it can never be opened as a file
        audit = AuditLog(Path(self.tmp.name))
        self.assertFalse(audit.record("a", RESULT_OK))
        self.assertFalse(audit.record("a", RESULT_OK))

    def test_recovers_once_the_file_can_be_opened(self):
        blocker = Path(self.tmp.name) / "home"
        blocker.write_text("a file where the directory should be", encoding="utf-8")
        audit = AuditLog(blocker / "audit.log")
        self.addCleanup(audit.close)
        self.assertFalse(audit.record("a", RESULT_OK))
        blocker.unlink()
        self.assertTrue(audit.record("b", RESULT_OK))
        self.assertEqual(len((blocker / "audit.log").read_text(encoding="utf-8").splitlines()), 1)
