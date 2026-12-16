"""End to end: a real MCP client launches the facade over stdio, which calls a fake GLADOS server."""
import asyncio
import os
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client

from glados_mcp import provider_notice
from glados_mcp.token_store import save_token
from tests import fake_glados

FACADE_DIR = Path(__file__).resolve().parent.parent


@asynccontextmanager
async def facade_session(base_url: str, token_file: Path):
    env = get_default_environment()
    env.update({"GLADOS_BASE_URL": base_url, "GLADOS_MCP_TOKEN_FILE": str(token_file),
                "GLADOS_MCP_HOME": str(token_file.parent)})
    params = StdioServerParameters(command=sys.executable, args=["-m", "glados_mcp", "serve"], env=env,
                                   cwd=str(FACADE_DIR))
    with open(os.devnull, "w", encoding="utf-8") as errlog:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


async def _run_session(base_url, token_file, calls):
    async with facade_session(base_url, token_file) as session:
        listed = await session.list_tools()
        results = [await session.call_tool(name, args) for name, args in calls]
    return sorted(tool.name for tool in listed.tools), [r.structured_content for r in results]


class TestStdioEndToEnd(unittest.TestCase):
    def setUp(self):
        self.server, self.base_url = fake_glados.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.token_file = Path(self.enterContext(tempfile.TemporaryDirectory())) / "mcp_token"

    def _run(self, calls):
        return asyncio.run(asyncio.wait_for(_run_session(self.base_url, self.token_file, calls), timeout=60))

    def test_existing_token_needs_notice_and_live_session_rechecks(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        home = self.token_file.parent
        refused = {"ok": False, "error": "NOTICE_REQUIRED"}

        async def exercise():
            async with facade_session(self.base_url, self.token_file) as session:
                listed = await session.list_tools()
                self.assertEqual({tool.name for tool in listed.tools}, {"list_experiments", "get_experiment_status"})
                for name, args in (("list_experiments", {"title": "*"}),
                                   ("get_experiment_status", {"exp_id": fake_glados.KNOWN_EXP_ID})):
                    self.assertEqual((await session.call_tool(name, args)).structured_content, refused)
                self.assertEqual(self.server.requests, [])
                provider_notice.save_acknowledgment(home)
                result = await session.call_tool("list_experiments", {"title": "*"})
                self.assertTrue(result.structured_content["ok"])
                (home / "config").write_bytes(b"broken")
                result = await session.call_tool("list_experiments", {"title": "*"})
                self.assertEqual(result.structured_content, refused)
                self.assertEqual(len(self.server.requests), 1)

        asyncio.run(asyncio.wait_for(exercise(), timeout=60))

    def test_full_round_trip(self):
        provider_notice.save_acknowledgment(self.token_file.parent)
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        names, results = self._run([
            ("list_experiments", {"title": "*"}),
            ("get_experiment_status", {"exp_id": fake_glados.KNOWN_EXP_ID}),
            ("get_experiment_status", {"exp_id": "f" * 24}),
            ("get_experiment_status", {"exp_id": "not-an-id"}),
        ])
        self.assertEqual(names, ["get_experiment_status", "list_experiments"])
        listed, status, missing, invalid = results
        self.assertEqual(listed, {"ok": True, "experiments": [{
            "id": fake_glados.KNOWN_EXP_ID, "name": "addNums sweep", "status": "COMPLETED",
            "started_on": 1760000000000, "current_permutation": 100, "total_permutations": 100}]})
        self.assertEqual(status, {"ok": True, "status": "COMPLETED", "current_permutation": 100,
                                  "total_permutations": 100})
        self.assertEqual(missing, {"ok": False, "error": "NOT_FOUND"})
        self.assertEqual(invalid, {"ok": False, "error": "INVALID_ARGUMENT"})

    def test_wrong_token_and_no_token(self):
        provider_notice.save_acknowledgment(self.token_file.parent)
        save_token("wrong-token", self.token_file)
        _, (wrong,) = self._run([("list_experiments", {"title": "*"})])
        self.assertEqual(wrong, {"ok": False, "error": "AUTH_FAILED"})

        self.token_file.unlink()
        _, (missing,) = self._run([("list_experiments", {"title": "*"})])
        self.assertEqual(missing, {"ok": False, "error": "NOT_LOGGED_IN"})
