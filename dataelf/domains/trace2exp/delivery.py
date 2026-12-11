"""Validate Pi's extraction against the WT snapshot and render per-job experience files."""

from __future__ import annotations

import errno
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .public_notes import NoteDraft, PublicNotes, make_note

TRAJECTORY = Path("tables/trace2exp/trajectory.json")
RESULT = Path("results/extraction.json")
INDEX = Path("experience/index.yaml")
PUBLIC_NOTES = Path("experience/exp-public-api.json")
NonBlank = Annotated[str, StringConstraints(pattern=r"\S")]
SkillName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$", max_length=128)]


class DeliveryModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class DeliveryError(ValueError):
    """An actionable validation failure that may be recorded in the job review."""


class Evidence(DeliveryModel):
    pointer: NonBlank
    quote: NonBlank


class Experience(DeliveryModel):
    name: SkillName
    kind: Literal["success_pattern", "failure_lesson"]
    description: NonBlank
    trigger: NonBlank
    content: NonBlank
    tags: list[NonBlank]
    evidence: list[Evidence] = Field(min_length=1)
    note: NoteDraft | None = None


class Extraction(DeliveryModel):
    status: Literal["extracted", "no_extraction"]
    reason: NonBlank | None = None
    experiences: list[Experience]

    @model_validator(mode="after")
    def check_result(self) -> Self:
        if self.status == "no_extraction":
            if self.experiences or not self.reason:
                raise ValueError("no_extraction requires a reason and an empty experiences list")
        elif not self.experiences:
            raise ValueError("extracted requires at least one experience")
        names = [item.name for item in self.experiences]
        if len(set(names)) != len(names):
            raise ValueError("experience names must be unique within the job")
        return self


def _input_file(workspace: Path, relative: Path) -> Path:
    path = workspace
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            raise DeliveryError(f"unexpected symlink in {relative}")
    if not path.is_file():
        raise DeliveryError(f"missing regular file: {relative}")
    return path


_CONTEXT_KEYS = {"id", "uuid", "reward", "step_reward", "total_reward", "role", "type",
                 "timestamp", "created_at", "updated_at"}


def _check_reference(trace: object, evidence: Evidence) -> None:
    tokens = evidence.pointer.split("/")
    if tokens[:2] != ["", "chosen_trace"] or re.search(r"~(?:[^01]|$)", evidence.pointer):
        raise DeliveryError("evidence requires an RFC 6901 pointer into chosen_trace")
    value = trace
    for encoded in tokens[2:]:
        key = encoded.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and key in value:
            folded = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", key).lower()
            if folded in _CONTEXT_KEYS or folded.endswith(("_id", "_reward")):
                raise DeliveryError("evidence must cite trace behavior or feedback")
            value = value[key]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", key) and int(key) < len(value):
            value = value[int(key)]
        else:
            raise DeliveryError("evidence pointer does not resolve in the selected trajectory")
    if isinstance(value, str):
        matched = evidence.quote in value
    elif len(tokens) > 2 and type(value) in (int, float, bool):
        matched = evidence.quote == json.dumps(value, allow_nan=False)
    else:
        matched = False
    if not matched:
        raise DeliveryError("evidence quote must be an exact excerpt of a nonempty trace scalar")


def _yaml(value: dict) -> str:
    return yaml.safe_dump(value, allow_unicode=True, sort_keys=False)


def _render(workspace: Path) -> tuple[Extraction, dict[Path, str]]:
    result_path = _input_file(workspace, RESULT)
    result = Extraction.model_validate_json(result_path.read_bytes())
    trajectory = json.loads(_input_file(workspace, TRAJECTORY).read_bytes())
    env_type = trajectory["env_type"]
    if not isinstance(env_type, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", env_type):
        raise DeliveryError("invalid environment directory in the normalized trajectory")

    # New jobs persist their UTC timestamp in the checksummed trajectory. Older
    # jobs still have the timestamp of the original Pi extraction on disk.
    created_at = trajectory.get("prepared_at")
    if created_at is None:
        created_at = datetime.fromtimestamp(result_path.stat().st_mtime, timezone.utc).isoformat(
            timespec="milliseconds"
        ).replace("+00:00", "Z")
    files = {}
    entries = []
    public_notes = []
    tags_index: dict[str, list[str]] = {}
    for item in result.experiences:
        for evidence in item.evidence:
            _check_reference(trajectory["chosen_trace"], evidence)
        public_notes.append(make_note(item, trajectory, created_at))
        path = Path(env_type) / item.name
        entries.append({"name": item.name, "summary": item.description,
                        "tags": item.tags, "path": path.as_posix()})
        for tag in dict.fromkeys(item.tags):
            tags_index.setdefault(tag, []).append(item.name)
        # Success rates require repeated trials. Preserve the observed record's identity.
        metadata = {
            "name": item.name, "version": "1.0", "env_type": env_type,
            "description": item.description, "trigger": item.trigger, "kind": item.kind,
            "tags": item.tags, "source_record": trajectory["record_id"],
            "source_job_id": trajectory.get("job_id"),
            "source_sessions": [trajectory["session_id"]] if trajectory.get("session_id") else [],
            "evidence_file": TRAJECTORY.as_posix(),
            "evidence": [ref.model_dump() for ref in item.evidence],
        }
        files[path / "SKILL.md"] = f"---\n{_yaml(metadata)}---\n\n{item.content.rstrip()}\n"

    files[Path(PUBLIC_NOTES.name)] = PublicNotes(public_notes).model_dump_json(by_alias=True, indent=2) + "\n"
    files[Path("index.yaml")] = _yaml({
        "stats": {"total_experiences": len(entries), "processed_sessions": 1},
        "environments": {env_type: entries} if entries else {},
        "tags_index": tags_index,
    })
    return result, files


def _check_tree(workspace: Path, files: dict[Path, str], *, allow_legacy: bool = False) -> None:
    root = workspace / "experience"
    if root.is_symlink() or not root.is_dir():
        raise DeliveryError("missing regular experience directory")
    actual = set()
    for path in root.rglob("*"):
        if path.is_symlink():
            raise DeliveryError("symlink in experience directory")
        if not path.is_dir():
            relative = path.relative_to(root)
            if relative not in files or not path.is_file() or path.read_bytes() != files[relative].encode():
                raise DeliveryError("experience files do not match the validated extraction")
            actual.add(relative)
    missing = set(files) - actual
    if missing and not (allow_legacy and missing == {Path(PUBLIC_NOTES.name)}):
        raise DeliveryError("missing rendered experience file")


def verify_delivery(workspace: Path) -> Extraction:
    result, files = _render(workspace)
    _check_tree(workspace, files)
    return result


def write_delivery(workspace: Path) -> Extraction:
    """Publish the complete job-local directory in one rename. Identical retries are harmless."""
    result, files = _render(workspace)
    target = workspace / "experience"
    if target.is_symlink():
        raise DeliveryError("symlink in experience directory")
    if target.is_dir() and any(target.iterdir()):
        public_path = workspace / PUBLIC_NOTES
        upgrade_legacy = not public_path.exists()
        _check_tree(workspace, files, allow_legacy=upgrade_legacy)
        if upgrade_legacy:
            # Upgrade an already verified legacy tree without replacing any
            # existing file. Hard-link publication exposes only complete JSON.
            with tempfile.NamedTemporaryFile(dir=workspace) as pending:
                pending.write(files[Path(PUBLIC_NOTES.name)].encode())
                pending.flush()
                try:
                    os.link(pending.name, public_path)
                except FileExistsError:
                    pass
            _check_tree(workspace, files)
        return result
    with tempfile.TemporaryDirectory(dir=workspace, prefix=".trace2exp-") as temporary:
        staging = Path(temporary) / "experience"
        for relative, contents in files.items():
            path = staging / relative
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(contents.encode())
        try:
            staging.rename(target)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            _check_tree(workspace, files)
    return result


def main() -> int:
    if not os.environ.get("DATAELF_JOB_WORKSPACE"):
        print("DATAELF_JOB_WORKSPACE is required", file=sys.stderr)
        return 1
    try:
        write_delivery(Path(os.environ["DATAELF_JOB_WORKSPACE"]))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"trace2exp delivery failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
