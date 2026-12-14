"""End to end: a real MCP client launches the facade over stdio, which calls a fake GLADOS server."""
import asyncio
import json
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client
from mcp.types import ElicitResult, InputRequiredResult

from glados_mcp.token_store import save_token
from tests import fake_glados

FACADE_DIR = Path(__file__).resolve().parent.parent
DOWNLOADS = (
    ("fetch_results", "/api/cli/downloadResult", "results", "results.csv"),
    ("fetch_logs", "/api/cli/downloadLogs", "logs", "logs.txt"),
    ("fetch_zip", "/api/cli/downloadZip", "zip", "project.zip"),
)
DOWNLOAD_NAMES = {name for name, _, _, _ in DOWNLOADS}


@asynccontextmanager
async def facade_session(base_url: str, token_file: Path, overrides, elicitation_callback):
    env = get_default_environment()
    env.update({"GLADOS_BASE_URL": base_url, "GLADOS_MCP_TOKEN_FILE": str(token_file),
                "GLADOS_MCP_HOME": str(token_file.parent), **overrides})
    params = StdioServerParameters(command=sys.executable, args=["-m", "glados_mcp", "serve"], env=env,
                                   cwd=str(FACADE_DIR))
    with (token_file.parent / "stderr.txt").open("w", encoding="utf-8") as errlog:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write, elicitation_callback=elicitation_callback) as session:
                yield session


async def _run_session(base_url, token_file, calls, overrides, elicitation_callback):
    async with facade_session(base_url, token_file, overrides, elicitation_callback) as session:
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

    def _run(self, calls, *, elicitation_callback=None, **overrides):
        tools, results = asyncio.run(asyncio.wait_for(
            _run_session(self.base_url, self.token_file, calls, overrides, elicitation_callback), timeout=60))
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
                         ["fetch_logs", "fetch_results", "fetch_zip", "get_experiment_status", "list_experiments",
                          "read_released"])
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
        self._set_download_sizes(1_000_001)
        calls = [(name, {"exp_id": fake_glados.KNOWN_EXP_ID}) for name, _, _, _ in DOWNLOADS]
        calls.extend([("fetch_results", {"exp_id": "f" * 24}), ("fetch_zip", {"exp_id": "bad-id"})])
        prompt = AsyncMock()
        _, results = self._run(calls, elicitation_callback=prompt, GLADOS_MCP_DOWNLOAD_WARNING_MB="1")
        self.assertEqual(results, [{"ok": False, "error": "NOT_FOUND"}] * 4
                         + [{"ok": False, "error": "INVALID_ARGUMENT"}])
        prompt.assert_not_awaited()
        self.assertEqual(len(self.server.requests), 4)
        self.assertFalse(any(path.is_file() for path in (self.token_file.parent / "handoff").rglob("*")))

    def _set_download_sizes(self, size):
        self.server.downloads["/api/cli/downloadResult"] = b"x" * size
        self.server.downloads["/api/cli/downloadLogs"] = b"x" * size
        member_size = size - len(fake_glados.result_archive(b""))
        self.server.downloads["/api/cli/downloadZip"] = fake_glados.result_archive(b"x" * member_size)

    def test_default_warning_only_above_50_decimal_mb(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        exp_id = fake_glados.KNOWN_EXP_ID
        self.server.downloads["/api/cli/downloadResult"] = b"x" * 50_000_000
        self.server.downloads["/api/cli/downloadLogs"] = b"y" * 50_000_001
        prompt = AsyncMock(return_value=ElicitResult(action="accept", content={"proceed": True}))
        calls = [("fetch_results", {"exp_id": exp_id}), ("fetch_logs", {"exp_id": exp_id})]
        _, (csv, log) = self._run(calls, elicitation_callback=prompt)
        self.assertEqual(csv, {"ok": True, "exp_id": exp_id, "artifact": "results", "bytes": 50_000_000})
        self.assertEqual(log, {"ok": True, "exp_id": exp_id, "artifact": "logs", "bytes": 50_000_001})
        prompt.assert_awaited_once()
        question = prompt.await_args.args[1]
        self.assertIn("This is a large file (50.0 MB). Would you like to proceed with the download?", question.message)
        self.assertIn("50,000,001 bytes", question.message)
        self.assertEqual(question.requested_schema["properties"]["proceed"]["type"], "boolean")
        self.assertEqual((self.token_file.parent / "handoff" / exp_id / "logs.txt").stat().st_size, 50_000_001)
        self.assertEqual([req.path for req in self.server.requests],
                         ["/api/cli/downloadResult", "/api/cli/downloadLogs"])

    def test_all_large_downloads_require_individual_confirmation(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        exp_id = fake_glados.KNOWN_EXP_ID
        calls = [(name, {"exp_id": exp_id}) for name, _, _, _ in DOWNLOADS]
        self._set_download_sizes(1_000_001)
        prompt = AsyncMock(return_value=ElicitResult(action="accept", content={"proceed": True}))
        _, results = self._run(calls, elicitation_callback=prompt, GLADOS_MCP_DOWNLOAD_WARNING_MB="1")
        self.assertEqual(results, [{"ok": True, "exp_id": exp_id, "artifact": artifact, "bytes": 1_000_001}
                                   for _, _, artifact, _ in DOWNLOADS])
        self.assertEqual(prompt.await_count, len(calls))
        directory = self.token_file.parent / "handoff" / exp_id
        completed = self.server.downloads.copy()
        for _, route, _, filename in DOWNLOADS:
            self.assertEqual((directory / filename).read_bytes(), completed[route])

        self._set_download_sizes(1_000_002)
        prompt = AsyncMock(side_effect=[ElicitResult(action="decline"), ElicitResult(action="cancel"),
                                        ElicitResult(action="accept", content={"proceed": False})])
        _, results = self._run(calls, elicitation_callback=prompt, GLADOS_MCP_DOWNLOAD_WARNING_MB="1")
        self.assertEqual(results, [{"ok": False, "error": "DOWNLOAD_CANCELLED"}] * 3)
        self.assertEqual(prompt.await_count, len(calls))
        self.assertEqual([req.path for req in self.server.requests], [route for _, route, _, _ in DOWNLOADS] * 2)
        self.assertEqual({f.name for f in directory.iterdir()}, {filename for _, _, _, filename in DOWNLOADS})
        for _, route, _, filename in DOWNLOADS:
            self.assertEqual((directory / filename).read_bytes(), completed[route])

    def test_unsupported_confirmation_stops_large_download(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        self.server.downloads["/api/cli/downloadLogs"] = b"x" * 2_500_000
        _, (result,) = self._run([("fetch_logs", {"exp_id": fake_glados.KNOWN_EXP_ID})],
                                 GLADOS_MCP_MAX_DOWNLOAD_MB="1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "CONFIRMATION_REQUIRED")
        self.assertIn("This is a large file (2.5 MB).", result["message"])
        self.assertRegex(result["message"].lower(), "client|host")
        self.assertEqual(len(self.server.requests), 1)
        self.assertFalse((self.token_file.parent / "handoff").exists())

    def test_modern_confirmation_rechecks_size_before_saving(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        route = "/api/cli/downloadLogs"
        self.server.downloads[route] = b"a" * 1_000_001
        exp_id = fake_glados.KNOWN_EXP_ID
        handoff = self.token_file.parent / "handoff"

        async def confirm(session, question, expected_size):
            self.assertIsInstance(question, InputRequiredResult)
            self.assertEqual(len(question.input_requests), 1)
            key, request = next(iter(question.input_requests.items()))
            self.assertEqual(request.method, "elicitation/create")
            self.assertIn("Would you like to proceed with the download?", request.params.message)
            self.assertIn(f"{expected_size:,} bytes", request.params.message)
            self.assertFalse(handoff.exists())
            return await session.call_tool(
                "fetch_logs", {"exp_id": exp_id}, allow_input_required=True, request_state=question.request_state,
                input_responses={key: ElicitResult(action="accept", content={"proceed": True})},
            )

        async def run():
            async with facade_session(self.base_url, self.token_file, {"GLADOS_MCP_DOWNLOAD_WARNING_MB": "1"},
                                      AsyncMock()) as session:
                await session.discover()
                first = await session.call_tool("fetch_logs", {"exp_id": exp_id}, allow_input_required=True)
                self.server.downloads[route] = b"b" * 1_000_002
                second = await confirm(session, first, 1_000_001)
                return await confirm(session, second, 1_000_002)

        result = asyncio.run(asyncio.wait_for(run(), timeout=60))
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content,
                         {"ok": True, "exp_id": exp_id, "artifact": "logs", "bytes": 1_000_002})
        self.assertEqual((handoff / exp_id / "logs.txt").read_bytes(), self.server.downloads[route])
        self.assertEqual([req.path for req in self.server.requests], [route] * 3)

    def test_modern_decline_and_cancel_preserve_file_without_refetching(self):
        exp_id = fake_glados.KNOWN_EXP_ID
        route = "/api/cli/downloadLogs"
        self.server.downloads[route] = b"x" * 1_000_001
        previous = self.token_file.parent / "handoff" / exp_id / "logs.txt"
        previous.parent.mkdir(parents=True)
        previous.write_bytes(b"previous log")

        async def run():
            async with facade_session(self.base_url, self.token_file, {"GLADOS_MCP_DOWNLOAD_WARNING_MB": "1"},
                                      AsyncMock()) as session:
                await session.discover()
                for action in ("decline", "cancel"):
                    save_token(fake_glados.VALID_TOKEN, self.token_file)
                    question = await session.call_tool("fetch_logs", {"exp_id": exp_id}, allow_input_required=True)
                    self.assertIsInstance(question, InputRequiredResult)
                    key, = question.input_requests
                    self.token_file.unlink()
                    result = await session.call_tool("fetch_logs", {"exp_id": exp_id},
                                                     request_state=question.request_state,
                                                     input_responses={key: ElicitResult(action=action)})
                    self.assertTrue(result.is_error)
                    self.assertEqual(result.structured_content, {"ok": False, "error": "DOWNLOAD_CANCELLED"})

        asyncio.run(asyncio.wait_for(run(), timeout=60))
        self.assertEqual([request.path for request in self.server.requests], [route, route])
        self.assertEqual(list(previous.parent.iterdir()), [previous])
        self.assertEqual(previous.read_bytes(), b"previous log")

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
