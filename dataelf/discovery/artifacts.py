from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import stat
import uuid
from collections.abc import Iterator, Sequence
from pathlib import Path

from dataelf.discovery.contracts import ArtifactRef, OutputContract


class ArtifactContractError(ValueError):
    pass


def validate_outputs(workspace: Path, contract: OutputContract) -> tuple[list[ArtifactRef], list[str]]:
    workspace = workspace.resolve()
    while True:
        version, logs = _diagnostic_snapshot(workspace)
        artifacts: list[ArtifactRef] = []
        warnings: list[str] = []
        for spec in contract.artifacts:
            path = resolve_workspace_path(workspace, spec.path)
            lexical = Path(os.path.normpath(workspace / spec.path))
            if any(_reserved(p, workspace, business=False, logs=logs) or is_context_diagnostic_log(p, workspace, logs=logs)
                   for p in (lexical, path)):
                raise ArtifactContractError(f"Host files cannot be declared as final outputs: {spec.path}")
            if not path.is_file() or path.stat().st_size == 0:
                if spec.required:
                    raise ArtifactContractError(f"Required output is missing or empty: {spec.path}")
                warnings.append(f"Optional output is missing or empty: {spec.path}")
                continue
            if spec.media_type == "application/json" or spec.json_root:
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    raise ArtifactContractError(f"Output is not valid JSON: {spec.path}: {exc}") from exc
                if spec.json_root and (not isinstance(payload, dict) or not isinstance(payload.get(spec.json_root), list)):
                    raise ArtifactContractError(f"Output {spec.path} must contain a {spec.json_root!r} list")
                if spec.json_schema:
                    from .output_submission import validate_data
                    validate_data(spec,payload)
            artifacts.append(ArtifactRef(
                artifact_id=spec.artifact_id, kind=spec.kind, path=spec.path, role="output",
                producer_stage="explorer", media_type=spec.media_type, checksum=_sha256(path),
                metadata={"contract_id": contract.contract_id, "contract_version": contract.version},
            ))
        if _registry_version(workspace) == version:
            return artifacts, warnings



def validate_stage_artifacts(
    workspace: Path,
    artifacts: list[ArtifactRef],
    *,
    authorized_outside: list[str | Path] | None = None,
) -> None:
    """Validate stage artifacts, allowing only explicitly authorized links.

    Stage outputs are strict by default.  Domains that intentionally expose a
    read-only external source (for example finance link mode) must pass the
    source paths explicitly through their ``StageResult``.
    """
    for artifact in artifacts:
        path = resolve_workspace_path(workspace, artifact.path, authorized_outside=authorized_outside)
        if not path.exists():
            raise ArtifactContractError(
                f"Stage {artifact.producer_stage!r} declared a missing artifact: {artifact.path}"
            )


_DIAGNOSTIC_REGISTRY = ".dataelf-context-logs.json"
_DIAGNOSTIC_LOCK = ".dataelf-context-logs.lock"
_DIAGNOSTIC_TMP_PREFIX = ".dataelf-context-logs.tmp."
_DIAGNOSTIC_FILENAME = "context_offload.jsonl"
_HOST_ROOTS = frozenset({".dataelf-context", _DIAGNOSTIC_REGISTRY, _DIAGNOSTIC_LOCK, ".pi-tmp", "domain_services.json"})
_REVIEW_ROOTS = frozenset({"reviews", "submissions"})


def _host_root(name: str) -> bool:
    return name in _HOST_ROOTS or name.startswith(_DIAGNOSTIC_TMP_PREFIX)


def _valid_diagnostic_entry(value: str) -> bool:
    if not isinstance(value, str) or "\x00" in value:
        return False
    path = Path(value)
    return (not path.is_absolute() and path.as_posix() == value and len(path.parts) >= 2
            and ".." not in path.parts and path.name == _DIAGNOSTIC_FILENAME
            and not _host_root(path.parts[0]) and path.parts[0] != "submissions")


def _verify_registry_file(fd, *, snapshot=False):
    return _verify_registry_info(os.fstat(fd), snapshot=snapshot)


def _verify_registry_info(info, *, snapshot=False):
    # Atomic replacement can retire a reader's inode after open and before fstat.
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink not in ((0, 1) if snapshot else (1,))
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise ArtifactContractError("Unsafe host diagnostic registry")
    return info


def _publish_registry(root: Path, entries: frozenset[str]):
    remaining = memoryview((json.dumps({"logs": sorted(entries)}) + "\n").encode("utf-8"))
    temporary = root / f"{_DIAGNOSTIC_TMP_PREFIX}{os.getpid()}.{uuid.uuid4().hex}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            while remaining:
                written = os.write(fd, remaining)
                if not written:
                    raise OSError(errno.EIO, "No progress writing host diagnostic registry")
                remaining = remaining[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, root / _DIAGNOSTIC_REGISTRY)
    finally:
        temporary.unlink(missing_ok=True)


def authorize_diagnostic_log(workspace, log_path) -> Path:
    """Register one host-created session's log under its actual workspace directory."""
    root = Path(workspace).resolve()
    target = Path(log_path)
    try:
        relative = target.relative_to(root) if target.is_absolute() else target
    except ValueError as exc:
        raise ArtifactContractError("Diagnostic log is outside the workspace") from exc
    entry = relative.as_posix()
    if not _valid_diagnostic_entry(entry):
        raise ArtifactContractError(f"Invalid session diagnostic path: {relative}")
    # Open each directory component without following links, including intermediate ones.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, flags)
    try:
        for name in relative.parts[:-1]:
            child = os.open(name, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        try:
            info = os.stat(relative.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise ArtifactContractError("Unsafe session diagnostic file")
    finally:
        os.close(directory)

    lock_fd = os.open(root / _DIAGNOSTIC_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _verify_registry_file(lock_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        entries = registered_diagnostic_logs(root)
        if entry not in entries:
            _publish_registry(root, entries | {entry})
    finally:
        os.close(lock_fd)
    return root / relative


def _version(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _registry_version(workspace):
    try:
        info = os.lstat(Path(workspace) / _DIAGNOSTIC_REGISTRY)
    except FileNotFoundError:
        return None
    _verify_registry_info(info)
    return _version(info)


def _diagnostic_snapshot(workspace):
    while True:
        try:
            fd = os.open(Path(workspace) / _DIAGNOSTIC_REGISTRY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            if _registry_version(workspace) is None:
                return None, frozenset()
            continue
        try:
            info = _verify_registry_file(fd, snapshot=True)
            if info.st_nlink == 0:
                continue
            version = _version(info)
            with os.fdopen(fd, "rb", closefd=False) as reader:
                try:
                    payload = json.loads(reader.read().decode("utf-8"))
                except ValueError as exc:
                    raise ArtifactContractError("Invalid host diagnostic registry") from exc
        finally:
            os.close(fd)
        if (not isinstance(payload, dict) or not isinstance(payload.get("logs"), list)
                or not all(_valid_diagnostic_entry(entry) for entry in payload["logs"])):
            raise ArtifactContractError("Invalid host diagnostic registry entries")
        if _registry_version(workspace) == version:
            return version, frozenset(payload["logs"])


def registered_diagnostic_logs(workspace):
    return _diagnostic_snapshot(workspace)[1]


def is_context_diagnostic_log(path: Path, root: Path, *, logs: frozenset[str] | None = None) -> bool:
    path = Path(path)
    if path.name != _DIAGNOSTIC_FILENAME:
        return False
    if path.is_absolute():
        try:
            path = path.relative_to(Path(root).absolute())
        except ValueError:
            return False
    return path.as_posix() in (registered_diagnostic_logs(root) if logs is None else logs)


def _reserved(path: Path, root: Path, *, business: bool, logs: frozenset[str]) -> bool:
    relative = path.relative_to(root)
    if not relative.parts:
        return False
    return (_host_root(relative.parts[0]) or
            business and (relative.parts[0] in _REVIEW_ROOTS or is_context_diagnostic_log(relative, root, logs=logs)))


def resolve_business_path(root: Path, relative: str, *, workspace_root: bool = True, _snapshot=None) -> Path:
    """Resolve a role's file within its own view (workspace, snapshot, or scratch)."""
    root = root.resolve()
    path = resolve_workspace_path(root, relative)
    lexical = Path(os.path.normpath(root / relative))
    logs = (_snapshot[1] if _snapshot is not None else registered_diagnostic_logs(root)) if workspace_root else frozenset()
    if workspace_root and any(_reserved(p, root, business=True, logs=logs) for p in (lexical, path)):
        raise ArtifactContractError("Host and review files are private; use context_read for authorized archive references")
    return path


def workspace_files(root: Path, *, business: bool, folder: str | Path = ".",
                    reject_symlinks: bool = False, workspace_root: bool = True,
                    _snapshot=None) -> Iterator[Path]:
    """List files in the selected view, applying host exclusions at the workspace root."""
    root = root.resolve()
    start = Path(os.path.normpath(root / folder))
    if not start.is_relative_to(root):
        raise ArtifactContractError(f"Artifact path escapes workspace: {folder}")

    if workspace_root and _snapshot is None:
        while True:
            snapshot = _diagnostic_snapshot(root)
            collected = list(workspace_files(root, business=business, folder=folder,
                                             reject_symlinks=reject_symlinks, _snapshot=snapshot))
            if _registry_version(root) == snapshot[0]:
                yield from collected
                return
    logs = _snapshot[1] if _snapshot is not None else frozenset()

    def reserved(path: Path) -> bool:
        return workspace_root and _reserved(path, root, business=business, logs=logs)

    if reserved(start):
        return
    if start != root:
        target = resolve_workspace_path(root, str(start))
        if reserved(target):
            return
        if reject_symlinks and start != target:
            raise ArtifactContractError("Submission may not contain symlinks or external paths")
    for directory, dirs, files in os.walk(start):
        parent = Path(directory)
        dirs[:] = [d for d in dirs if not reserved(parent / d)]
        for name in files:
            path = parent / name
            if reserved(path):
                continue
            if path.is_symlink():
                if not business:
                    continue
                try:
                    target = path.resolve()
                except (OSError, RuntimeError):
                    if reject_symlinks:
                        raise ArtifactContractError("Submission may not contain symlinks or external paths")
                    continue
                if target.is_relative_to(root) and reserved(target):
                    continue
                if reject_symlinks:
                    raise ArtifactContractError("Submission may not contain symlinks or external paths")
                if not target.is_relative_to(root):
                    continue
            if path.is_file():
                yield path


def inventory_artifacts(workspace: Path, declared: list[ArtifactRef],
                        audit_dirs: Sequence[str] = ()) -> list[ArtifactRef]:
    workspace = workspace.resolve()
    while True:
        version, logs = _diagnostic_snapshot(workspace)
        result = []
        for item in declared:
            lexical = Path(os.path.normpath(workspace / item.path))
            if not lexical.is_relative_to(workspace) or _reserved(lexical, workspace, business=False, logs=logs):
                continue
            try:
                target = lexical.resolve()
            except (OSError, RuntimeError):
                continue
            if target.is_relative_to(workspace) and _reserved(target, workspace, business=False, logs=logs):
                continue
            if is_context_diagnostic_log(lexical, workspace, logs=logs) or is_context_diagnostic_log(target, workspace, logs=logs):
                item = item.model_copy(update={"role": "log"})
            result.append(item)

        known = {item.path for item in result}
        for path in sorted(workspace_files(workspace, business=False, _snapshot=(version, logs))):
            relative = path.relative_to(workspace).as_posix()
            if relative in known or relative in {"artifact_manifest.json", "workspace_index.json"}:
                continue
            if any(relative.startswith(directory.rstrip("/") + "/") for directory in audit_dirs):
                result.append(ArtifactRef(artifact_id=f"analysis_audit_{len(result)}", kind="analysis_audit",
                                          path=relative, role="log", producer_stage="analysis_review"))
            else:
                result.append(ArtifactRef(artifact_id=f"workspace_file_{len(result)}", kind="workspace_file",
                                          path=relative, role="log" if is_context_diagnostic_log(path, workspace, logs=logs) else "evidence",
                                          producer_stage="finalization"))
        if _registry_version(workspace) == version:
            return result



def write_artifact_manifest(workspace: Path, artifacts: list[ArtifactRef]) -> Path:
    path = workspace / "artifact_manifest.json"
    payload = {"artifacts": [artifact.model_dump(mode="json") for artifact in artifacts]}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def resolve_workspace_path(
    workspace: Path,
    relative_path: str,
    *,
    authorized_outside: list[str | Path] | None = None,
) -> Path:
    workspace = workspace.resolve()
    # Reject lexical traversal even when an authorized path happens to be
    # outside the workspace. External access is only through an in-workspace
    # symlink explicitly authorized by the producing stage.
    lexical_path = Path(os.path.normpath(workspace / relative_path))
    if not lexical_path.is_relative_to(workspace):
        raise ArtifactContractError(f"Artifact path escapes workspace: {relative_path}")
    path = lexical_path.resolve()
    if path.is_relative_to(workspace):
        return path

    for authorized in authorized_outside or []:
        authorized_path = Path(authorized).resolve()
        if path == authorized_path or path.is_relative_to(authorized_path):
            return path
    raise ArtifactContractError(f"Artifact path resolves outside workspace: {relative_path}")


def relative_artifact_path(workspace: Path, path: str | Path) -> str:
    resolved = Path(path).resolve()
    try:
        return resolved.relative_to(workspace.resolve()).as_posix()
    except ValueError as exc:
        raise ArtifactContractError(f"Artifact path must be inside workspace: {resolved}") from exc


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


__all__ = ["ArtifactContractError", "authorize_diagnostic_log", "registered_diagnostic_logs", "is_context_diagnostic_log", "relative_artifact_path", "resolve_workspace_path", "validate_outputs", "validate_stage_artifacts", "write_artifact_manifest"]
