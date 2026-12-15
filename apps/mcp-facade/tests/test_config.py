import tempfile
import unittest
from pathlib import Path

from glados_mcp.config import DEFAULT_BASE_URL, ConfigError, get_base_url, get_home_dir, get_token_path

# Built from the platform's temp directory so the path is absolute on Windows as well as POSIX
HOME = Path(tempfile.gettempdir()) / "glados-home"
TOKEN_FILE = Path(tempfile.gettempdir()) / "t"


class TestBaseUrl(unittest.TestCase):
    def test_default_is_production_https(self):
        self.assertEqual(get_base_url({}), DEFAULT_BASE_URL)

    def test_trailing_slash_is_removed(self):
        self.assertEqual(get_base_url({"GLADOS_BASE_URL": "https://example.edu/"}), "https://example.edu")

    def test_http_allowed_only_for_localhost(self):
        self.assertEqual(get_base_url({"GLADOS_BASE_URL": "http://localhost:3000"}), "http://localhost:3000")
        self.assertEqual(get_base_url({"GLADOS_BASE_URL": "http://127.0.0.1:3000"}), "http://127.0.0.1:3000")

    def test_refuses_insecure_or_odd_urls(self):
        for bad in ("http://glados.csse.rose-hulman.edu", "ftp://example.edu", "https://user:pw@example.edu",
                    "https://example.edu/api", "https://example.edu?x=1", "not a url", "http://localhost.evil.com"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                get_base_url({"GLADOS_BASE_URL": bad})


class TestTokenPath(unittest.TestCase):
    def test_token_override_cannot_use_the_notice_config(self):
        for token in (HOME / "config", HOME / "nested" / ".." / "config"):
            with self.subTest(token=token), self.assertRaises(ConfigError):
                get_token_path({"GLADOS_MCP_HOME": str(HOME), "GLADOS_MCP_TOKEN_FILE": str(token)})

    def test_default_is_in_home_not_cwd(self):
        self.assertEqual(get_token_path({}), Path.home() / ".glados" / "mcp_token")

    def test_override(self):
        self.assertEqual(get_token_path({"GLADOS_MCP_TOKEN_FILE": str(TOKEN_FILE)}), TOKEN_FILE)

    def test_follows_the_home_dir(self):
        self.assertEqual(get_token_path({"GLADOS_MCP_HOME": str(HOME)}), HOME / "mcp_token")

    def test_token_file_override_wins_over_home_dir(self):
        env = {"GLADOS_MCP_HOME": str(HOME), "GLADOS_MCP_TOKEN_FILE": str(TOKEN_FILE)}
        self.assertEqual(get_token_path(env), TOKEN_FILE)


class TestHomeDir(unittest.TestCase):
    def test_default_is_in_home_not_cwd(self):
        self.assertEqual(get_home_dir({}), Path.home() / ".glados")
        self.assertEqual(get_home_dir({"GLADOS_MCP_HOME": "  "}), Path.home() / ".glados")

    def test_override(self):
        self.assertEqual(get_home_dir({"GLADOS_MCP_HOME": str(HOME)}), HOME)

    def test_relative_override_refused(self):
        for bad in ("glados-home", "./glados-home", "../glados-home"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                get_home_dir({"GLADOS_MCP_HOME": bad})
