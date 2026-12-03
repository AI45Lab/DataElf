"""Read-only availability check for the dedicated private archive directory."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import stat


ARCHIVE_DIR_NAME = ".dataelf-context"
ARCHIVE_APPLICATION_ID = 0x44454358  # DECX in the SQLite file header


def archive_root_usable(workspace):
    root = Path(workspace) / ARCHIVE_DIR_NAME
    try:
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return False
        index = root / "index.sqlite"
        info = index.lstat()
        if not stat.S_ISREG(info.st_mode):
            return False
        if not info.st_size:
            return True
        # Check the main file without creating sidecars or depending on a WAL checkpoint.
        with closing(sqlite3.connect(index.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            return db.execute("PRAGMA application_id").fetchone()[0] == ARCHIVE_APPLICATION_ID
    except FileNotFoundError:
        return True
    except (OSError, sqlite3.Error):
        return False
