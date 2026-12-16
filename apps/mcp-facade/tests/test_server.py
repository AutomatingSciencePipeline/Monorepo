import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

from glados_mcp import errors
from glados_mcp.audit import AuditLog
from glados_mcp.rest import AGENT_FIELD, AUDIT_HEALTH_ROUTE, TransportError
from glados_mcp.server import TOOL_NAMES, _guarded, build_server
from tests.test_rest import FakeTransport, make_client

HEALTHY = (200, {"success": True, "healthy": True})
UNHEALTHY = (503, {"success": True, "healthy": False})


class AuditCase(unittest.TestCase):
    """Gives each test an audit log in a temporary directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.audit_path = Path(tmp.name) / "audit.log"
        self.audit = AuditLog(self.audit_path)

    def audit_lines(self):
        if not self.audit_path.exists():
            return []
        return [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines()]

    def audit_results(self):
        return [(line["tool"], line["result"], line["error_code"]) for line in self.audit_lines()]


# S-4: every argument a tool may take. Each is matched against a fixed pattern before use; none is a
# filesystem path, a URL or a route. A new argument name has to be added here on purpose.
ALLOWED_ARGUMENTS = {"exp_id", "title", "bundle", "file_id"}


class TestServer(AuditCase):
    def list_tools(self):
        server = build_server(make_client(FakeTransport()), self.audit, self.audit_path.parent / "outbox")
        return asyncio.run(server.list_tools())

    def test_tool_registry_is_exactly_the_allowlist(self):
        self.assertEqual(sorted(tool.name for tool in self.list_tools()), sorted(TOOL_NAMES))
        self.assertEqual(len(set(TOOL_NAMES)), len(TOOL_NAMES))

    def test_tools_take_only_known_string_arguments(self):
        for tool in self.list_tools():
            properties = tool.input_schema["properties"]
            self.assertTrue(properties, tool.name)
            self.assertLessEqual(set(properties), ALLOWED_ARGUMENTS, tool.name)
            for name, schema in properties.items():
                self.assertEqual(schema["type"], "string", f"{tool.name}.{name}")
            self.assertEqual(sorted(tool.input_schema.get("required", [])), sorted(properties), tool.name)

    def test_only_read_tools_are_marked_read_only(self):
        read_only = {tool.name for tool in self.list_tools() if tool.annotations.read_only_hint}
        self.assertEqual(read_only, {"get_experiment_status", "list_experiments"})


class TestSchemaRefusals(AuditCase):
    """Calls the SDK refuses before the tool function, and so before `_guarded`, runs."""

    def setUp(self):
        super().setUp()
        self.transport = FakeTransport()
        self.server = build_server(make_client(self.transport), self.audit, self.audit_path.parent / "outbox")

    def call(self, name, arguments):
        return asyncio.run(self.server.call_tool(name, arguments))

    def test_wrong_type_is_recorded_once_and_sends_nothing(self):
        with self.assertRaises(ToolError):
            self.call("get_experiment_status", {"exp_id": 123456})
        self.assertEqual(self.audit_results(), [("get_experiment_status", "error", "INVALID_ARGUMENT")])
        self.assertEqual(self.transport.calls, [])
        # S-5: the rejected value is not in the audit log
        self.assertNotIn("123456", self.audit_path.read_text(encoding="utf-8"))

    def test_missing_argument_is_recorded_once(self):
        with self.assertRaises(ToolError):
            self.call("list_experiments", {})
        self.assertEqual(self.audit_results(), [("list_experiments", "error", "INVALID_ARGUMENT")])
        self.assertEqual(self.transport.calls, [])

    def test_unknown_tool_name_is_not_written(self):
        with self.assertRaises(ToolError):
            self.call("SECRET-NAME-FROM-CALLER", {})
        self.assertEqual(self.audit_lines(), [])

    def test_call_that_reaches_the_tool_is_not_recorded_twice(self):
        # An id of the right type but the wrong form is refused by the tool itself, inside `_guarded`
        self.call("get_experiment_status", {"exp_id": "not-an-id"})
        self.assertEqual(self.audit_results(), [("get_experiment_status", "error", "INVALID_ARGUMENT")])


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
        client = make_client(FakeTransport(HEALTHY))
        self.assertEqual(_guarded(self.audit, "mutate", mutate, client, mutating=True), {"ok": True})
        self.assertEqual(seen, [[("mutate", "started", None)]])
        self.assertEqual(self.audit_results(), [("mutate", "started", None), ("mutate", "ok", None)])

    def test_result_content_never_reaches_the_audit_log(self):
        def leaky(_client):
            return {"ok": False, "error": "upstream said: SECRET-RESULT-BYTES", "detail": "SECRET-RESULT-BYTES"}
        _guarded(self.audit, "leaky", leaky, None)
        self.assertEqual(self.audit_results(), [("leaky", "error", "UPSTREAM_ERROR")])
        self.assertNotIn("SECRET-RESULT-BYTES", self.audit_path.read_text(encoding="utf-8"))


class TestRemoteAuditHealthGate(AuditCase):
    """S-8: GLADOS is asked whether it can write its audit log before every state-changing tool."""

    def run_mutating(self, *outcomes):
        transport = FakeTransport(*outcomes)
        calls = []

        def mutate(_client):
            calls.append(1)
            return {"ok": True}
        result = _guarded(self.audit, "mutate", mutate, make_client(transport), mutating=True)
        return result, calls, transport

    def test_healthy_audit_log_lets_the_tool_run(self):
        result, calls, transport = self.run_mutating(HEALTHY)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(calls, [1])
        url, payload, _ = transport.calls[0]
        self.assertTrue(url.endswith(AUDIT_HEALTH_ROUTE))
        # The check itself changes nothing, so it does not carry the agent marker
        self.assertNotIn(AGENT_FIELD, payload)

    def test_unhealthy_audit_log_refuses_with_degraded_and_never_runs_the_tool(self):
        with self.assertLogs("glados_mcp.server", level="WARNING") as logs:
            result, calls, transport = self.run_mutating(UNHEALTHY)
        self.assertEqual(result, {"ok": False, "error": "DEGRADED"})
        self.assertEqual(calls, [])
        self.assertEqual(len(transport.calls), 1)
        self.assertIn("DEGRADED", logs.output[0])
        self.assertEqual(self.audit_results(), [("mutate", "started", None), ("mutate", "error", "DEGRADED")])

    def test_anything_but_an_explicit_healthy_answer_fails_closed(self):
        for outcome in [(200, {"success": True}), (200, {"healthy": "true"}), (200, b"not json"),
                        (404, {"error": "no route"}), (500, {}), (503, b"proxy error page")]:
            with self.subTest(outcome=outcome):
                with self.assertLogs("glados_mcp.server", level="WARNING"):
                    result, calls, _ = self.run_mutating(outcome)
                self.assertEqual(result, {"ok": False, "error": "DEGRADED"})
                self.assertEqual(calls, [])

    def test_unreachable_glados_is_unavailable(self):
        # The check is idempotent, so it is retried after transport failures like a read
        with self.assertLogs("glados_mcp.server", level="WARNING"):
            result, calls, transport = self.run_mutating(TransportError(), TransportError(), TransportError())
        self.assertEqual(result, {"ok": False, "error": "UNAVAILABLE"})
        self.assertEqual(calls, [])
        self.assertEqual(len(transport.calls), 3)

    def test_rejected_token_is_auth_failed(self):
        with self.assertLogs("glados_mcp.server", level="WARNING"):
            result, calls, _ = self.run_mutating((401, {"success": False, "error": "auth_error"}))
        self.assertEqual(result, {"ok": False, "error": "AUTH_FAILED"})
        self.assertEqual(calls, [])

    def test_read_tools_do_not_check(self):
        transport = FakeTransport()
        result = _guarded(self.audit, "reader", lambda _client: {"ok": True}, make_client(transport))
        self.assertEqual(result, {"ok": True})
        self.assertEqual(transport.calls, [])


class TestGuardedWithoutAuditLog(unittest.TestCase):
    """The audit log path is a directory, so no line can ever be written."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        blocked = Path(tmp.name) / "audit.log"
        blocked.mkdir()
        self.audit = AuditLog(blocked)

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
