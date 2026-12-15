import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

from glados_mcp.audit import RESULT_ERROR, RESULT_OK, RESULT_STARTED, AuditLog

FIELDS = ["datetime", "tool", "mode", "approved_by", "result", "error_code"]
FACADE_DIR = Path(__file__).resolve().parent.parent

# A long-lived writer process: `count` lines, then (if a gate file is named) wait for it, then `count` more
WRITER = """
import sys, time
from pathlib import Path
from glados_mcp.audit import RESULT_OK, AuditLog
path, name, count, gate = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), sys.argv[4]
audit = AuditLog(path)
for phase in ("before", "after"):
    for index in range(count):
        if not audit.record(f"{name}-{phase}-{index}", RESULT_OK):
            sys.exit(1)
    if phase == "before" and gate:
        Path(f"{gate}.{name}").write_text("", encoding="utf-8")
        while not Path(gate).exists():
            time.sleep(0.01)
"""


def read_tools(path):
    return [json.loads(line)["tool"] for line in path.read_text(encoding="utf-8").splitlines()]


def wait_until(condition, seconds=60):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the writer processes")
        time.sleep(0.01)


class TestAuditLog(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "home" / "audit.log"
        self.audit = AuditLog(self.path)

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
        second = AuditLog(self.path)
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

    def test_line_after_a_rotation_goes_to_the_new_active_file(self):
        archive = self.path.with_name("audit.log.1")
        self.audit.record("before", RESULT_OK)
        os.rename(self.path, archive)
        self.audit.record("after", RESULT_OK)
        self.assertEqual(read_tools(archive), ["before"])
        self.assertEqual(read_tools(self.path), ["after"])

    def test_rotate_moves_the_log_and_never_overwrites_an_archive(self):
        archive = self.path.with_name("audit.log.1")
        self.audit.record("first", RESULT_OK)
        self.assertTrue(self.audit.rotate(archive))
        self.audit.record("second", RESULT_OK)
        self.assertFalse(self.audit.rotate(archive))
        self.assertEqual(read_tools(archive), ["first"])
        self.assertEqual(read_tools(self.path), ["second"])

    def test_rotate_without_a_log_reports_failure(self):
        self.assertFalse(self.audit.rotate(self.path.with_name("audit.log.1")))

    def test_concurrent_first_calls_write_each_line_once(self):
        # All threads start before the file exists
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


class TestRotationWithSeveralProcesses(unittest.TestCase):
    WRITERS = 4
    COUNT = 100

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.path = self.home / "audit.log"
        self.archive = self.home / "audit.log.1"
        self.gate = self.home / "gate"

    def start_writers(self, gate):
        processes = [subprocess.Popen([sys.executable, "-c", WRITER, str(self.path), f"w{index}", str(self.COUNT), gate],
                                      cwd=FACADE_DIR) for index in range(self.WRITERS)]
        for process in processes:
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)
        return processes

    def expected(self, phase):
        return sorted(f"w{writer}-{phase}-{index}" for writer in range(self.WRITERS) for index in range(self.COUNT))

    def test_every_line_after_a_rotation_is_in_the_active_file(self):
        # The writers stay alive across the rotation, as an MCP session does
        processes = self.start_writers(str(self.gate))
        wait_until(lambda: all((self.home / f"gate.w{index}").exists() for index in range(self.WRITERS)))
        os.rename(self.path, self.archive)
        self.gate.write_text("", encoding="utf-8")
        self.assertEqual([process.wait(timeout=60) for process in processes], [0] * self.WRITERS)
        # Sorted lists, not sets: a duplicated line fails the comparison as well as a missing one
        self.assertEqual(sorted(read_tools(self.archive)), self.expected("before"))
        self.assertEqual(sorted(read_tools(self.path)), self.expected("after"))

    def test_rotation_while_writing_loses_and_duplicates_nothing(self):
        processes = self.start_writers("")
        wait_until(lambda: self.path.exists() and self.path.stat().st_size > 0)
        self.assertTrue(AuditLog(self.path).rotate(self.archive))
        self.assertEqual([process.wait(timeout=60) for process in processes], [0] * self.WRITERS)
        written = read_tools(self.archive) + (read_tools(self.path) if self.path.exists() else [])
        self.assertEqual(sorted(written), sorted(self.expected("before") + self.expected("after")))


class TestAuditLogUnavailable(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_returns_false_instead_of_raising(self):
        # The path is a directory, so it can never be opened as a file
        blocked = Path(self.tmp.name) / "audit.log"
        blocked.mkdir()
        audit = AuditLog(blocked)
        self.assertFalse(audit.record("a", RESULT_OK))
        self.assertFalse(audit.record("a", RESULT_OK))

    def test_recovers_once_the_file_can_be_opened(self):
        blocker = Path(self.tmp.name) / "home"
        blocker.write_text("a file where the directory should be", encoding="utf-8")
        audit = AuditLog(blocker / "audit.log")
        self.assertFalse(audit.record("a", RESULT_OK))
        blocker.unlink()
        self.assertTrue(audit.record("b", RESULT_OK))
        self.assertEqual(len((blocker / "audit.log").read_text(encoding="utf-8").splitlines()), 1)
