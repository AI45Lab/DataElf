"""The session that creates a log explicitly authorizes its workspace-relative path."""
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from threading import Event
import errno
import json
import os
from pathlib import Path

import pytest

from dataelf.discovery import artifacts
from dataelf.discovery.analysis_review import submissions
from dataelf.discovery.domain_services import bind
from dataelf.discovery.artifacts import ArtifactContractError, authorize_diagnostic_log, registered_diagnostic_logs
from dataelf.discovery.contracts import OutputArtifactSpec, OutputContract


FILENAME = "context_offload.jsonl"
REGISTRY = ".dataelf-context-logs.json"
LOCK = ".dataelf-context-logs.lock"
TMP_PREFIX = ".dataelf-context-logs.tmp."


def session(root, name):
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    return directory / FILENAME


def register_batch(args):
    workspace, batch = args
    for i in range(5):
        path = session(workspace, f"custom/会话{batch}_{i}")
        authorize_diagnostic_log(workspace, path)
        entries = registered_diagnostic_logs(workspace)
        assert path.relative_to(workspace).as_posix() in entries
        assert all(entry.endswith("/" + FILENAME) for entry in entries)


def test_concurrent_registration_and_readback(tmp_path):
    with ProcessPoolExecutor(max_workers=4) as pool:
        list(pool.map(register_batch, [(tmp_path, i) for i in range(4)]))
    expected = {f"custom/会话{batch}_{i}/{FILENAME}" for batch in range(4) for i in range(5)}
    registry = tmp_path / REGISTRY
    assert registered_diagnostic_logs(tmp_path) == expected
    assert stat_mode(registry) == stat_mode(tmp_path / LOCK) == 0o600
    original = registry.read_bytes(), registry.stat().st_mtime_ns
    assert authorize_diagnostic_log(tmp_path, next(iter(expected))).is_absolute()
    assert original == (registry.read_bytes(), registry.stat().st_mtime_ns)
    assert sorted(expected) == json.loads(original[0])["logs"]


def stat_mode(path):
    return path.stat().st_mode & 0o777


def test_missing_registry_is_one_read_only_open(tmp_path, monkeypatch):
    with monkeypatch.context() as mp:
        opened = []
        real_open = os.open
        def observed(path, flags, *args, **kwargs):
            opened.append((path, flags))
            return real_open(path, flags, *args, **kwargs)
        mp.setattr(artifacts.os, "open", observed)
        assert registered_diagnostic_logs(tmp_path) == frozenset()
        assert len(opened) == 1 and opened[0][0] == tmp_path / REGISTRY
        assert not opened[0][1] & os.O_CREAT
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", [FILENAME, "../escape/" + FILENAME, "/outside/" + FILENAME, "a/other",
                                  ".pi-tmp/session/" + FILENAME, "submissions/session/" + FILENAME,
                                  ".dataelf-context/session/" + FILENAME, REGISTRY + "/session/" + FILENAME,
                                  LOCK + "/session/" + FILENAME, TMP_PREFIX + "1/session/" + FILENAME])
def test_registration_refuses_invalid_session_paths(tmp_path, name):
    with pytest.raises(ArtifactContractError):
        authorize_diagnostic_log(tmp_path, name)
    assert not (tmp_path / REGISTRY).exists()


@pytest.mark.parametrize("entry", ["ancestor", "parent", "file", "hardlink", "fifo"])
def test_unsafe_session_entry_is_rejected_before_publication(tmp_path, entry):
    real = tmp_path / "real"
    real.mkdir()
    target = session(tmp_path, "plain/session")
    untouched = real / "private"
    untouched.write_bytes(b"undertest")
    if entry == "ancestor":
        (tmp_path / "alias").symlink_to("plain", target_is_directory=True)
        target = tmp_path / "alias/session" / FILENAME
    elif entry == "parent":
        (tmp_path / "alias").symlink_to(target.parent, target_is_directory=True)
        target = tmp_path / "alias" / FILENAME
    elif entry == "file":
        target.symlink_to(untouched)
    elif entry == "hardlink":
        os.link(untouched, target)
    elif entry == "fifo":
        os.mkfifo(target)
    with pytest.raises((OSError, ArtifactContractError)):
        authorize_diagnostic_log(tmp_path, target)
    assert untouched.read_bytes() == b"undertest" and not (tmp_path / REGISTRY).exists()


@pytest.mark.parametrize("entry", ["symlink", "hardlink", "fifo", "directory", "bad_mode", "binary", "json", "empty",
                                   "absolute_entry", "traversal", "wrong_name", "wrong_shape"])
def test_unsafe_or_damaged_registry_never_grants_or_overwrites(tmp_path, entry):
    registry = tmp_path / REGISTRY
    target = session(tmp_path, "task/session")
    private = tmp_path / "unrelated"
    private.write_bytes(b"unchanged")
    if entry == "symlink":
        registry.symlink_to(private)
    elif entry == "hardlink":
        os.link(private, registry)
    elif entry == "fifo":
        os.mkfifo(registry, 0o600)
    elif entry == "directory":
        registry.mkdir()
    else:
        payload = {"empty": b"", "bad_mode": b'{"logs":[]}', "binary": b'\xff', "json": b'{"logs":[',
                   "absolute_entry": b'{"logs":["/out/context_offload.jsonl"]}',
                   "traversal": b'{"logs":["a/../b/context_offload.jsonl"]}',
                   "wrong_name": b'{"logs":["a/report.md"]}', "wrong_shape": b'{"logs":"abc"}'}[entry]
        registry.write_bytes(payload)
        registry.chmod(0o644 if entry == "bad_mode" else 0o600)
    original = registry.read_bytes() if registry.is_file() else None
    fds = len(list(Path("/proc/self/fd").iterdir()))
    for _ in range(3):
        for func, args in ((registered_diagnostic_logs, (tmp_path,)), (authorize_diagnostic_log, (tmp_path, target))):
            with pytest.raises((OSError, ArtifactContractError)):
                func(*args)
    assert len(list(Path("/proc/self/fd").iterdir())) == fds
    if original is not None:
        assert registry.read_bytes() == original
    assert private.read_bytes() == b"unchanged"


def test_readers_share_one_registry_snapshot_per_traversal(tmp_path, monkeypatch):
    host = session(tmp_path, "graphs/custom/runs/run123/session-a")
    authorize_diagnostic_log(tmp_path, host)
    host.write_text("diagnostic")
    ordinary = session(tmp_path, "ontology/runs/r1/sessions/s1")
    ordinary.write_text("business")
    path = ordinary.relative_to(tmp_path).as_posix()
    contract = OutputContract(contract_id="case", artifacts=[OutputArtifactSpec(
        artifact_id="result", path=path, kind="report")])
    real_open = os.open
    calls = []
    def counted(path, *args, **kwargs):
        if path == tmp_path / REGISTRY:
            calls.append(tmp_path)
        return real_open(path, *args, **kwargs)
    monkeypatch.setattr(os, "open", counted)
    declared, _ = artifacts.validate_outputs(tmp_path, contract)
    assert calls == [tmp_path]
    calls.clear()
    assert artifacts.resolve_business_path(tmp_path, path) == ordinary
    assert calls == [tmp_path]
    calls.clear()
    assert set(artifacts.workspace_files(tmp_path, business=True)) == {ordinary}
    assert calls == [tmp_path]
    calls.clear()
    result = {row.path: row.role for row in artifacts.inventory_artifacts(tmp_path, declared)}
    assert result == {path: "output", host.relative_to(tmp_path).as_posix(): "log"}
    assert calls == [tmp_path]

    calls.clear()
    submissions.selected_files(tmp_path, folders=["graphs", "ontology"])
    assert calls == [tmp_path]


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("view", ["inventory", "business", "submission"])
def test_registry_changes_after_snapshot(tmp_path, monkeypatch, existing, view):
    paths = [session(tmp_path, "context/first"), session(tmp_path, "context/second")]
    if existing:
        authorize_diagnostic_log(tmp_path, paths[0])
        paths[0].touch()
    ready, resume = Event(), Event()
    walk = os.walk

    def paused_walk(*args, **kwargs):
        # Directory enumeration starts after the view captures its registry version.
        if not ready.is_set():
            ready.set()
            assert resume.wait(15)
        yield from walk(*args, **kwargs)

    monkeypatch.setattr(os, "walk", paused_walk)

    def collect():
        if view == "inventory":
            return {r.path:r.role for r in artifacts.inventory_artifacts(tmp_path, [])}
        if view == "business":
            return {p.relative_to(tmp_path).as_posix() for p in artifacts.workspace_files(tmp_path, business=True)}
        return submissions.selected_files(tmp_path, folders=["context"])
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(collect)
        try:
            assert ready.wait(10)
            authorize_diagnostic_log(tmp_path, paths[1])
            paths[1].touch()
        finally:
            resume.set()
        result = future.result()
    for path in paths if existing else paths[1:]:
        relative = path.relative_to(tmp_path).as_posix()
        if view == "inventory":
            assert result[relative] == "log"
        else:
            assert relative not in result


def test_non_workspace_scratch_view_does_not_consume_registry(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    ordinary = scratch / REGISTRY
    ordinary.write_text("This scratch file is business data.")
    assert artifacts.resolve_business_path(scratch, REGISTRY, workspace_root=False) == ordinary
    assert list(artifacts.workspace_files(scratch, business=True, workspace_root=False)) == [ordinary]


@pytest.mark.parametrize("failure", ["partial_write", "fsync", "replace", "zero_write"])
def test_publication_failure_preserves_prior_bytes_and_cleanup(tmp_path, monkeypatch, failure):
    first = session(tmp_path, "sessions/first")
    second = session(tmp_path, "sessions/second")
    authorize_diagnostic_log(tmp_path, first)
    registry = tmp_path / REGISTRY
    baseline = registry.read_bytes(), registry.stat().st_ino, registry.stat().st_mtime_ns

    real_write = os.write
    writes = []

    def fail(*args):
        raise OSError(errno.EIO, "injected publication failure")

    def write(fd, data):
        if failure == "zero_write":
            return 0
        if not writes:
            writes.append(real_write(fd, data[:len(data) // 2]))
            return writes[0]
        raise OSError(errno.ENOSPC, "injected after partial write")

    with monkeypatch.context() as mp:
        if failure.endswith("write"):
            mp.setattr(os, "write", write)
        else:
            mp.setattr(os, failure, fail)
        with pytest.raises(OSError):
            authorize_diagnostic_log(tmp_path, second)
    assert (registry.read_bytes(), registry.stat().st_ino, registry.stat().st_mtime_ns) == baseline
    assert not list(tmp_path.glob(TMP_PREFIX + "*"))
    assert registered_diagnostic_logs(tmp_path) == {first.relative_to(tmp_path).as_posix()}
    assert authorize_diagnostic_log(tmp_path, second) == second
    assert len(registered_diagnostic_logs(tmp_path)) == 2


def test_retired_open_reader_reopens_latest_snapshot(tmp_path, monkeypatch):
    first = session(tmp_path, "first")
    second = session(tmp_path, "second")
    authorize_diagnostic_log(tmp_path, first)
    registry = tmp_path / REGISTRY
    real_open = os.open
    retired = []

    def replace_after_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if path == registry and not retired:
            retired.append(fd)
            authorize_diagnostic_log(tmp_path, second)
            assert os.fstat(fd).st_nlink == 0
        return fd

    with monkeypatch.context() as mp:
        mp.setattr(os, "open", replace_after_open)
        assert registered_diagnostic_logs(tmp_path) == {p.relative_to(tmp_path).as_posix() for p in (first, second)}
    assert len(retired) == 1
    assert len(registered_diagnostic_logs(tmp_path)) == 2


@pytest.mark.parametrize("unsafe", ["symlink", "hardlink", "directory", "fifo", "bad_mode"])
def test_writer_rejects_unsafe_independent_lock(tmp_path, unsafe):
    lock = tmp_path / LOCK
    owner_file = tmp_path / "ordinary-report"
    owner_file.write_bytes(b"original")
    owner_file.chmod(0o600)
    target = session(tmp_path, "session")
    if unsafe == "symlink":
        lock.symlink_to(owner_file)
    elif unsafe == "hardlink":
        os.link(owner_file, lock)
    elif unsafe == "directory":
        lock.mkdir()
    elif unsafe == "fifo":
        os.mkfifo(lock, 0o600)
    else:
        lock.write_bytes(b"")
        lock.chmod(0o644)
    with pytest.raises((OSError, ArtifactContractError)):
        authorize_diagnostic_log(tmp_path, target)
    assert owner_file.read_bytes() == b"original"
    assert not (tmp_path / REGISTRY).exists()
    assert not list(tmp_path.glob(TMP_PREFIX + "*"))


def test_stale_host_temp_and_lock_excluded_from_views_and_contract(tmp_path):
    host_temp = tmp_path / (TMP_PREFIX + "crashed")
    host_temp.write_bytes(b"partial registration")
    lock = tmp_path / LOCK
    lock.write_bytes(b"")
    nested = tmp_path / "research" / host_temp.name
    nested.parent.mkdir()
    nested.write_text("explicit business file")
    for hidden in (host_temp, lock):
        spec = OutputArtifactSpec(artifact_id="stale", path=hidden.name, kind="report")
        contract = OutputContract(contract_id="case", artifacts=[spec])
        with pytest.raises(ArtifactContractError, match="Host files"):
            artifacts.validate_outputs(tmp_path, contract)
        with pytest.raises(ArtifactContractError, match="private"):
            artifacts.resolve_business_path(tmp_path, hidden.name)
    assert list(artifacts.workspace_files(tmp_path, business=True)) == [nested]
    assert [row.path for row in artifacts.inventory_artifacts(tmp_path, [])] == [nested.relative_to(tmp_path).as_posix()]


@pytest.mark.parametrize("existing", [False, True], ids=["new_registry", "replacement"])
@pytest.mark.parametrize("boundary", ["validate_output", "freeze_response", "freeze_files", "copy_changed", "idempotency"])
def test_late_registration_is_visible_before_accepting_output(tmp_path, monkeypatch, existing, boundary):
    """Update after file selection, once bytes are read, staged, or matched against a prior submission."""
    if existing:
        authorize_diagnostic_log(tmp_path, session(tmp_path, "host/first"))
    host = session(tmp_path, "context/host")
    relative = host.relative_to(tmp_path).as_posix()
    report = tmp_path / "context/report.md"
    report.write_text("Business observations")
    output = relative if boundary == "validate_output" else "context/report.md"
    contract = OutputContract(contract_id="case", artifacts=[OutputArtifactSpec(artifact_id="answer", kind="report", path=output)])
    bind(tmp_path, "synthetic", agent_services="tests.test_context_visibility:WholeWorkspaceSubmission")
    task = {"workspace": str(tmp_path), "spec": {"domain": "synthetic"}, "contract": contract.model_dump()}
    prior = None
    if boundary == "idempotency":
        prior = submissions.freeze(task, "submit", response_path=output)
    host.write_text("Session diagnostic")

    ready, resume = Event(), Event()

    def pause():
        if not ready.is_set():
            ready.set()
            assert resume.wait(15), "Registry update did not complete"

    if boundary == "validate_output":
        original_hash = artifacts._sha256

        def hash_then_pause(path):
            digest = original_hash(path)
            if path == host:
                pause()
            return digest

        monkeypatch.setattr(artifacts, "_sha256", hash_then_pause)
    elif boundary == "idempotency":
        original_read = Path.read_text

        def read_then_pause(path, *args, **kwargs):
            value = original_read(path, *args, **kwargs)
            if path.name.startswith("key-") and path.parent == tmp_path / "submissions":
                pause()
            return value

        monkeypatch.setattr(Path, "read_text", read_then_pause)
    elif boundary == "copy_changed":
        original_copy = submissions.shutil.copyfile

        def copy_then_pause(source, dest):
            copied = original_copy(source, dest)
            if source == host:
                pause()
            return copied

        monkeypatch.setattr(submissions.shutil, "copyfile", copy_then_pause)
    else:
        original_write = submissions.write_json

        def stage_then_pause(path, payload):
            original_write(path, payload)
            if path.name == "manifest.json" and not ready.is_set():
                assert relative in payload["files"] and (path.parent / "files" / relative).is_file()
                pause()

        monkeypatch.setattr(submissions, "write_json", stage_then_pause)

    with ThreadPoolExecutor(max_workers=1) as pool:
        if boundary == "validate_output":
            pending = pool.submit(artifacts.validate_outputs, tmp_path, contract)
        else:
            response = relative if boundary == "freeze_response" else output
            pending = pool.submit(submissions.freeze, task, "submit", response_path=response)
        try:
            assert ready.wait(15), "Candidate did not reach the expected boundary"
            authorize_diagnostic_log(tmp_path, host)
            if boundary == "copy_changed":
                with host.open("a") as saved:
                    saved.write("\nRuntime event")
        finally:
            resume.set()
        if boundary == "validate_output":
            with pytest.raises(ArtifactContractError, match="Host files"):
                pending.result()
        elif boundary == "freeze_response":
            with pytest.raises(ArtifactContractError, match="context_read"):
                pending.result()
            assert {p.name for p in (tmp_path / "submissions").iterdir()} == {".lock"}
        else:
            saved = pending.result()
            if prior is not None:
                assert saved == prior
            assert relative not in saved["files"] and saved["response"] == report.read_text()
            root = tmp_path / "submissions" / saved["submission_id"]
            assert not (root / "files" / relative).exists()
            assert json.loads((root / "manifest.json").read_text()) == saved
            assert not list(root.parent.glob(".submission_*"))
