import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from glados_mcp import errors
from glados_mcp.audit import AuditLog
from glados_mcp.server import TOOL_NAMES, _guarded, build_server
from tests.test_rest import FakeTransport, make_client


class AuditCase(unittest.TestCase):
    """Gives each test an audit log in a temporary directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.audit_path = Path(tmp.name) / "audit.log"
        self.audit = AuditLog(self.audit_path)
        self.addCleanup(self.audit.close)

    def audit_lines(self):
        if not self.audit_path.exists():
            return []
        return [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines()]

    def audit_results(self):
        return [(line["tool"], line["result"], line["error_code"]) for line in self.audit_lines()]


class TestServer(AuditCase):
    def test_tool_registry_is_exactly_the_allowlist(self):
        tools = asyncio.run(build_server(make_client(FakeTransport()), self.audit).list_tools())
        self.assertEqual(sorted(tool.name for tool in tools), sorted(TOOL_NAMES))

    def test_tools_take_only_simple_string_arguments(self):
        # S-4: no free-form paths, URLs or endpoint specifiers beyond the declared string argument
        tools = asyncio.run(build_server(make_client(FakeTransport()), self.audit).list_tools())
        for tool in tools:
            properties = tool.input_schema["properties"]
            self.assertEqual(len(properties), 1, tool.name)
            self.assertEqual(next(iter(properties.values()))["type"], "string", tool.name)


class TestGuarded(AuditCase):
    def test_unexpected_exception_becomes_fixed_error(self):
        def explode(_client, _arg):
            raise RuntimeError("secret internal detail")
        with self.assertLogs("glados_mcp.server", level="WARNING") as logs:
            result = _guarded(self.audit, "explode", explode, None, "secret argument")
        self.assertEqual(result, {"ok": False, "error": "UPSTREAM_ERROR"})
        # S-5: the log names the tool but carries neither the argument nor the exception text
        self.assertEqual(len(logs.output), 1)
        self.assertIn("explode", logs.output[0])
        self.assertNotIn("secret", logs.output[0])
        self.assertEqual(self.audit_results(), [("explode", "error", "UPSTREAM_ERROR")])
        self.assertNotIn("secret", self.audit_path.read_text(encoding="utf-8"))

    def test_passes_every_argument(self):
        def join(_client, first, second):
            return {"ok": True, "joined": first + second}
        self.assertEqual(_guarded(self.audit, "join", join, None, "a", "b"), {"ok": True, "joined": "ab"})

    def test_read_tool_writes_one_line_per_call(self):
        _guarded(self.audit, "reader", lambda _client: {"ok": True, "status": "RUNNING"}, None)
        _guarded(self.audit, "reader", lambda _client: errors.error_result(errors.NOT_FOUND), None)
        self.assertEqual(self.audit_results(), [("reader", "ok", None), ("reader", "error", "NOT_FOUND")])

    def test_mutating_tool_is_recorded_before_it_runs(self):
        seen = []

        def mutate(_client):
            seen.append(self.audit_results())
            return {"ok": True}
        self.assertEqual(_guarded(self.audit, "mutate", mutate, None, mutating=True), {"ok": True})
        self.assertEqual(seen, [[("mutate", "started", None)]])
        self.assertEqual(self.audit_results(), [("mutate", "started", None), ("mutate", "ok", None)])

    def test_result_content_never_reaches_the_audit_log(self):
        def leaky(_client):
            return {"ok": False, "error": "upstream said: SECRET-RESULT-BYTES", "detail": "SECRET-RESULT-BYTES"}
        _guarded(self.audit, "leaky", leaky, None)
        self.assertEqual(self.audit_results(), [("leaky", "error", "UPSTREAM_ERROR")])
        self.assertNotIn("SECRET-RESULT-BYTES", self.audit_path.read_text(encoding="utf-8"))


class TestGuardedWithoutAuditLog(unittest.TestCase):
    """The audit log path is a directory, so no line can ever be written."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.audit = AuditLog(Path(tmp.name))

    def test_mutating_tool_is_refused_and_does_not_run(self):
        calls = []
        with self.assertLogs("glados_mcp.server", level="WARNING"):
            result = _guarded(self.audit, "mutate", lambda _client: calls.append(1), None, mutating=True)
        self.assertEqual(result, {"ok": False, "error": "UNAVAILABLE"})
        self.assertEqual(calls, [])

    def test_read_tool_still_works(self):
        with self.assertLogs("glados_mcp.server", level="WARNING"):
            result = _guarded(self.audit, "reader", lambda _client: {"ok": True, "status": "RUNNING"}, None)
        self.assertEqual(result, {"ok": True, "status": "RUNNING"})
