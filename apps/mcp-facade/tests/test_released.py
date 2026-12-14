import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from glados_mcp.errors import FILE_CHANGED, INVALID_ARGUMENT, NOT_FOUND, UPSTREAM_ERROR, FacadeError
from glados_mcp.released import inspect_released


EXP_ID = "ab34567890abcdef12345678"


class TestReleasedFiles(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.directory = self.home / "handoff" / "released" / EXP_ID
        self.directory.mkdir(parents=True)
        self.csv = self.directory / "results.csv"

    def inspect(self, artifact="results", exp_id=EXP_ID):
        return inspect_released(self.home, exp_id, artifact)

    def test_metadata_first_and_complete_bytes_for_each_kind(self):
        for kind, filename, body in [("results", "results.csv", b"x" * 100_000 + b"\r\n"),
                                     ("logs", "logs.txt", b""),
                                     ("zip", "project.zip", b"PK\x00\xff\x00")]:
            with self.subTest(kind=kind):
                (self.directory / filename).write_bytes(body)
                with patch("glados_mcp.released.os.fdopen", side_effect=AssertionError("premature read")):
                    snapshot = self.inspect(kind)
                    self.assertEqual(self.inspect(kind).version, snapshot.version)
                self.assertEqual(snapshot.size, len(body))
                self.assertEqual(snapshot.read(), body)

    def test_only_exact_ids_and_artifact_names_are_allowed(self):
        for value in (None, 42, [], "bad", "..", "../results.csv", EXP_ID.upper(), EXP_ID + "/.."):
            with self.subTest(exp_id=value), self.assertRaisesRegex(FacadeError, INVALID_ARGUMENT):
                self.inspect(exp_id=value)
        for value in (None, [], "results.csv", "results/..", "../logs", "ZIP", "logs:stream"):
            with self.subTest(artifact=value), self.assertRaisesRegex(FacadeError, INVALID_ARGUMENT):
                self.inspect(artifact=value)

    def test_unreleased_missing_and_nonregular_files_are_unavailable(self):
        private = self.home / "handoff" / EXP_ID
        private.mkdir()
        (private / "results.csv").write_bytes(b"unreleased")
        with self.assertRaisesRegex(FacadeError, NOT_FOUND):
            self.inspect()
        with self.assertRaisesRegex(FacadeError, NOT_FOUND):
            self.inspect(exp_id="0" * 24)
        self.csv.mkdir()
        with self.assertRaisesRegex(FacadeError, NOT_FOUND):
            self.inspect()

    def test_hard_link_is_not_a_release(self):
        private = self.home / "private"
        private.write_bytes(b"private")
        self.csv.hardlink_to(private)
        with self.assertRaisesRegex(FacadeError, NOT_FOUND):
            self.inspect()

    def test_refuses_links_at_any_level(self):
        self.csv.write_bytes(b"private")
        for path in (self.csv, self.directory, self.directory.parent, self.home / "handoff"):
            target = path.rename(path.with_name("elsewhere"))
            try:
                path.symlink_to(target, target_is_directory=target.is_dir())
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"Symlinks unavailable: {exc}")
            with self.subTest(part=path.name), self.assertRaisesRegex(FacadeError, NOT_FOUND):
                self.inspect()
            path.unlink()
            target.rename(path)

    def test_changed_replaced_or_withdrawn_file_invalidates_preview(self):
        self.csv.write_bytes(b"one")
        first = self.inspect()
        self.csv.write_bytes(b"longer")
        with self.assertRaisesRegex(FacadeError, FILE_CHANGED):
            first.read()
        second = self.inspect()
        replacement = self.directory / "replacement"
        replacement.write_bytes(b"second")
        replacement.replace(self.csv)
        with self.assertRaisesRegex(FacadeError, FILE_CHANGED):
            second.read()
        third = self.inspect()
        self.csv.unlink()
        with self.assertRaisesRegex(FacadeError, FILE_CHANGED):
            third.read()

    def test_growth_during_read_aborts_without_returning_a_prefix(self):
        self.csv.write_bytes(b"small")
        snapshot = self.inspect()
        original = os.fstat

        def check_then_grow(descriptor):
            info = original(descriptor)
            with self.csv.open("ab") as output:
                output.write(b"more")
            return info

        with patch("glados_mcp.released.os.fstat", side_effect=check_then_grow):
            with self.assertRaisesRegex(FacadeError, FILE_CHANGED):
                snapshot.read()

    def test_read_errors_are_fixed_codes(self):
        self.csv.write_bytes(b"private")
        snapshot = self.inspect()
        with patch("glados_mcp.released.os.fstat", side_effect=OSError("private detail")):
            with self.assertRaises(FacadeError) as failure:
                snapshot.read()
        self.assertEqual(str(failure.exception), UPSTREAM_ERROR)
