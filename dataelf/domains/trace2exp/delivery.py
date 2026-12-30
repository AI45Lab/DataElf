"""Validate Pi's extraction against the WT snapshot and render per-job experience files."""

from __future__ import annotations

import errno
import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .playbook import Playbook
from .public_notes import NoteDraft, PublicNotes, make_note

TRAJECTORY = Path("tables/trace2exp/trajectory.json")
PLAYBOOK_TABLE = Path("tables/trace2exp/playbook.json")
PLAYBOOK_MD_TABLE = Path("tables/trace2exp/playbook.md")
JOB_MANIFEST_RAW = Path("raw/trace2exp/job_manifest.json")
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
    record_id: NonBlank | None = Field(
        default=None,
        description="来源轨迹的 record_id；单轨迹任务可省略，多轨迹合并时必填",
    )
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


@dataclass(frozen=True)
class RenderedDelivery:
    extraction: Extraction
    files: dict[Path, str]
    public_notes: PublicNotes


def _validate_trajectories(trajectories: Mapping[str, Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    if not trajectories:
        raise DeliveryError("at least one trajectory is required for validation")
    normalized: dict[str, Mapping[str, Any]] = {}
    for key, trajectory in trajectories.items():
        if not isinstance(trajectory, Mapping):
            raise DeliveryError("trajectory payload must be a mapping")
        record_id = trajectory.get("record_id")
        if not isinstance(record_id, str) or not record_id.strip() or record_id != key:
            raise DeliveryError("trajectory record_id must match its lookup key")
        env_type = trajectory.get("env_type")
        if not isinstance(env_type, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", env_type):
            raise DeliveryError("invalid environment directory in the normalized trajectory")
        if "chosen_trace" not in trajectory:
            raise DeliveryError("normalized trajectory is missing chosen_trace")
        normalized[record_id] = trajectory
    return normalized


def _resolve_evidence_record_id(evidence: Evidence, trajectories: Mapping[str, Mapping[str, Any]]) -> str:
    if evidence.record_id is not None:
        if evidence.record_id not in trajectories:
            raise DeliveryError("evidence record_id does not match any provided trajectory")
        return evidence.record_id
    if len(trajectories) == 1:
        return next(iter(trajectories))
    raise DeliveryError("evidence record_id is required when validating across multiple trajectories")


def validate_and_render(
    extraction: Extraction | Mapping[str, Any],
    trajectories: Mapping[str, Mapping[str, Any]],
    *,
    created_at: str,
    evidence_file: str | None = None,
) -> RenderedDelivery:
    """Validate extraction evidence purely in memory and render experience artifacts."""
    result = extraction if isinstance(extraction, Extraction) else Extraction.model_validate(extraction)
    trajectory_map = _validate_trajectories(trajectories)

    files: dict[Path, str] = {}
    environments: dict[str, list[dict[str, Any]]] = {}
    public_notes = []
    tags_index: dict[str, list[str]] = {}
    for item in result.experiences:
        resolved_evidence: list[dict[str, str]] = []
        cited_records: list[str] = []
        for evidence in item.evidence:
            record_id = _resolve_evidence_record_id(evidence, trajectory_map)
            _check_reference(trajectory_map[record_id]["chosen_trace"], evidence)
            cited_records.append(record_id)
            resolved_evidence.append({
                "record_id": record_id,
                "pointer": evidence.pointer,
                "quote": evidence.quote,
            })

        unique_records = list(dict.fromkeys(cited_records))
        cited_trajectories = {rid: trajectory_map[rid] for rid in unique_records}
        cited_envs = list(dict.fromkeys(trajectory_map[rid]["env_type"] for rid in unique_records))
        if len(cited_envs) != 1:
            raise DeliveryError("experience evidence must belong to a single env_type")
        env_type = cited_envs[0]

        public_notes.append(make_note(item, cited_trajectories, created_at))
        path = Path(env_type) / item.name
        environments.setdefault(env_type, []).append({
            "name": item.name, "summary": item.description,
            "tags": item.tags, "path": path.as_posix(),
        })
        for tag in dict.fromkeys(item.tags):
            tags_index.setdefault(tag, []).append(item.name)

        source_sessions = list(dict.fromkeys(
            trajectory_map[rid]["session_id"]
            for rid in unique_records
            if trajectory_map[rid].get("session_id")
        ))
        source_job_ids = list(dict.fromkeys(
            trajectory_map[rid]["job_id"]
            for rid in unique_records
            if trajectory_map[rid].get("job_id")
        ))
        # Success rates require repeated trials. Preserve the observed records' identity.
        metadata: dict[str, Any] = {
            "name": item.name, "version": "1.0", "env_type": env_type,
            "description": item.description, "trigger": item.trigger, "kind": item.kind,
            "tags": item.tags,
            "support_count": len(unique_records),
            "source_records": unique_records,
        }
        if len(unique_records) == 1:
            primary = trajectory_map[unique_records[0]]
            metadata["source_record"] = primary["record_id"]
            metadata["source_job_id"] = primary.get("job_id")
        else:
            metadata["source_job_ids"] = source_job_ids
        metadata["source_sessions"] = source_sessions
        if evidence_file is not None:
            metadata["evidence_file"] = evidence_file
        metadata["evidence"] = resolved_evidence
        files[path / "SKILL.md"] = f"---\n{_yaml(metadata)}---\n\n{item.content.rstrip()}\n"

    notes_model = PublicNotes(public_notes)
    files[Path(PUBLIC_NOTES.name)] = notes_model.model_dump_json(by_alias=True, indent=2) + "\n"
    distinct_sessions = {
        traj["session_id"] for traj in trajectory_map.values() if traj.get("session_id")
    }
    processed_sessions = len(distinct_sessions) if distinct_sessions else len(trajectory_map)
    files[Path("index.yaml")] = _yaml({
        "stats": {
            "total_experiences": len(result.experiences),
            "processed_records": len(trajectory_map),
            "processed_sessions": processed_sessions,
        },
        "environments": environments,
        "tags_index": tags_index,
    })
    return RenderedDelivery(extraction=result, files=files, public_notes=notes_model)


def validate_and_render_from_playbook(
    extraction: Extraction | Mapping[str, Any],
    playbook: Playbook,
    manifest: Mapping[str, Any],
    *,
    created_at: str,
) -> RenderedDelivery:
    """Validate Pi's curated Extraction against the modeled ACE Playbook's verified evidence."""
    result = extraction if isinstance(extraction, Extraction) else Extraction.model_validate(extraction)
    env_type = str(manifest.get("env_type") or "wt_serving").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", env_type):
        env_type = "wt_serving"
    wt_job_id = manifest.get("job_id") or playbook.job_id

    # Build verified lookup: (record_id, pointer) -> set of verified quotes, and record metadata
    verified_quotes: dict[tuple[str, str], list[str]] = {}
    verified_records: dict[str, dict[str, Any]] = {}
    for row in manifest.get("rows") or []:
        if isinstance(row, Mapping) and isinstance(row.get("id"), str):
            verified_records[row["id"]] = {
                "record_id": row["id"],
                "job_id": row.get("job_id") or wt_job_id,
                "session_id": row.get("session_id"),
                "env_type": env_type,
                "chosen_trace": [],
            }
    for bullet in playbook.bullets:
        for ev in bullet.evidence:
            verified_records.setdefault(
                ev.record_id,
                {
                    "record_id": ev.record_id,
                    "job_id": wt_job_id,
                    "session_id": None,
                    "env_type": env_type,
                    "chosen_trace": [],
                },
            )
            for ptr in ev.pointers:
                verified_quotes.setdefault((ev.record_id, ptr), []).append(ev.quote)

    files: dict[Path, str] = {}
    environments: dict[str, list[dict[str, Any]]] = {}
    public_notes = []
    tags_index: dict[str, list[str]] = {}
    all_cited_records: set[str] = set()

    for item in result.experiences:
        resolved_evidence: list[dict[str, str]] = []
        cited_records: list[str] = []
        for evidence in item.evidence:
            if evidence.record_id is None:
                raise DeliveryError("evidence record_id is required when validating against a job playbook")
            tokens = evidence.pointer.split("/")
            if tokens[:2] != ["", "chosen_trace"] or re.search(r"~(?:[^01]|$)", evidence.pointer):
                raise DeliveryError("evidence requires an RFC 6901 pointer into chosen_trace")
            quotes = verified_quotes.get((evidence.record_id, evidence.pointer))
            if quotes is None:
                raise DeliveryError("evidence (record_id, pointer) was not verified in tables/trace2exp/playbook.json")
            if any(q for q in quotes) and not any(evidence.quote in q for q in quotes if q):
                raise DeliveryError("evidence quote must be an exact substring of the verified playbook quote")
            cited_records.append(evidence.record_id)
            all_cited_records.add(evidence.record_id)
            resolved_evidence.append({
                "record_id": evidence.record_id,
                "pointer": evidence.pointer,
                "quote": evidence.quote,
            })

        unique_records = list(dict.fromkeys(cited_records))
        cited_trajectories = {rid: verified_records[rid] for rid in unique_records}
        public_notes.append(make_note(item, cited_trajectories, created_at))
        path = Path(env_type) / item.name
        environments.setdefault(env_type, []).append({
            "name": item.name,
            "summary": item.description,
            "tags": item.tags,
            "path": path.as_posix(),
        })
        for tag in dict.fromkeys(item.tags):
            tags_index.setdefault(tag, []).append(item.name)

        source_sessions = list(dict.fromkeys(
            verified_records[rid]["session_id"]
            for rid in unique_records
            if verified_records[rid].get("session_id")
        ))
        metadata: dict[str, Any] = {
            "name": item.name,
            "version": "1.0",
            "env_type": env_type,
            "description": item.description,
            "trigger": item.trigger,
            "kind": item.kind,
            "tags": item.tags,
            "support_count": len(unique_records),
            "source_records": unique_records,
            "source_job_id": wt_job_id,
            "source_sessions": source_sessions,
            "evidence": resolved_evidence,
        }
        files[path / "SKILL.md"] = f"---\n{_yaml(metadata)}---\n\n{item.content.rstrip()}\n"

    notes_model = PublicNotes(public_notes)
    files[Path(PUBLIC_NOTES.name)] = notes_model.model_dump_json(by_alias=True, indent=2) + "\n"
    files[Path("playbook.json")] = playbook.model_dump_json(indent=2) + "\n"
    files[Path("playbook.md")] = playbook.render_markdown()
    processed_records = len(verified_records) or len(all_cited_records)
    distinct_sessions = {
        rec["session_id"] for rec in verified_records.values() if rec.get("session_id")
    }
    files[Path("index.yaml")] = _yaml({
        "stats": {
            "total_experiences": len(result.experiences),
            "processed_records": processed_records,
            "processed_sessions": len(distinct_sessions) if distinct_sessions else processed_records,
            "playbook_version": playbook.version,
            "playbook_active_bullets": len(playbook.active_bullets()),
        },
        "environments": environments,
        "tags_index": tags_index,
    })
    return RenderedDelivery(extraction=result, files=files, public_notes=notes_model)


def _render(workspace: Path) -> tuple[Extraction, dict[Path, str]]:
    result_path = _input_file(workspace, RESULT)
    result = Extraction.model_validate_json(result_path.read_bytes())
    traj_candidate = workspace / TRAJECTORY
    pb_candidate = workspace / PLAYBOOK_TABLE

    if not traj_candidate.exists() and pb_candidate.exists():
        playbook_path = _input_file(workspace, PLAYBOOK_TABLE)
        manifest_path = _input_file(workspace, JOB_MANIFEST_RAW)
        playbook = Playbook.model_validate_json(playbook_path.read_bytes())
        manifest = json.loads(manifest_path.read_bytes())
        created_at = manifest.get("prepared_at")
        if created_at is None:
            created_at = datetime.fromtimestamp(result_path.stat().st_mtime, timezone.utc).isoformat(
                timespec="milliseconds"
            ).replace("+00:00", "Z")
        rendered = validate_and_render_from_playbook(result, playbook, manifest, created_at=created_at)
        return rendered.extraction, rendered.files

    trajectory = json.loads(_input_file(workspace, TRAJECTORY).read_bytes())
    record_id = trajectory.get("record_id") if isinstance(trajectory, dict) else None
    if not isinstance(record_id, str) or not record_id.strip():
        raise DeliveryError("missing record_id in the normalized trajectory")

    # New jobs persist their UTC timestamp in the checksummed trajectory. Older
    # jobs still have the timestamp of the original Pi extraction on disk.
    created_at = trajectory.get("prepared_at")
    if created_at is None:
        created_at = datetime.fromtimestamp(result_path.stat().st_mtime, timezone.utc).isoformat(
            timespec="milliseconds"
        ).replace("+00:00", "Z")
    rendered = validate_and_render(
        result,
        {record_id: trajectory},
        created_at=created_at,
    )
    return rendered.extraction, rendered.files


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
