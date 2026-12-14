"""Exercise release, size disclosure and per-file confirmation through a real MCP client."""
import asyncio
import base64
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

from mcp.types import ElicitResult, InputRequiredResult

from glados_mcp.token_store import save_token
from tests import fake_glados
from tests.test_stdio_e2e import DOWNLOADS, facade_session

EXP_ID = fake_glados.KNOWN_EXP_ID
YES = ElicitResult(action="accept", content={"proceed": True})


class TestReleasedStdio(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.token_file = self.home / "mcp_token"
        self.released = self.home / "handoff" / "released" / EXP_ID
        self.released.mkdir(parents=True)
        self.server, self.base_url = fake_glados.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def assert_private(self, text):
        for value in ("PRIVATE-", fake_glados.VALID_TOKEN, self.home.name):
            self.assertNotIn(value, text)

    @asynccontextmanager
    async def session(self, prompt=None, *, modern=False, **overrides):
        async with asyncio.timeout(60):
            async with facade_session(self.base_url, self.token_file, overrides, prompt) as client:
                if modern:
                    await client.discover()
                else:
                    await client.initialize()
                yield client
        self.assert_private((self.home / "stderr.txt").read_text(encoding="utf-8"))
        audit = self.home / "audit.log"
        if audit.exists():
            self.assert_private(audit.read_text(encoding="utf-8"))

    def assert_refused(self, result, code):
        self.assertTrue(result.is_error)
        self.assertFalse(result.structured_content["ok"])
        self.assertEqual(result.structured_content["error"], code)
        self.assert_private(result.model_dump_json())

    async def inspect_file(self, client, artifact, size, threshold=64_000):
        args = {"exp_id": EXP_ID, "artifact": artifact}
        result = await client.call_tool("read_released", args)
        self.assertFalse(result.is_error)
        self.assert_private(result.model_dump_json())
        info = result.structured_content
        description, = result.content
        self.assertEqual(json.loads(description.text), info)
        self.assertTrue(info["ok"])
        self.assertEqual(info["exp_id"], EXP_ID)
        self.assertEqual(info["artifact"], artifact)
        self.assertEqual(info["format"], {"results": "csv", "logs": "text", "zip": "zip"}[artifact])
        self.assertEqual(info["bytes"], size)
        self.assertEqual(info["warning_at_bytes"], threshold)
        self.assertIs(info["requires_confirmation"], size >= threshold)
        self.assertTrue(info["file_version"])
        return {**args, "file_version": info["file_version"]}

    async def test_download_requires_explicit_release_then_size_inspection(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        prompt = AsyncMock()
        async with self.session(prompt) as client:
            for tool, route, artifact, filename in DOWNLOADS:
                body = self.server.downloads[route]
                download = await client.call_tool(tool, {"exp_id": EXP_ID})
                self.assertFalse(download.is_error)
                self.assert_private(download.model_dump_json())
                denied = await client.call_tool("read_released", {"exp_id": EXP_ID, "artifact": artifact})
                self.assert_refused(denied, "NOT_FOUND")
                (self.home / "handoff" / EXP_ID / filename).rename(self.released / filename)
                args = await self.inspect_file(client, artifact, len(body))
                read = await client.call_tool("read_released", args)
                self.assertFalse(read.is_error)
                self.assertEqual(read.structured_content["bytes"], len(body))
                self.assert_private(str(read.structured_content))
                content, = read.content
                if artifact == "zip":
                    self.assertEqual(content.type, "resource")
                    self.assertEqual(content.resource.mime_type, "application/zip")
                    self.assertEqual(base64.b64decode(content.resource.blob, validate=True), body)
                else:
                    self.assertEqual(content.type, "text")
                    self.assertEqual(content.text.encode("utf-8"), body)
        prompt.assert_not_awaited()
        self.assertEqual(len(self.server.requests), len(DOWNLOADS))

    async def test_non_utf8_log_is_returned_as_original_bytes(self):
        body = b"PRIVATE-\xff\xfe\x00\r\n"
        (self.released / "logs.txt").write_bytes(body)
        async with self.session() as client:
            args = await self.inspect_file(client, "logs", len(body))
            result = await client.call_tool("read_released", args)
            self.assertFalse(result.is_error)
            content, = result.content
            self.assertEqual(content.resource.mime_type, "application/octet-stream")
            self.assertEqual(base64.b64decode(content.resource.blob, validate=True), body)

    async def test_threshold_is_inclusive_and_approval_returns_the_whole_file(self):
        prompt = AsyncMock(return_value=YES)
        async with self.session(prompt) as client:
            for size in (63_999, 64_000, 1_000_001):
                body = b"PRIVATE-" + b"x" * (size - 12) + b"-END"
                (self.released / "logs.txt").write_bytes(body)
                prompt.reset_mock()
                args = await self.inspect_file(client, "logs", size)
                prompt.assert_not_awaited()
                result = await client.call_tool("read_released", args)
                self.assertFalse(result.is_error)
                content, = result.content
                self.assertEqual(content.text.encode("utf-8"), body)
                if size < 64_000:
                    prompt.assert_not_awaited()
                else:
                    prompt.assert_awaited_once()
                    question = prompt.await_args.args[1]
                    self.assertIn(str(size), question.message.replace(",", ""))
                    self.assertIn("AI provider", question.message)
                    self.assert_private(question.message)
        self.assertEqual(self.server.requests, [])

    async def test_no_transfer_when_confirmation_is_unavailable_or_refused(self):
        body = b"PRIVATE-" + b"x" * 992
        (self.released / "logs.txt").write_bytes(body)
        async with self.session(GLADOS_MCP_READ_WARNING_KB="1") as client:
            args = await self.inspect_file(client, "logs", len(body), threshold=1_000)
            self.assert_refused(await client.call_tool("read_released", args), "CONFIRMATION_REQUIRED")

        prompt = AsyncMock(side_effect=[ElicitResult(action="decline"), ElicitResult(action="cancel"),
                                        ElicitResult(action="accept", content={"proceed": False})])
        async with self.session(prompt, GLADOS_MCP_READ_WARNING_KB="1") as client:
            args = await self.inspect_file(client, "logs", len(body), threshold=1_000)
            for _ in range(3):
                self.assert_refused(await client.call_tool("read_released", args), "READ_CANCELLED")
        self.assertEqual(prompt.await_count, 3)

    async def test_version_must_match_the_released_file(self):
        path = self.released / "logs.txt"
        path.write_bytes(b"PRIVATE-log")
        async with self.session() as client:
            args = await self.inspect_file(client, "logs", path.stat().st_size)
            forged = {**args, "file_version": "0" * len(args["file_version"])}
            self.assert_refused(await client.call_tool("read_released", forged), "FILE_CHANGED")
            path.write_bytes(b"PRIVATE-new log")
            self.assert_refused(await client.call_tool("read_released", args), "FILE_CHANGED")
            path.unlink()
            self.assert_refused(await client.call_tool("read_released", args), "NOT_FOUND")

    async def test_modern_confirmation_cannot_release_a_replaced_file(self):
        body = b"PRIVATE-" + b"x" * 64_000
        path = self.released / "logs.txt"
        path.write_bytes(body)
        async with self.session(AsyncMock(), modern=True) as client:
            args = await self.inspect_file(client, "logs", len(body))

            async def ask():
                question = await client.call_tool("read_released", args, allow_input_required=True)
                self.assertIsInstance(question, InputRequiredResult)
                self.assert_private(question.model_dump_json())
                self.assertEqual(list(question.input_requests), ["read"])
                return question.request_state

            async def answer(state, decision):
                return await client.call_tool("read_released", args, request_state=state,
                                              input_responses={"read": decision})

            self.assert_refused(await answer(await ask(), ElicitResult(action="decline")), "READ_CANCELLED")
            approved = await answer(await ask(), YES)
            self.assertFalse(approved.is_error)
            self.assertEqual(approved.content[0].text.encode("utf-8"), body)
            state = await ask()
            replacement = self.released / "replacement.txt"
            replacement.write_bytes(b"PRIVATE-" + b"z" * 64_000)
            replacement.replace(path)
            self.assert_refused(await answer(state, YES), "FILE_CHANGED")

    async def test_credential_is_never_sent_even_if_released(self):
        save_token(fake_glados.VALID_TOKEN, self.token_file)
        body = b"PRIVATE-" + fake_glados.VALID_TOKEN.encode()
        (self.released / "results.csv").write_bytes(body)
        async with self.session() as client:
            args = await self.inspect_file(client, "results", len(body))
            self.assert_refused(await client.call_tool("read_released", args), "UPSTREAM_ERROR")
