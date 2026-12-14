import asyncio
import unittest

from glados_mcp import server as server_module
from glados_mcp.server import TOOL_NAMES, build_server
from tests.test_rest import FakeTransport, make_client


class TestServer(unittest.TestCase):
    def test_tool_registry_is_exactly_the_allowlist(self):
        tools = asyncio.run(build_server(make_client(FakeTransport())).list_tools())
        self.assertEqual(sorted(tool.name for tool in tools), sorted(TOOL_NAMES))

    def test_tools_take_only_simple_string_arguments(self):
        # S-4: no free-form paths, URLs or endpoint specifiers
        tools = asyncio.run(build_server(make_client(FakeTransport())).list_tools())
        for tool in tools:
            properties = tool.input_schema["properties"]
            if tool.name == "read_released":
                self.assertEqual(set(properties), {"exp_id", "artifact", "file_version"})
                self.assertEqual(set(tool.input_schema["required"]), {"exp_id", "artifact"})
                for name in ("exp_id", "artifact"):
                    self.assertEqual(properties[name]["type"], "string")
                continue
            self.assertEqual(len(properties), 1, tool.name)
            self.assertEqual(next(iter(properties.values()))["type"], "string", tool.name)

    def test_unexpected_exception_becomes_fixed_error(self):
        def explode(_client, _arg):
            raise RuntimeError("secret internal detail")
        with self.assertLogs("glados_mcp.server", level="WARNING") as logs:
            result = server_module._guarded("explode", explode, None, "x")  # pylint: disable=protected-access
        self.assertEqual(result, {"ok": False, "error": "UPSTREAM_ERROR"})
        # S-5: the log names the tool but carries neither the argument nor the exception text
        self.assertEqual(len(logs.output), 1)
        self.assertIn("explode", logs.output[0])
        self.assertNotIn("secret internal detail", logs.output[0])

    def test_guarded_passes_every_argument(self):
        def join(_client, first, second):
            return {"ok": True, "joined": first + second}
        self.assertEqual(server_module._guarded("join", join, None, "a", "b"),  # pylint: disable=protected-access
                         {"ok": True, "joined": "ab"})
