"""End to end: a real MCP client launches the facade over stdio, which calls a fake GLADOS server."""
import asyncio
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client

from glados_mcp.token_store import save_token
from tests import fake_glados

FACADE_DIR = Path(__file__).resolve().parent.parent


async def _run_session(base_url: str, token_file: Path, calls):
    env = get_default_environment()
    # GLADOS_MCP_HOME keeps the audit log of a test run out of the real ~/.glados
    env.update({"GLADOS_BASE_URL": base_url, "GLADOS_MCP_TOKEN_FILE": str(token_file),
                "GLADOS_MCP_HOME": str(token_file.parent)})
    params = StdioServerParameters(command=sys.executable, args=["-m", "glados_mcp", "serve"], env=env,
                                   cwd=str(FACADE_DIR))
    with open(os.devnull, "w", encoding="utf-8") as errlog:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                results = [await session.call_tool(name, args) for name, args in calls]
    return sorted(tool.name for tool in listed.tools), [r.structured_content for r in results]


class TestStdioEndToEnd(unittest.TestCase):
    def setUp(self):
        self.server, self.base_url = fake_glados.start()
        self._tmp = tempfile.TemporaryDirectory()
        self.token_file = Path(self._tmp.name) / "mcp_token"

    def tearDown(self):
        self.server.shutdown()
        self._tmp.cleanup()

    def _run(self, calls):
        return asyncio.run(asyncio.wait_for(_run_session(self.base_url, self.token_file, calls), timeout=60))

    def test_full_round_trip(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        names, results = self._run([
            ("list_experiments", {"title": "*"}),
            ("get_experiment_status", {"exp_id": fake_glados.KNOWN_EXP_ID}),
            ("get_experiment_status", {"exp_id": "f" * 24}),
            ("get_experiment_status", {"exp_id": "not-an-id"}),
        ])
        self.assertEqual(names, ["cancel_experiment", "get_experiment_status", "list_experiments",
                                 "start_experiment", "submit_experiment", "upload_bundle_file"])
        listed, status, missing, invalid = results
        self.assertEqual(listed, {"ok": True, "experiments": [{
            "id": fake_glados.KNOWN_EXP_ID, "name": "addNums sweep", "status": "COMPLETED",
            "started_on": 1760000000000, "current_permutation": 100, "total_permutations": 100}]})
        self.assertEqual(status, {"ok": True, "status": "COMPLETED", "current_permutation": 100,
                                  "total_permutations": 100})
        self.assertEqual(missing, {"ok": False, "error": "NOT_FOUND"})
        self.assertEqual(invalid, {"ok": False, "error": "INVALID_ARGUMENT"})

        # One audit line per call, including the refusal that never reached GLADOS
        audit_text = (self.token_file.parent / "audit.log").read_text(encoding="utf-8")
        lines = [json.loads(line) for line in audit_text.splitlines()]
        self.assertEqual([(line["tool"], line["result"], line["error_code"]) for line in lines], [
            ("list_experiments", "ok", None),
            ("get_experiment_status", "ok", None),
            ("get_experiment_status", "error", "NOT_FOUND"),
            ("get_experiment_status", "error", "INVALID_ARGUMENT"),
        ])
        # S-5: neither the token nor anything GLADOS returned is in the audit log
        for leaked in (fake_glados.VALID_TOKEN, fake_glados.KNOWN_EXP_ID, "addNums sweep", "COMPLETED"):
            self.assertNotIn(leaked, audit_text)

    def test_schema_refusals_are_audited_once_and_send_nothing(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        calls = [
            ("get_experiment_status", {"exp_id": 123456}),
            ("get_experiment_status", {}),
            ("list_experiments", {"title": ["*"]}),
            ("submit_experiment", {"bundle": "demo"}),
            ("cancel_experiment", {"exp_id": 123456}),
            # This one has the right type, so the tool itself refuses it; it must still be one line
            ("get_experiment_status", {"exp_id": "not-an-id"}),
        ]
        _, results = self._run(calls)
        self.assertEqual(results[-1], {"ok": False, "error": "INVALID_ARGUMENT"})
        self.assertEqual(self.server.requests, [])

        audit_text = (self.token_file.parent / "audit.log").read_text(encoding="utf-8")
        lines = [json.loads(line) for line in audit_text.splitlines()]
        self.assertEqual([(line["tool"], line["result"], line["error_code"]) for line in lines],
                         [(name, "error", "INVALID_ARGUMENT") for name, _ in calls])
        self.assertNotIn("123456", audit_text)

    def test_cancel_round_trip(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        _, results = self._run([
            ("get_experiment_status", {"exp_id": fake_glados.RUNNING_EXP_ID}),
            ("cancel_experiment", {"exp_id": fake_glados.RUNNING_EXP_ID}),
            ("cancel_experiment", {"exp_id": fake_glados.RUNNING_EXP_ID}),
            ("get_experiment_status", {"exp_id": fake_glados.RUNNING_EXP_ID}),
            ("cancel_experiment", {"exp_id": fake_glados.KNOWN_EXP_ID}),
            ("cancel_experiment", {"exp_id": "not-an-id"}),
        ])
        before, first, second, after, finished, invalid = results
        self.assertEqual(before["status"], "RUNNING")
        self.assertEqual(first, {"ok": True, "outcome": "cancel_requested", "status": "CANCELLED"})
        self.assertEqual(second, {"ok": True, "outcome": "already_cancelled", "status": "CANCELLED"})
        self.assertEqual(after["status"], "CANCELLED")
        self.assertEqual(finished, {"ok": False, "error": "NOT_CANCELLABLE"})
        self.assertEqual(invalid, {"ok": False, "error": "INVALID_ARGUMENT"})

        # A state-changing tool leaves a "started" line before it runs and an outcome line after
        audit_text = (self.token_file.parent / "audit.log").read_text(encoding="utf-8")
        lines = [json.loads(line) for line in audit_text.splitlines()]
        cancel_lines = [(line["result"], line["error_code"]) for line in lines if line["tool"] == "cancel_experiment"]
        self.assertEqual(cancel_lines, [
            ("started", None), ("ok", None),
            ("started", None), ("ok", None),
            ("started", None), ("error", "NOT_CANCELLABLE"),
            ("started", None), ("error", "INVALID_ARGUMENT"),
        ])
        self.assertNotIn(fake_glados.VALID_TOKEN, audit_text)
        self.assertNotIn(fake_glados.RUNNING_EXP_ID, audit_text)

    def test_submit_round_trip(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        executable, experiment_yaml = bytes(range(256)), b"name: addNums sweep\n"
        bundle_dir = self.token_file.parent / "outbox" / "demo"
        bundle_dir.mkdir(parents=True)
        (bundle_dir / "addNums.py").write_bytes(executable)
        (bundle_dir / "experiment.yaml").write_bytes(experiment_yaml)

        _, (uploaded, traversal, missing) = self._run([
            ("upload_bundle_file", {"bundle": "demo"}),
            ("upload_bundle_file", {"bundle": "../../etc"}),
            ("upload_bundle_file", {"bundle": "nothing-here"}),
        ])
        self.assertEqual(uploaded, {"ok": True, "file_id": uploaded["file_id"], "reused": False})
        self.assertEqual(traversal, {"ok": False, "error": "INVALID_ARGUMENT"})
        self.assertEqual(missing, {"ok": False, "error": "BUNDLE_NOT_FOUND"})

        _, (submitted, listed) = self._run([
            ("submit_experiment", {"bundle": "demo", "file_id": uploaded["file_id"]}),
            ("list_experiments", {"title": "*"}),
        ])
        self.assertEqual(submitted, {"ok": True, "exp_id": submitted["exp_id"]})
        self.assertTrue(listed["ok"])

        exp_id = {"exp_id": submitted["exp_id"]}
        _, (created, started, running, cancelled) = self._run([
            ("get_experiment_status", exp_id),
            ("start_experiment", exp_id),
            ("get_experiment_status", exp_id),
            ("cancel_experiment", exp_id),
        ])
        self.assertEqual(created["status"], "CREATED")
        self.assertEqual(started, {"ok": True})
        self.assertEqual(running["status"], "RUNNING")
        self.assertEqual(cancelled, {"ok": True, "outcome": "cancel_requested", "status": "CANCELLED"})
        self.assertEqual(self.server.started, [submitted["exp_id"]])
        self.assertEqual(self.server.submissions, {submitted["exp_id"]: (uploaded["file_id"], experiment_yaml)})
        self.assertEqual(self.server.uploads[hashlib.sha256(executable).hexdigest()][2], executable)

        # S-5: the audit log has a line per call and none of the file names, ids or contents
        audit_text = (self.token_file.parent / "audit.log").read_text(encoding="utf-8")
        lines = [json.loads(line) for line in audit_text.splitlines()]
        self.assertEqual([(line["tool"], line["result"], line["error_code"]) for line in lines], [
            ("upload_bundle_file", "started", None), ("upload_bundle_file", "ok", None),
            ("upload_bundle_file", "started", None), ("upload_bundle_file", "error", "INVALID_ARGUMENT"),
            ("upload_bundle_file", "started", None), ("upload_bundle_file", "error", "BUNDLE_NOT_FOUND"),
            ("submit_experiment", "started", None), ("submit_experiment", "ok", None),
            ("list_experiments", "ok", None),
            ("get_experiment_status", "ok", None),
            ("start_experiment", "started", None), ("start_experiment", "ok", None),
            ("get_experiment_status", "ok", None),
            ("cancel_experiment", "started", None), ("cancel_experiment", "ok", None),
        ])
        for leaked in (fake_glados.VALID_TOKEN, "demo", "addNums", uploaded["file_id"], submitted["exp_id"],
                       str(self.token_file.parent)):
            self.assertNotIn(leaked, audit_text)

    def test_audit_log_down_refuses_every_change_and_keeps_reads(self):
        """Failure injection (S-8): with GLADOS's audit log down, no state-changing route is called."""
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        bundle_dir = self.token_file.parent / "outbox" / "demo"
        bundle_dir.mkdir(parents=True)
        (bundle_dir / "addNums.py").write_bytes(b"print(1)\n")
        (bundle_dir / "experiment.yaml").write_bytes(b"name: addNums sweep\n")
        self.server.audit_healthy = False

        _, results = self._run([
            ("upload_bundle_file", {"bundle": "demo"}),
            ("submit_experiment", {"bundle": "demo", "file_id": "c0ffee0000000000000000aa"}),
            ("start_experiment", {"exp_id": fake_glados.KNOWN_EXP_ID}),
            ("cancel_experiment", {"exp_id": fake_glados.RUNNING_EXP_ID}),
            ("get_experiment_status", {"exp_id": fake_glados.RUNNING_EXP_ID}),
            ("list_experiments", {"title": "*"}),
        ])
        upload, submit, start, cancel, status, listed = results
        for refused in (upload, submit, start, cancel):
            self.assertEqual(refused, {"ok": False, "error": "DEGRADED"})
        self.assertEqual(status["status"], "RUNNING")
        self.assertTrue(listed["ok"])

        # Only the health check and the two reads reached GLADOS; no state-changing route was called
        paths = [request.path for request in self.server.requests]
        self.assertEqual(paths, [fake_glados.AUDIT_HEALTH_ROUTE] * 4 + ["/api/cli/status", "/api/cli/queryExp"])
        self.assertEqual((self.server.uploads, self.server.submissions, self.server.started, self.server.cancelled),
                         ({}, {}, [], set()))

        # The local audit log records each refused attempt
        audit_text = (self.token_file.parent / "audit.log").read_text(encoding="utf-8")
        lines = [json.loads(line) for line in audit_text.splitlines()]
        self.assertEqual([(line["tool"], line["result"], line["error_code"]) for line in lines], [
            ("upload_bundle_file", "started", None), ("upload_bundle_file", "error", "DEGRADED"),
            ("submit_experiment", "started", None), ("submit_experiment", "error", "DEGRADED"),
            ("start_experiment", "started", None), ("start_experiment", "error", "DEGRADED"),
            ("cancel_experiment", "started", None), ("cancel_experiment", "error", "DEGRADED"),
            ("get_experiment_status", "ok", None),
            ("list_experiments", "ok", None),
        ])

        # Once the audit log is back, changes go through again
        self.server.audit_healthy = True
        _, (cancelled,) = self._run([("cancel_experiment", {"exp_id": fake_glados.RUNNING_EXP_ID})])
        self.assertEqual(cancelled, {"ok": True, "outcome": "cancel_requested", "status": "CANCELLED"})

    def test_wrong_token_and_no_token(self):
        save_token("wrong-token", self.token_file)
        _, (wrong,) = self._run([("list_experiments", {"title": "*"})])
        self.assertEqual(wrong, {"ok": False, "error": "AUTH_FAILED"})

        self.token_file.unlink()
        _, (missing,) = self._run([("list_experiments", {"title": "*"})])
        self.assertEqual(missing, {"ok": False, "error": "NOT_LOGGED_IN"})
