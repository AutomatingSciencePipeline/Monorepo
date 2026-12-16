"""The directories the facade keeps under its home directory (default ~/.glados)."""
import os
from pathlib import Path

# Bundles the user wants uploaded: outbox/<bundle>/experiment.yaml plus one executable
OUTBOX_DIR_NAME = "outbox"
# Results fetched for the user. The agent can read a file only after the user moves it into released/
HANDOFF_DIR_NAME = "handoff"
RELEASED_DIR_NAME = "released"


def outbox_dir(home: Path) -> Path:
    return home / OUTBOX_DIR_NAME


def handoff_dir(home: Path) -> Path:
    return home / HANDOFF_DIR_NAME


def released_dir(home: Path) -> Path:
    return handoff_dir(home) / RELEASED_DIR_NAME


def ensure_local_dirs(home: Path) -> None:
    """Create the outbox and handoff directories, readable only by the user. Existing ones are left alone.

    CLIENT-DECISION(7): this runs once at login so the user never has to set the folders up by hand.
    """
    for directory in (home, outbox_dir(home), handoff_dir(home), released_dir(home)):
        if not directory.is_dir():
            directory.mkdir(mode=0o700, parents=True)
            # mkdir applies the umask to the mode, so set it again
            os.chmod(directory, 0o700)
