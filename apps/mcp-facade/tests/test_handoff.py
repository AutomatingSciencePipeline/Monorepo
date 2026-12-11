import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from glados_mcp.errors import INVALID_ARGUMENT, UPSTREAM_ERROR, FacadeError
from glados_mcp.handoff import fetch
from glados_mcp.rest import RESULTS_ROUTE


EXP_ID = "1234567890abcdef12345678"


class TestHandoff(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.directory = self.home / "handoff" / EXP_ID
        self.client = Mock()
        self.check_size = Mock()

    def fetch(self, exp_id=EXP_ID):
        return fetch(self.client, exp_id, RESULTS_ROUTE, home=self.home, check_size=self.check_size)

    def test_invalid_id_stops_before_disk_or_network(self):
        for exp_id in (None, "1234", "../released", EXP_ID.upper()):
            with self.subTest(exp_id=exp_id):
                self.assertEqual(self.fetch(exp_id), {"ok": False, "error": INVALID_ARGUMENT})
        self.client.download.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_linked_experiment_directory_cannot_publish_into_released(self):
        released = self.home / "handoff" / "released" / EXP_ID
        released.mkdir(parents=True)
        try:
            self.directory.symlink_to(released, target_is_directory=True)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")

        def write_artifact(_route, _fields, _check_size, destination):
            with destination() as output:
                return output.write(b"private")

        self.client.download.side_effect = write_artifact
        self.assertEqual(self.fetch(), {"ok": False, "error": UPSTREAM_ERROR})
        self.assertEqual(list(released.iterdir()), [])

    def test_preserves_complete_file_after_stream_validation_or_disk_failure(self):
        self.directory.mkdir(parents=True)
        previous = self.directory / "results.csv"
        previous.write_bytes(b"completed")

        def stage_then_fail(_route, _fields, _check_size, destination):
            with destination() as output:
                output.write(b"unfinished")
            raise FacadeError(UPSTREAM_ERROR)

        self.client.download.side_effect = stage_then_fail
        self.assertEqual(self.fetch(), {"ok": False, "error": UPSTREAM_ERROR})
        self.assertEqual(previous.read_bytes(), b"completed")
        self.assertEqual(list(self.directory.iterdir()), [previous])

        def disk_full(_route, _fields, _check_size, destination):
            with destination() as output:
                output.write(b"partial")
                with patch.object(output, "write", side_effect=OSError("disk full")):
                    output.write(b"remaining")

        self.client.download.side_effect = disk_full
        self.assertEqual(self.fetch(), {"ok": False, "error": UPSTREAM_ERROR})
        self.assertEqual(previous.read_bytes(), b"completed")
        self.assertEqual(list(self.directory.iterdir()), [previous])

        def stage(_route, _fields, _check_size, destination):
            with destination() as output:
                return output.write(b"complete")

        self.client.download.side_effect = stage
        with patch.object(Path, "replace", side_effect=OSError("disk error")):
            self.assertEqual(self.fetch(), {"ok": False, "error": UPSTREAM_ERROR})
        self.assertEqual(previous.read_bytes(), b"completed")
        self.assertEqual(list(self.directory.iterdir()), [previous])
        self.assertEqual(self.fetch(), {"ok": True, "exp_id": EXP_ID, "artifact": "results", "bytes": 8})
        self.assertEqual(previous.read_bytes(), b"complete")

    @unittest.skipIf(os.name == "nt", "POSIX permissions only")
    def test_new_handoff_and_artifact_are_private(self):
        def stage(_route, _fields, _check_size, destination):
            with destination() as output:
                return output.write(b"saved")

        self.client.download.side_effect = stage
        self.assertTrue(self.fetch()["ok"])
        for path in (self.directory.parent, self.directory, self.directory / "results.csv"):
            with self.subTest(path=path.name):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0)
