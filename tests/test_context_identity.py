"""Read-only archive identification, including working directories owned by the business."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

from dataelf.context.errors import ArchiveError
from dataelf.context.config import KEY
from dataelf.context.identity import ARCHIVE_APPLICATION_ID, ARCHIVE_DIR_NAME, archive_root_usable
from dataelf.context.launch import FLAG, TOOLS, configure, prompt_registry, role_options
from dataelf.context.store import ArchiveStore


@contextmanager
def archive_workspace(tmp_path, mode):
    # SQLite WAL requires local shared-memory locks. DELETE still exercises the
    # caller's actual workspace filesystem, including shared mounts.
    if mode == "wal":
        with TemporaryDirectory(prefix="dataelf-wal-test-", dir="/tmp") as directory:
            yield Path(directory)
    else:
        yield tmp_path


def business_database(workspace):
    directory = workspace / "context"
    directory.mkdir(exist_ok=True)
    db_path = directory / "index.sqlite"
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("CREATE TABLE metrics (k TEXT, v INT)")
        db.execute("INSERT INTO metrics VALUES (?, ?)", ("sample", 17))
        db.commit()
    (directory / "report.md").write_text("Business report")
    return directory


def business_snapshot(directory):
    files = {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
             for p in directory.iterdir() if p.is_file()}
    with closing(sqlite3.connect((directory / "index.sqlite").as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        return (files, sorted(p.name for p in directory.iterdir()), list(db.execute("SELECT sql FROM sqlite_master")),
                list(db.execute("SELECT * FROM metrics")))


@pytest.mark.parametrize("conflict", ["root_file", "root_link", "index_link", "foreign_db", "broken_db", "fake_id"])
def test_conflicting_private_root_disables_role_before_any_write(tmp_path, conflict):
    root = tmp_path / ARCHIVE_DIR_NAME
    target = tmp_path / "target"
    target.mkdir()
    if conflict == "root_file":
        root.write_bytes(b"business")
    elif conflict == "root_link":
        root.symlink_to(target, target_is_directory=True)
    else:
        root.mkdir()
        index = root / "index.sqlite"
        if conflict == "index_link":
            index.symlink_to(target / "missing.sqlite")
        elif conflict == "foreign_db":
            with closing(sqlite3.connect(index)) as db:
                db.execute("CREATE TABLE accounts (id INTEGER)")
        elif conflict == "broken_db":
            index.write_bytes(b"not a database")
        else:
            fake = bytearray(100)
            fake[:16] = b"SQLite format 3\x00"
            fake[68:72] = ARCHIVE_APPLICATION_ID.to_bytes(4, "big")
            index.write_bytes(fake)

    def snapshot():
        return {str(p.relative_to(tmp_path)): (
            p.lstat().st_mtime_ns,
            p.readlink() if p.is_symlink() else p.read_bytes() if p.is_file() else None,
        ) for p in tmp_path.rglob("*") if p != tmp_path / ".pi-tmp"}

    before = snapshot()
    env = {KEY: "{}", FLAG: "1"}
    base = {"workflow_policy": "cli_skill_review_v1", "workspace": str(tmp_path)}
    assert not archive_root_usable(tmp_path)
    for task in (base, {"request": base}):
        options = role_options(task, env)
        assert not options.enabled
        assert not set(TOOLS).intersection(prompt_registry({}, options))
        assert not configure(env, task, tmp_path, options)
        assert FLAG not in env
    if conflict == "root_file":
        with pytest.raises(FileExistsError):
            ArchiveStore(tmp_path, "analysis_author")
    else:
        with pytest.raises(ArchiveError, match="CONTEXT_PATH_CONFLICT"):
            ArchiveStore(tmp_path, "analysis_author")
    assert before == snapshot()


def test_empty_index_and_business_sqlite_are_independent(tmp_path):
    business = business_database(tmp_path)
    before = business_snapshot(business)
    root = tmp_path / ARCHIVE_DIR_NAME
    assert archive_root_usable(tmp_path) and not root.exists()
    root.mkdir()
    index = root / "index.sqlite"
    index.touch()
    assert archive_root_usable(tmp_path) and index.stat().st_size == 0
    with closing(ArchiveStore(tmp_path, "analysis_author")) as store:
        assert store.root == root
        assert store.db.execute("PRAGMA application_id").fetchone()[0] == ARCHIVE_APPLICATION_ID
    assert business_snapshot(business) == before


def test_foreign_owner_disables_archiving(tmp_path, monkeypatch):
    (tmp_path / ARCHIVE_DIR_NAME).mkdir()
    uid = os.getuid()
    monkeypatch.setattr("dataelf.context.identity.os.getuid", lambda: uid + 1)
    assert not archive_root_usable(tmp_path)
    with pytest.raises(ArchiveError, match="CONTEXT_PATH_CONFLICT"):
        ArchiveStore(tmp_path, "analysis_author")
    assert list((tmp_path / ARCHIVE_DIR_NAME).iterdir()) == []


@pytest.mark.parametrize("mode", ["wal", "delete"])
def test_live_new_archive_is_available_to_a_separate_role_process(tmp_path, mode):
    with archive_workspace(tmp_path, mode) as workspace:
        task_path = workspace / "task.json"
        task = {"workflow_policy": "cli_skill_review_v1", "workspace": str(workspace), "role": "analysis_author"}
        task_path.write_text(json.dumps(task))
        message = "evidence stored by the first process"
        with closing(ArchiveStore(workspace, "analysis_author", journal_mode=mode)) as first:
            row = first.save(message.encode(), raw=True)
            with (first.root / "index.sqlite").open("rb") as main_file:
                header = main_file.read(100)
            assert int.from_bytes(header[68:72], "big") == ARCHIVE_APPLICATION_ID
            if mode == "wal":
                assert (first.root / "index.sqlite-wal").stat().st_size > 0

            # B composes the actual role tools, then launches the production read bridge
            # using precisely that role's environment while A keeps its first connection open.
            code = """
import json, os, subprocess, sys
from pathlib import Path
from dataelf.context.launch import FLAG, TOOLS, configure, prompt_registry, role_options
task = json.loads(Path(sys.argv[1]).read_text())
env = dict(os.environ)
options = role_options(task, env)
assert options.enabled and set(TOOLS) <= prompt_registry({}, options).keys()
assert configure(env, task, task['workspace'], options) and env[FLAG] == '1'
run = subprocess.run([sys.executable, '-m', 'dataelf.context.bridge', sys.argv[1]],
                     input=json.dumps({'op': 'context_read', 'args': {'ref': sys.argv[2]}}),
                     env=env, capture_output=True, text=True, timeout=30)
assert run.returncode == 0, (run.stdout, run.stderr)
print(run.stdout)
"""
            env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]), KEY: "{}"}
            run = subprocess.run([sys.executable, "-c", code, str(task_path), row["ref"]],
                                 env=env, capture_output=True, text=True, timeout=60)
            assert run.returncode == 0, (run.stdout, run.stderr)
            page = json.loads(run.stdout)
            assert (page["text"], page["content_hash"]) == (message, row["hash"])
            assert first.db.execute("PRAGMA journal_mode").fetchone()[0] == mode
            assert first.db.execute("PRAGMA synchronous").fetchone()[0] == 2
