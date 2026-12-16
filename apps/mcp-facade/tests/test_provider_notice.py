"""Shared provider notice, manual guidance and per-session confirmation."""
import io
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from glados_mcp import __main__ as cli
from glados_mcp import provider_notice, storage
from glados_mcp.login import LoginError


class _NoticeTestCase(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = root / "profile"
        self.config = self.home / "config"
        self.token = root / "existing-credential"
        self.enterContext(patch.dict(os.environ, GLADOS_MCP_HOME=str(self.home),
                                     GLADOS_MCP_TOKEN_FILE=str(self.token)))
        self.auth = self.enterContext(patch.object(cli, "device_flow", return_value="test-token"))

    def command(self, name, answer="", *, interactive=True):
        stdin, stderr, stdout = io.StringIO(answer), io.StringIO(), io.StringIO()
        with patch("sys.stdin", stdin), patch("sys.stderr", stderr), patch("sys.stdout", stdout), \
                patch.object(stdin, "isatty", return_value=interactive), patch.object(stderr, "isatty", return_value=True):
            status = cli.main([name])
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn("test-token", stderr.getvalue())
        return status, stderr.getvalue()


class TestLoginFailures(_NoticeTestCase):
    def test_decline_default_invalid_or_eof_stops_before_auth_and_preserves_token(self):
        self.token.write_bytes(b"old")
        for answer in ("n\n", "\n", "maybe\n", ""):
            with self.subTest(answer=answer):
                code, output = self.command("login", answer)
                self.assertEqual(code, 1)
                self.assertIn(provider_notice.PROVIDER_NOTICE, output)
                self.assertNotIn("Manual mode", output)
                self.assertNotIn("GLADOS MCP is ready", output)
                self.assertFalse(self.home.exists())
                self.assertEqual(self.token.read_bytes(), b"old")
        self.auth.assert_not_called()

    def test_piped_yes_cannot_acknowledge(self):
        for command in ("notice", "login"):
            code, output = self.command(command, "yes\n", interactive=False)
            self.assertEqual(code, 1)
            self.assertIn("python -m glados_mcp notice", output)
        self.assertFalse(self.home.exists())
        self.auth.assert_not_called()

    def test_bad_config_remains_untouched_and_private(self):
        self.home.mkdir()
        for raw in (b"private-broken", b"[]", b'{"provider_notice": "private"}', b"\xff"):
            self.config.write_bytes(raw)
            self.assertFalse(provider_notice.acknowledged(self.home))
            code, output = self.command("login", "y\n")
            self.assertEqual(code, 1)
            self.assertNotIn("private", output)
            self.assertEqual(self.config.read_bytes(), raw)
        self.auth.assert_not_called()

    def test_failed_auth_creates_nothing(self):
        self.auth.side_effect = LoginError("Login failed")
        code, output = self.command("login", "yes\n")
        self.assertEqual(code, 1)
        self.assertNotIn("Manual mode", output)
        self.assertNotIn("GLADOS MCP is ready", output)
        self.auth.assert_called_once()
        self.assertFalse(self.home.exists())
        self.assertFalse(self.token.exists())

    def test_denied_reauthentication_preserves_token_and_skips_setup(self):
        self.token.write_bytes(b"old")
        self.auth.side_effect = LoginError("Login denied")
        code, output = self.command("login", "yes\n")
        self.assertEqual(code, 1)
        self.assertNotIn("Logged in", output)
        self.assertEqual(self.token.read_bytes(), b"old")
        self.assertFalse(self.home.exists())

    def test_folder_collision_stops_before_notice_and_token_are_saved(self):
        self.home.mkdir()
        self.config.write_bytes(b'{"keep": true}')
        conflict = self.home / "handoff"
        conflict.write_bytes(b"existing file")
        self.token.write_bytes(b"old")
        code, output = self.command("login", "yes\n")
        self.auth.assert_called_once()
        self.assertEqual(code, 1)
        self.assertNotIn("Logged in", output)
        self.assertNotIn("GLADOS MCP is ready", output)
        self.assertEqual(conflict.read_bytes(), b"existing file")
        self.assertEqual(self.config.read_bytes(), b'{"keep": true}')
        self.assertEqual(self.token.read_bytes(), b"old")

    def test_failed_token_permissions_leave_token_and_notice_alone(self):
        storage.ensure_local_dirs(self.home)
        self.token.write_bytes(b"old")
        with patch("os.chmod", side_effect=PermissionError("private-error")):
            code, output = self.command("login", "yes\n")
        self.assertEqual(code, 1)
        self.assertNotIn("private-error", output)
        self.assertNotIn("Logged in", output)
        self.assertFalse(self.config.exists())
        self.assertEqual(self.token.read_bytes(), b"old")
        self.assertCountEqual(self.token.parent.iterdir(), [self.home, self.token])

    def test_failed_token_replace_keeps_notice_and_retry_skips_prompt(self):
        self.token.write_bytes(b"old")
        replace = os.replace

        def fail_token_replace(source, target):
            if target == self.token:
                self.assertEqual(Path(source).parent, self.token.parent)
                self.assertEqual(Path(source).read_bytes(), b"test-token")
                self.assertEqual(self.token.read_bytes(), b"old")
                raise PermissionError("private-error")
            return replace(source, target)

        with patch("os.replace", side_effect=fail_token_replace):
            code, output = self.command("login", "yes\n")
        self.assertEqual(code, 1)
        self.assertIn("AI provider notice acknowledged", output)
        self.assertIn("unchanged", output)
        self.assertNotIn("private-error", output)
        self.assertNotIn("Logged in", output)
        self.assertNotIn("GLADOS MCP is ready", output)
        self.assertTrue(provider_notice.acknowledged(self.home))
        self.assertEqual(self.token.read_bytes(), b"old")
        self.assertCountEqual(self.token.parent.iterdir(), [self.home, self.token])
        code, output = self.command("login", interactive=False)
        self.assertEqual(code, 0)
        self.assertNotIn("[y/N]", output)
        self.assertEqual(self.token.read_bytes(), b"test-token")

    def test_token_write_error_is_private(self):
        with patch.object(cli.token_store, "save_token", side_effect=OSError("private-error")):
            code, output = self.command("login", "yes\n")
        self.assertEqual(code, 1)
        self.assertNotIn("private-error", output)
        self.assertFalse(self.token.exists())

    def test_interrupt_cancels_without_auth(self):
        with patch("sys.stdin") as stdin, patch("sys.stderr") as stderr:
            stdin.isatty.return_value = stderr.isatty.return_value = True
            stdin.readline.side_effect = KeyboardInterrupt
            self.assertEqual(cli.main(["login"]), 1)
        self.auth.assert_not_called()
        self.assertFalse(self.home.exists())

    def test_failed_save_keeps_previous_settings_and_credential(self):
        storage.ensure_local_dirs(self.home)
        self.token.write_bytes(b"old")
        self.config.write_bytes(b'{"keep": true}')
        before = set(self.home.iterdir())
        with patch("os.replace", side_effect=OSError("private-error")):
            code, output = self.command("login", "yes\n")
        self.assertEqual(code, 1)
        self.assertNotIn("private-error", output)
        self.assertEqual(self.token.read_bytes(), b"old")
        self.assertEqual(self.config.read_bytes(), b'{"keep": true}')
        self.assertEqual(set(self.home.iterdir()), before)
        self.assertCountEqual(self.token.parent.iterdir(), [self.home, self.token])


class TestProviderNotice(_NoticeTestCase):
    def test_auto_record_cannot_replace_common_notice_and_other_settings_survive(self):
        provider_notice.save_acknowledgment(self.home)
        common = json.loads(self.config.read_bytes())["provider_notice"]["common"]
        settings = {"provider_notice": {"auto": common}, "other": [1, 2]}
        self.config.write_text(json.dumps(settings), encoding="utf-8")
        self.assertFalse(provider_notice.acknowledged(self.home))
        self.assertEqual(self.command("notice", "n\n")[0], 1)
        self.assertEqual(json.loads(self.config.read_bytes()), settings)
        self.assertEqual(self.command("notice", " YES \n")[0], 0)
        updated = json.loads(self.config.read_bytes())
        updated["provider_notice"].pop("common")
        self.assertEqual(updated, settings)
        self.auth.assert_not_called()

    def test_notice_standalone_never_uses_credentials(self):
        with patch.object(cli.config, "get_token_path", side_effect=AssertionError):
            code, output = self.command("notice", "y\n")
        self.assertEqual(code, 0)
        self.assertIn(provider_notice.PROVIDER_NOTICE, output)
        self.assertIn("both manual and auto mode", output)
        self.assertNotIn("GitHub", output)
        self.auth.assert_not_called()
        self.assertFalse(self.token.exists())
        self.assertTrue(provider_notice.acknowledged(self.home))
        code, output = self.command("notice")
        self.assertEqual(code, 0)
        self.assertIn(provider_notice.PROVIDER_NOTICE, output)
        self.assertNotIn("[y/N]", output)

    def test_session_cannot_start_with_no_notice_or_stale_notice(self):
        with patch("sys.stdin") as stdin, self.assertRaises(cli.config.ConfigError):
            provider_notice.confirm_auto_session(self.home)
        stdin.readline.assert_not_called()
        self.assertFalse(self.home.exists())
        provider_notice.save_acknowledgment(self.home)
        with patch.object(provider_notice, "PROVIDER_NOTICE", "changed"), self.assertRaises(cli.config.ConfigError):
            provider_notice.confirm_auto_session(self.home)

    def test_session_requires_a_fresh_interactive_yes_every_time(self):
        provider_notice.save_acknowledgment(self.home)
        before = self.config.read_bytes()
        with patch("sys.stdin", io.StringIO("yes\n")), self.assertRaises(cli.config.ConfigError):
            provider_notice.confirm_auto_session(self.home)
        answers = io.StringIO("y\nn\n\nyes\n")
        output = io.StringIO()
        with patch("sys.stdin", answers), patch("sys.stderr", output), patch("sys.stdout", io.StringIO()) as stdout, \
                patch.object(answers, "isatty", return_value=True), patch.object(output, "isatty", return_value=True):
            provider_notice.confirm_auto_session(self.home)
            for _ in range(2):
                with self.assertRaises(cli.config.ConfigError):
                    provider_notice.confirm_auto_session(self.home)
            provider_notice.confirm_auto_session(self.home)
            with self.assertRaises(cli.config.ConfigError):
                provider_notice.confirm_auto_session(self.home)
            self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(output.getvalue().count("Start this auto session? [y/N]"), 5)
        self.assertNotIn(provider_notice.PROVIDER_NOTICE, output.getvalue())
        self.assertEqual(self.config.read_bytes(), before)
        self.auth.assert_not_called()

    def test_previous_acknowledgment_of_the_same_shared_text_needs_no_repeat(self):
        provider_notice.save_acknowledgment(self.home)
        notices = json.loads(self.config.read_bytes())["provider_notice"]
        notices["manual"] = notices.pop("common")
        self.config.write_text(json.dumps({"provider_notice": notices}), encoding="utf-8")
        code, output = self.command("login")
        self.assertEqual(code, 0)
        self.assertNotIn("[y/N]", output)
        self.assertIn("Manual mode", output)
        notices["common"] = dict(notices["manual"], version="old")
        self.config.write_text(json.dumps({"provider_notice": notices}), encoding="utf-8")
        self.assertFalse(provider_notice.acknowledged(self.home))

    def test_standalone_notice_then_login_never_prompts_twice(self):
        self.token.write_bytes(b"old")
        code, info = self.command("notice", "yes\n")
        self.assertEqual(code, 0)
        self.assertEqual(info.count("[y/N]"), 1)
        self.assertIn("Manual mode", info)
        self.assertNotIn("Logged in", info)
        self.assertNotIn("GLADOS MCP is ready", info)
        self.assertEqual(self.token.read_bytes(), b"old")
        self.auth.assert_not_called()
        code, output = self.command("login")
        self.assertEqual(code, 0)
        self.assertNotIn("[y/N]", output)
        self.assertIn("Manual mode", output)

    def test_first_login_repeat_and_updated_text(self):
        code, output = self.command("login", "Y\n")
        self.assertEqual(code, 0)
        self.assertIn(provider_notice.PROVIDER_NOTICE, output)
        self.assertEqual(output.count("[y/N]"), 1)
        self.assertLess(output.index("[y/N]"), output.index("Logged in"))
        self.assertLess(output.index("Logged in"), output.index("Manual mode"))
        self.assertLess(output.index("Manual mode"), output.index("GLADOS MCP is ready"))
        self.assertIn(str(self.home / "handoff" / "released" / "<experiment_id>"), output)
        self.assertTrue((self.home / "handoff" / "released").is_dir())
        self.assertTrue((self.home / "outbox").is_dir())
        self.assertEqual(self.token.read_text(encoding="utf-8"), "test-token")
        raw = self.config.read_bytes()
        record = json.loads(raw)["provider_notice"]["common"]
        self.assertEqual(datetime.fromisoformat(record["acknowledged_at"]).tzinfo, timezone.utc)
        self.assertRegex(record["notice_hash"], r"^sha256:[0-9a-f]{64}$")
        self.assertNotIn(b"test-token", raw)
        code, output = self.command("login", interactive=False)
        self.assertEqual(code, 0)
        self.assertNotIn(provider_notice.PROVIDER_NOTICE, output)
        self.assertEqual(output.count("Manual mode"), 1)
        self.assertNotIn("[y/N]", output)
        self.assertEqual(self.config.read_bytes(), raw)
        with patch.object(provider_notice, "PROVIDER_NOTICE", "Updated provider notice"):
            self.assertFalse(provider_notice.acknowledged(self.home))
            self.assertEqual(self.command("login", "n\n")[0], 1)
            self.assertEqual(self.config.read_bytes(), raw)
            self.assertEqual(self.command("notice", "yes\n")[0], 0)
            self.assertTrue(provider_notice.acknowledged(self.home))
        self.assertEqual(self.auth.call_count, 2)

    def test_invalid_record_never_counts(self):
        provider_notice.save_acknowledgment(self.home)
        settings = json.loads(self.config.read_bytes())
        record = settings["provider_notice"]["common"]
        for bad in (None, {}, dict(record, version="old"), dict(record, acknowledged_at="invalid"),
                    dict(record, acknowledged_at=None), dict(record, acknowledged_at="2026-01-01")):
            settings["provider_notice"]["common"] = bad
            self.config.write_text(json.dumps(settings), encoding="utf-8")
            self.assertFalse(provider_notice.acknowledged(self.home))

    def test_logout_does_not_require_acknowledgment(self):
        self.token.write_bytes(b"old")
        self.assertEqual(self.command("logout", interactive=False)[0], 0)
        self.assertFalse(self.token.exists())
        self.assertFalse(self.home.exists())

    @unittest.skipIf(os.name == "nt", "POSIX permissions only")
    def test_private_permissions(self):
        provider_notice.save_acknowledgment(self.home)
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)

    def test_readme_opens_with_the_same_notice(self):
        readme = Path(__file__).resolve().parents[1] / "README.md"
        self.assertTrue(readme.read_text(encoding="utf-8").split("\n\n", 1)[1].startswith(provider_notice.PROVIDER_NOTICE))
