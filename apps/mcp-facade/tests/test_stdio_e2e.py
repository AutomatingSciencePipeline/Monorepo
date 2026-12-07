"""End to end: a real MCP client launches the facade over stdio, which calls a fake GLADOS server."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client

from glados_mcp.token_store import save_token
from tests import fake_glados

FACADE_DIR = Path(__file__).resolve().parent.parent
DOWNLOADS = (
    ("fetch_results", "/api/cli/downloadResult", "results", "results.csv"),
    ("fetch_logs", "/api/cli/downloadLogs", "logs", "logs.txt"),
    ("fetch_zip", "/api/cli/downloadZip", "zip", "project.zip"),
)
DOWNLOAD_NAMES = {name for name, _, _, _ in DOWNLOADS}


async def _run_session(base_url: str, token_file: Path, calls, overrides):
    env = get_default_environment()
    env.update({"GLADOS_BASE_URL": base_url, "GLADOS_MCP_TOKEN_FILE": str(token_file),
                "GLADOS_MCP_HOME": str(token_file.parent), **overrides})
    params = StdioServerParameters(command=sys.executable, args=["-m", "glados_mcp", "serve"], env=env,
                                   cwd=str(FACADE_DIR))
    with (token_file.parent / "stderr.txt").open("w", encoding="utf-8") as errlog:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                results = [await session.call_tool(name, args) for name, args in calls]
    return listed.tools, results


class TestStdioEndToEnd(unittest.TestCase):
    def setUp(self):
        self.server, self.base_url = fake_glados.start()
        self._tmp = tempfile.TemporaryDirectory()
        self.token_file = Path(self._tmp.name) / "mcp_token"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _run(self, calls, **overrides):
        tools, results = asyncio.run(asyncio.wait_for(
            _run_session(self.base_url, self.token_file, calls, overrides), timeout=60))
        # Check both MCP content representations and the entire subprocess diagnostic stream.
        diagnostics = (self.token_file.parent / "stderr.txt").read_text(encoding="utf-8")
        audit_file = self.token_file.parent / "audit.log"
        if audit_file.exists():
            diagnostics += audit_file.read_text(encoding="utf-8")
        for (name, _), result in zip(calls, results, strict=True):
            diagnostics += result.model_dump_json()
            if name in DOWNLOAD_NAMES:
                with self.subTest(tool=name):
                    payload = result.structured_content
                    self.assertIsInstance(payload, dict)
                    self.assertIs(result.is_error, not payload["ok"])
                    self.assertEqual([item.type for item in result.content], ["text"])
                    self.assertEqual(json.loads(result.content[0].text), payload)
        for private in (fake_glados.VALID_TOKEN, fake_glados.SHARED_TOKEN, fake_glados.UNSHARED_TOKEN,
                        "PRIVATE-CSV-CONTENT", "PRIVATE-LOG-CONTENT", "PRIVATE-ZIP-CONTENT",
                        self.token_file.parent.name):
            self.assertNotIn(private, diagnostics)
        return tools, [result.structured_content for result in results]

    def test_full_round_trip(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        tools, results = self._run([
            ("list_experiments", {"title": "*"}),
            ("get_experiment_status", {"exp_id": fake_glados.KNOWN_EXP_ID}),
            ("get_experiment_status", {"exp_id": "f" * 24}),
            ("get_experiment_status", {"exp_id": "not-an-id"}),
        ])
        self.assertEqual(sorted(tool.name for tool in tools),
                         ["fetch_logs", "fetch_results", "fetch_zip", "get_experiment_status", "list_experiments"])
        for tool in tools:
            if tool.name in DOWNLOAD_NAMES:
                with self.subTest(tool=tool.name):
                    self.assertIsInstance(tool.output_schema, dict)
                    self.assertEqual(tool.output_schema.get("type"), "object")
        listed, status, missing, invalid = results
        self.assertEqual(listed, {"ok": True, "experiments": [{
            "id": fake_glados.KNOWN_EXP_ID, "name": "addNums sweep", "status": "COMPLETED",
            "started_on": 1760000000000, "current_permutation": 100, "total_permutations": 100}]})
        self.assertEqual(status, {"ok": True, "status": "COMPLETED", "current_permutation": 100,
                                  "total_permutations": 100})
        self.assertEqual(missing, {"ok": False, "error": "NOT_FOUND"})
        self.assertEqual(invalid, {"ok": False, "error": "INVALID_ARGUMENT"})

    def test_wrong_token_and_no_token(self):
        calls = [("list_experiments", {"title": "*"}), ("fetch_logs", {"exp_id": fake_glados.KNOWN_EXP_ID})]
        save_token("wrong-token", self.token_file)
        _, wrong = self._run(calls)
        self.assertEqual(wrong, [{"ok": False, "error": "AUTH_FAILED"}] * 2)

        self.token_file.unlink()
        self.server.requests.clear()
        _, missing = self._run(calls)
        self.assertEqual(missing, [{"ok": False, "error": "NOT_LOGGED_IN"}] * 2)
        self.assertEqual(self.server.requests, [])

    def test_owner_and_shared_download_each_artifact(self):
        exp_id = fake_glados.KNOWN_EXP_ID
        for token in (fake_glados.VALID_TOKEN, fake_glados.SHARED_TOKEN):
            with self.subTest(token=token):
                save_token(token, self.token_file)
                self.server.requests.clear()
                calls = [(name, {"exp_id": exp_id}) for name, _, _, _ in DOWNLOADS]
                calls.append(("fetch_results", {"exp_id": "f" * 24}))
                _, results = self._run(calls)
                self.assertEqual(results.pop(), {"ok": False, "error": "NOT_FOUND"})
                self.assertEqual(len(self.server.requests), len(calls))
                for result, request, (_, route, artifact, filename) in zip(results, self.server.requests, DOWNLOADS):
                    body = self.server.downloads[route]
                    self.assertEqual(result, {"ok": True, "exp_id": exp_id, "artifact": artifact, "bytes": len(body)})
                    self.assertEqual((self.token_file.parent / "handoff" / exp_id / filename).read_bytes(), body)
                    self.assertEqual(request, (route, {"expID": exp_id, "token": token}, {}))

    def test_unshared_missing_and_invalid_downloads(self):
        save_token(fake_glados.UNSHARED_TOKEN, self.token_file)
        calls = [(name, {"exp_id": fake_glados.KNOWN_EXP_ID}) for name, _, _, _ in DOWNLOADS]
        calls.extend([("fetch_results", {"exp_id": "f" * 24}), ("fetch_zip", {"exp_id": "bad-id"})])
        _, results = self._run(calls)
        self.assertEqual(results, [{"ok": False, "error": "NOT_FOUND"}] * 4
                         + [{"ok": False, "error": "INVALID_ARGUMENT"}])
        self.assertEqual(len(self.server.requests), 4)
        self.assertFalse(any(path.is_file() for path in (self.token_file.parent / "handoff").rglob("*")))

    def _set_download_sizes(self, size):
        self.server.downloads["/api/cli/downloadResult"] = b"x" * size
        self.server.downloads["/api/cli/downloadLogs"] = b"x" * size
        member_size = size - len(fake_glados.result_archive(b""))
        self.server.downloads["/api/cli/downloadZip"] = fake_glados.result_archive(b"x" * member_size)

    def test_default_decimal_size_limit(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        exp_id = fake_glados.KNOWN_EXP_ID
        self.server.downloads["/api/cli/downloadResult"] = b"x" * 10_000_000
        self.server.downloads["/api/cli/downloadLogs"] = b"x" * 10_000_001
        _, (csv, log) = self._run([("fetch_results", {"exp_id": exp_id}), ("fetch_logs", {"exp_id": exp_id})])
        self.assertEqual(csv, {"ok": True, "exp_id": exp_id, "artifact": "results", "bytes": 10_000_000})
        self.assertEqual(log, {"ok": False, "error": "TOO_LARGE"})
        self.assertFalse((self.token_file.parent / "handoff" / exp_id / "logs.txt").exists())

    def test_all_downloads_honor_configured_limit(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        exp_id = fake_glados.KNOWN_EXP_ID
        calls = [(name, {"exp_id": exp_id}) for name, _, _, _ in DOWNLOADS]
        self._set_download_sizes(1_000_000)
        _, results = self._run(calls, GLADOS_MCP_MAX_DOWNLOAD_MB="1")
        self.assertEqual(results, [{"ok": True, "exp_id": exp_id, "artifact": artifact, "bytes": 1_000_000}
                                   for _, _, artifact, _ in DOWNLOADS])
        self._set_download_sizes(1_000_001)
        _, results = self._run(calls, GLADOS_MCP_MAX_DOWNLOAD_MB="1")
        self.assertEqual(results, [{"ok": False, "error": "TOO_LARGE"}] * 3)
        for _, _, _, filename in DOWNLOADS:
            self.assertEqual((self.token_file.parent / "handoff" / exp_id / filename).stat().st_size, 1_000_000)

    def test_failed_redownload_preserves_previous_result(self):
        exp_id = fake_glados.KNOWN_EXP_ID
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        route = "/api/cli/downloadResult"
        previous = self.server.downloads[route]
        call = [("fetch_results", {"exp_id": exp_id})]
        _, (first,) = self._run(call)
        self.assertTrue(first["ok"])
        # The remote response contains the credential after an otherwise valid chunk.
        self.server.downloads[route] = b"x" * 100_000 + fake_glados.VALID_TOKEN.encode()
        _, (failure,) = self._run(call)
        self.assertEqual(failure, {"ok": False, "error": "UPSTREAM_ERROR"})
        experiment_dir = self.token_file.parent / "handoff" / exp_id
        destination = experiment_dir / "results.csv"
        self.assertEqual(list(experiment_dir.iterdir()), [destination])
        self.assertEqual(destination.read_bytes(), previous)
        self.server.downloads[route] = previous + b"2,0\r\n"
        _, (retry,) = self._run(call)
        self.assertTrue(retry["ok"])
        self.assertEqual(destination.read_bytes(), self.server.downloads[route])
