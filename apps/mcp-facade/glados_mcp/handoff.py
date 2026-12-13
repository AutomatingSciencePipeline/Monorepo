"""Save experiment downloads to the user's private handoff directory."""
import tempfile
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .errors import INVALID_ARGUMENT, UPSTREAM_ERROR, FacadeError, error_result
from .rest import LOGS_ROUTE, RESULTS_ROUTE, ZIP_ROUTE
from .tools import EXP_ID_PATTERN

# Only these fixed artifact names and filenames can be selected by the registered tools.
_ARTIFACTS = {
    RESULTS_ROUTE: ("results", "results.csv"),
    LOGS_ROUTE: ("logs", "logs.txt"),
    ZIP_ROUTE: ("zip", "project.zip"),
}


def fetch(client, exp_id, route, *, home: Path, check_size: Callable[[int], None]) -> dict:
    """Return only the experiment id, artifact kind and saved byte count on success."""
    if not isinstance(exp_id, str) or not EXP_ID_PATTERN.fullmatch(exp_id):
        return error_result(INVALID_ARGUMENT)
    artifact, filename = _ARTIFACTS[route]
    directory = home / "handoff" / exp_id
    staged = None

    try:
        with ExitStack() as cleanup:
            @contextmanager
            def open_destination():
                nonlocal staged
                # A linked handoff directory could otherwise publish an unreleased artifact.
                if directory.resolve() != directory:
                    raise FacadeError(UPSTREAM_ERROR)
                directory.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                directory.mkdir(exist_ok=True, mode=0o700)
                with tempfile.NamedTemporaryFile(dir=directory, prefix=".download-", delete=False) as output:
                    staged = Path(output.name)
                    cleanup.callback(staged.unlink, missing_ok=True)
                    yield output

            size = client.download(route, {"expID": exp_id}, check_size, open_destination)
            staged.replace(directory / filename)
    except FacadeError as err:
        return error_result(err.code)
    except OSError:
        return error_result(UPSTREAM_ERROR)
    return {"ok": True, "exp_id": exp_id, "artifact": artifact, "bytes": size}
