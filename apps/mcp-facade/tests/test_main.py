import contextlib
import io
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from glados_mcp import __main__ as cli
from glados_mcp import storage
from glados_mcp.login import LoginError


class TestMain(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "glados-home"
        env = mock.patch.dict(os.environ, {"GLADOS_MCP_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GLADOS_MCP_TOKEN_FILE", None)

    def run_cli(self, *argv, token="device-flow-token"):
        stderr, stdout = io.StringIO(), io.StringIO()
        flow = mock.Mock(return_value=token) if isinstance(token, str) else mock.Mock(side_effect=token)
        with mock.patch.object(cli, "device_flow", flow), \
                contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            code = cli.main(list(argv))
        # stdout belongs to the MCP protocol, so the commands must never print to it
        self.assertEqual(stdout.getvalue(), "")
        return code, stderr.getvalue()

    def test_login_stores_the_token_and_creates_the_trusted_folders(self):
        # CLIENT-DECISION(7)
        code, output = self.run_cli("login")
        self.assertEqual(code, 0)
        self.assertEqual((self.home / "mcp_token").read_text(encoding="utf-8"), "device-flow-token")
        for directory in (storage.outbox_dir(self.home), storage.handoff_dir(self.home),
                          storage.released_dir(self.home)):
            self.assertTrue(directory.is_dir(), directory)
            self.assertIn(str(directory), output)
        self.assertNotIn("device-flow-token", output)

    @unittest.skipIf(sys.platform == "win32", "POSIX permissions only")
    def test_folders_are_private(self):
        self.run_cli("login")
        for directory in (self.home, storage.outbox_dir(self.home), storage.handoff_dir(self.home),
                          storage.released_dir(self.home)):
            self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o700, directory)

    def test_second_login_keeps_what_the_user_put_in_the_outbox(self):
        self.run_cli("login")
        bundle_file = storage.outbox_dir(self.home) / "demo" / "experiment.yaml"
        bundle_file.parent.mkdir()
        bundle_file.write_text("name: demo\n", encoding="utf-8")
        self.assertEqual(self.run_cli("login")[0], 0)
        self.assertEqual(bundle_file.read_text(encoding="utf-8"), "name: demo\n")

    def test_failed_login_creates_nothing(self):
        code, output = self.run_cli("login", token=LoginError("GitHub login timed out"))
        self.assertEqual(code, 1)
        self.assertIn("GitHub login timed out", output)
        self.assertFalse(self.home.exists())

    def test_logout(self):
        self.run_cli("login")
        self.assertEqual(self.run_cli("logout"), (0, "Logged out.\n"))
        self.assertEqual(self.run_cli("logout"), (0, "No stored token.\n"))
        # Logging out removes the credential, not the user's files
        self.assertTrue(storage.outbox_dir(self.home).is_dir())

    def test_bad_configuration_is_reported(self):
        with mock.patch.dict(os.environ, {"GLADOS_MCP_HOME": "relative/path"}):
            code, output = self.run_cli("login")
        self.assertEqual(code, 1)
        self.assertIn("GLADOS_MCP_HOME", output)
