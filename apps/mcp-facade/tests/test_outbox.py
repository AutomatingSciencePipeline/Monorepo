import os
import sys
import tempfile
import unittest
from pathlib import Path

from glados_mcp import errors, outbox
from glados_mcp.errors import FacadeError


class OutboxCase(unittest.TestCase):
    """Gives each test an empty outbox in a temporary directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.outbox_dir = self.root / "outbox"
        self.outbox_dir.mkdir()

    def make_bundle(self, name="demo", files=None):
        bundle_dir = self.outbox_dir / name
        bundle_dir.mkdir()
        files = {"experiment.yaml": b"name: demo\n", "addNums.py": b"print(1)\n"} if files is None else files
        for file_name, content in files.items():
            (bundle_dir / file_name).write_bytes(content)
        return bundle_dir

    def assert_refused(self, code, name="demo"):
        with self.assertRaises(FacadeError) as ctx:
            outbox.resolve_bundle(self.outbox_dir, name)
        self.assertEqual(ctx.exception.code, code)


class TestResolveBundle(OutboxCase):
    def test_bad_names_refused(self):
        self.make_bundle()
        (self.root / "secret").mkdir()
        bad_names = ("", ".", "..", "../secret", "demo/", "demo/..", "/etc", "a/b", "a\\b", "demo ", "d\u00e9mo",
                     "demo\n", "demo\x00", "x" * 65, "~", "C:", None, 42, ["demo"], b"demo")
        for bad in bad_names:
            with self.subTest(bad=bad):
                self.assert_refused(errors.INVALID_ARGUMENT, bad)

    def test_longest_allowed_name(self):
        self.make_bundle("x" * 64)
        self.assertEqual(outbox.resolve_bundle(self.outbox_dir, "x" * 64).executable.name, "addNums.py")

    def test_resolves_inside_the_outbox(self):
        bundle_dir = self.make_bundle("Demo_1-a")
        bundle = outbox.resolve_bundle(self.outbox_dir, "Demo_1-a")
        self.assertEqual(bundle.executable, bundle_dir / "addNums.py")
        self.assertEqual(bundle.experiment_file, bundle_dir / "experiment.yaml")

    def test_missing_bundle_or_outbox(self):
        self.assert_refused(errors.BUNDLE_NOT_FOUND)
        with self.assertRaises(FacadeError) as ctx:
            outbox.resolve_bundle(self.root / "no-such-outbox", "demo")
        self.assertEqual(ctx.exception.code, errors.BUNDLE_NOT_FOUND)

    def test_a_file_is_not_a_bundle(self):
        (self.outbox_dir / "demo").write_bytes(b"not a directory")
        self.assert_refused(errors.BUNDLE_NOT_FOUND)

    def test_wrong_contents_refused(self):
        cases = {
            "empty": {},
            "no-yaml": {"addNums.py": b"x"},
            "no-executable": {"experiment.yaml": b"a: 1"},
            "two-executables": {"experiment.yaml": b"a: 1", "a.py": b"x", "b.py": b"x"},
            "wrong-yaml-name": {"experiment.yml": b"a: 1", "a.py": b"x"},
        }
        for name, files in cases.items():
            with self.subTest(name=name):
                self.make_bundle(name, files)
                self.assert_refused(errors.BUNDLE_INVALID, name)

    def test_subdirectory_refused(self):
        (self.make_bundle() / "extra").mkdir()
        self.assert_refused(errors.BUNDLE_INVALID)

    def test_hidden_files_are_ignored(self):
        bundle_dir = self.make_bundle()
        (bundle_dir / ".DS_Store").write_bytes(b"finder")
        self.assertEqual(outbox.resolve_bundle(self.outbox_dir, "demo").executable.name, "addNums.py")

    def test_hidden_file_cannot_be_the_executable(self):
        self.make_bundle(files={"experiment.yaml": b"a: 1", ".hidden.py": b"x"})
        self.assert_refused(errors.BUNDLE_INVALID)


@unittest.skipIf(sys.platform == "win32", "creating symbolic links needs extra rights on Windows")
class TestSymbolicLinks(OutboxCase):
    def setUp(self):
        super().setUp()
        self.secret = self.root / "secret.txt"
        self.secret.write_bytes(b"SECRET outside the outbox")

    def test_bundle_that_is_a_link_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "experiment.yaml").write_bytes(b"a: 1")
        (outside / "run.py").write_bytes(b"x")
        os.symlink(outside, self.outbox_dir / "demo")
        self.assert_refused(errors.BUNDLE_NOT_FOUND)

    def test_executable_that_is_a_link_refused(self):
        bundle_dir = self.make_bundle(files={"experiment.yaml": b"a: 1"})
        os.symlink(self.secret, bundle_dir / "run.py")
        self.assert_refused(errors.BUNDLE_INVALID)

    def test_experiment_file_that_is_a_link_refused(self):
        bundle_dir = self.make_bundle(files={"run.py": b"x"})
        os.symlink(self.secret, bundle_dir / "experiment.yaml")
        self.assert_refused(errors.BUNDLE_INVALID)

    def test_read_does_not_follow_a_link_swapped_in_after_the_listing(self):
        bundle_dir = self.make_bundle()
        bundle = outbox.resolve_bundle(self.outbox_dir, "demo")
        (bundle_dir / "addNums.py").unlink()
        os.symlink(self.secret, bundle_dir / "addNums.py")
        with self.assertRaises(FacadeError) as ctx:
            outbox.read_bounded(bundle.executable, 1000)
        self.assertEqual(ctx.exception.code, errors.BUNDLE_INVALID)


class TestReadBounded(OutboxCase):
    def test_bytes_are_returned_unchanged(self):
        content = bytes(range(256)) * 4 + b"\r\n\n\r"
        path = self.make_bundle(files={"experiment.yaml": b"a: 1", "run.bin": content}) / "run.bin"
        self.assertEqual(outbox.read_bounded(path, len(content)), content)

    def test_size_limit(self):
        path = self.make_bundle(files={"experiment.yaml": b"a: 1", "run.bin": b"x" * 11}) / "run.bin"
        self.assertEqual(len(outbox.read_bounded(path, 11)), 11)
        with self.assertRaises(FacadeError) as ctx:
            outbox.read_bounded(path, 10)
        self.assertEqual(ctx.exception.code, errors.TOO_LARGE)

    def test_empty_and_missing_files_refused(self):
        bundle_dir = self.make_bundle(files={"experiment.yaml": b"", "run.py": b"x"})
        for path in (bundle_dir / "experiment.yaml", bundle_dir / "gone.py", bundle_dir):
            with self.subTest(path=path.name), self.assertRaises(FacadeError) as ctx:
                outbox.read_bounded(path, 10)
            self.assertEqual(ctx.exception.code, errors.BUNDLE_INVALID)
