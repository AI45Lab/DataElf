from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from dataelf.config import DataElfConfig
from dataelf.discovery.artifacts import resolve_workspace_path
from dataelf.discovery.contracts import (
    ArtifactRef, DiscoveryContext, DiscoveryJob, DomainManifest, JobSpec,
    OutputArtifactSpec, OutputContract, ReviewResult, StageResult,
)
from dataelf.schemas import new_id, now_utc

from . import source
from .ace_runner import (
    ACE_METRICS,
    JOB_MANIFEST,
    PLAYBOOK_JSON,
    PLAYBOOK_MD,
    AceJobModeler,
)
from .config import Trace2ExpConfig
from .delivery import INDEX, PUBLIC_NOTES, RESULT, DeliveryError, Extraction, verify_delivery
from .outline import OUTLINE, build_outline
from .prompt import extraction_prompt, job_playbook_prompt
from .public_notes import PublicNotes


RAW = "raw/trace2exp/record.json"
TRAJECTORY = "tables/trace2exp/trajectory.json"


def _is_job_playbook_mode(spec: JobSpec) -> bool:
    return spec.parameters.get("mode") == "job_playbook"


def _trace_digest(trace: object) -> tuple[str, int]:
    encoded = json.dumps(trace, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest(), len(encoded)


def _raw_snapshot(row: dict, *, include_trace: bool) -> dict:
    trace_sha256, trace_bytes = _trace_digest(row.get("chosen_trace"))
    snapshot = {key: value for key, value in row.items() if include_trace or key != "chosen_trace"}
    snapshot["chosen_trace_sha256"] = trace_sha256
    snapshot["chosen_trace_bytes"] = trace_bytes
    return snapshot


def _normalize_env_type(env_name: object) -> str:
    if env_name is not None and not isinstance(env_name, str):
        raise ValueError("Invalid WT environment name")
    env_type = re.sub(r"[-_]env(?:ironment)?$", "", (env_name or "").lower())
    env_type = re.sub(r"[^a-z0-9]+", "_", env_type).strip("_")
    return env_type[:64].rstrip("_") or "wt_serving"


def _normalize(row: dict) -> dict:
    env_name = row.get("env_name")
    env_type = _normalize_env_type(env_name)
    trace = row.get("chosen_trace")
    trace_sha256, _ = _trace_digest(trace)
    return {
        "prepared_at": now_utc().isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "record_id": row["id"],
        "job_id": row.get("job_id"),
        "session_id": row.get("session_id"),
        "step_id": row.get("step_id"),
        "created_at": row.get("created_at"),
        "env_type": env_type,
        "env_name": env_name,
        "agent_model": row.get("agent_model"),
        "reward": row.get("reward"),
        "is_truncated": row.get("is_truncated"),
        "is_session_completed": row.get("is_session_completed"),
        "trace_sha256": trace_sha256,
        "chosen_trace": trace,
    }


def _checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def _summarize_pi_events(events_path: Path) -> dict | None:
    if not events_path.is_file() or events_path.is_symlink():
        return None
    tool_calls = 0
    turns = 0
    last_stop = None
    last_usage: dict = {}
    try:
        with events_path.open("r", encoding="utf-8") as stream:
            for line in stream:
                if '"tool_execution_start"' in line:
                    tool_calls += 1
                elif '"turn_end"' in line:
                    turns += 1
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get("type") == "turn_end":
                        msg = event.get("message") or {}
                        last_stop = msg.get("stopReason")
                        last_usage = msg.get("usage") or {}
    except OSError:
        return None
    return {
        "turns": turns,
        "tool_calls": tool_calls,
        "last_stop_reason": last_stop,
        "last_usage": last_usage,
    }


def compact_workspace(workspace: Path, artifacts: list[ArtifactRef] | None = None) -> set[str]:
    """Prune temporary trace copies, bulky duplicate Pi logs, and empty directories after review passes.

    When ``artifacts`` (``job.artifacts``) is provided, its references are updated in place
    so that the manifest and filesystem stay consistent at finalization.
    """
    summary_ref: ArtifactRef | None = None
    events_path = resolve_workspace_path(workspace, "logs/pi_events.jsonl")
    summary = _summarize_pi_events(events_path)
    if summary is not None:
        summary_rel = "logs/pi_summary.json"
        summary_path = resolve_workspace_path(workspace, summary_rel)
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        summary_ref = ArtifactRef(
            artifact_id="pi_summary",
            kind="pi_summary",
            path=summary_rel,
            role="log",
            producer_stage="domain_review",
            media_type="application/json",
            checksum=_checksum(summary_path),
        )

    removed: set[str] = set()
    removable_files = (
        TRAJECTORY,
        OUTLINE,
        PLAYBOOK_JSON,
        PLAYBOOK_MD,
        "tables/trace2exp/checkpoint.json",
        "logs/pi_events.jsonl",
        "logs/pi_stdout.log",
        "logs/pi_env_redacted.json",
    )
    for relative in removable_files:
        path = resolve_workspace_path(workspace, relative)
        if path.is_file() and not path.is_symlink():
            path.unlink()
            removed.add(relative)

    stderr_rel = "logs/pi_stderr.log"
    stderr_path = resolve_workspace_path(workspace, stderr_rel)
    if stderr_path.is_file() and not stderr_path.is_symlink() and stderr_path.stat().st_size == 0:
        stderr_path.unlink()
        removed.add(stderr_rel)

    if artifacts is not None:
        artifacts[:] = [ref for ref in artifacts if ref.path not in removed]
        if summary_ref is not None and all(ref.path != summary_ref.path for ref in artifacts):
            artifacts.append(summary_ref)

    # Remove empty directories bottom-up (e.g. unused core artifacts/notes/scripts and emptied tables/).
    # Preserve reviews/ because core writes reviews/quality_review.json right after review() returns.
    root = workspace.resolve()
    keep_dirs = {root / "reviews"}
    dirs = sorted(
        (p for p in root.rglob("*") if p.is_dir() and not p.is_symlink() and p not in keep_dirs),
        key=lambda p: len(p.parts),
        reverse=True,
    )
    for folder in dirs:
        try:
            if not any(folder.iterdir()):
                folder.rmdir()
        except OSError:
            pass
    return removed


class Trace2ExpPlugin:
    def __init__(self, config: DataElfConfig, manifest: DomainManifest):
        self.manifest = manifest
        self.settings = Trace2ExpConfig.from_mapping(config.domain_config(manifest.domain))

    def normalize_spec(self, spec: JobSpec) -> JobSpec:
        if spec.inputs:
            raise ValueError("trace2exp accepts WT selectors via job parameters")
        outputs = ["public_notes", "extraction", "experience_index"]
        if set(spec.requested_outputs) - set(outputs):
            raise ValueError("trace2exp produces public_notes, extraction and experience_index")
        filters = source.Filters.model_validate(spec.parameters)
        requested = list(dict.fromkeys(spec.requested_outputs)) if spec.requested_outputs else outputs
        return spec.model_copy(update={
            "parameters": filters.model_dump(exclude_none=True),
            "requested_outputs": requested,
        })

    def prepare(self, spec: JobSpec, workspace_path: str, config: DataElfConfig) -> StageResult:
        del config
        job_mode = _is_job_playbook_mode(spec)
        if not job_mode and (self.settings.modeling.enabled or spec.modeling_strategy is not None):
            return StageResult(
                status="failed",
                error_code="TRACE2EXP_MODELING_UNSUPPORTED",
                error_message="Run trace2exp single-record mode with modeling disabled.",
            )
        workspace = Path(workspace_path)
        try:
            for folder in self.manifest.workspace_dirs:
                resolve_workspace_path(workspace, folder).mkdir(parents=True, exist_ok=True)

            if job_mode:
                rows, fetch_stats = source.acquire_job_metadata(
                    workspace,
                    spec.parameters,
                    profile=self.settings.profile,
                )
                first = rows[0] if rows else {}
                manifest_payload = {
                    "prepared_at": now_utc().isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    "job_id": spec.parameters["job_id"],
                    "env_type": _normalize_env_type(first.get("env_name")),
                    "env_name": first.get("env_name"),
                    "harness": first.get("harness"),
                    "agent_model": first.get("agent_model"),
                    "fetch_stats": fetch_stats,
                    "rows": rows,
                }
                manifest_path = resolve_workspace_path(workspace, JOB_MANIFEST)
                with manifest_path.open("w", encoding="utf-8") as stream:
                    json.dump(manifest_payload, stream, ensure_ascii=False, allow_nan=False, indent=2)
                    stream.write("\n")
                return StageResult(
                    status="completed",
                    artifacts=[
                        ArtifactRef(
                            artifact_id="wt_job_manifest",
                            kind="wt_job_manifest",
                            path=JOB_MANIFEST,
                            role="input",
                            producer_stage="domain_prepare",
                            media_type="application/json",
                            checksum=_checksum(manifest_path),
                            provenance={"table": source.TABLE, "filters": spec.parameters},
                        )
                    ],
                    context={"mode": "job_playbook", "fetch_stats": fetch_stats},
                )

            row = source.acquire(
                workspace,
                spec.parameters,
                tool_python=self.settings.tool_python,
                profile=self.settings.profile,
            )
            artifacts = []
            raw_payload = _raw_snapshot(row, include_trace=self.settings.persist_raw_trace)
            normalized = _normalize(row)
            outline_payload = build_outline(normalized)
            for relative, kind, payload in (
                (RAW, "wt_record", raw_payload),
                (TRAJECTORY, "trajectory", normalized),
                (OUTLINE, "trajectory_outline", outline_payload),
            ):
                path = resolve_workspace_path(workspace, relative)
                with path.open("w", encoding="utf-8") as stream:
                    json.dump(payload, stream, ensure_ascii=False, allow_nan=False, indent=2)
                    stream.write("\n")
                artifacts.append(ArtifactRef(
                    artifact_id=kind, kind=kind, path=relative, role="input",
                    producer_stage="domain_prepare", media_type="application/json",
                    checksum=_checksum(path),
                    provenance={"table": source.TABLE, "filters": spec.parameters},
                ))
        except source.SourceError as exc:
            return StageResult(status="failed", error_code=exc.code, error_message=str(exc))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return StageResult(status="failed", error_code="TRACE2EXP_PREPARE_FAILED",
                               error_message=f"Could not prepare the WT input ({type(exc).__name__}).")
        return StageResult(status="completed", artifacts=artifacts)

    def create_modeler(self, spec: JobSpec, config: DataElfConfig) -> AceJobModeler | None:
        del config
        if _is_job_playbook_mode(spec):
            return AceJobModeler(self.settings)
        return None

    def build_prompt(self, job: DiscoveryJob, context: DiscoveryContext) -> str:
        del context
        if _is_job_playbook_mode(job.spec):
            return job_playbook_prompt()
        return extraction_prompt()

    def output_contract(self, spec: JobSpec) -> OutputContract:
        del spec
        return OutputContract(contract_id="trace2exp.extraction", artifacts=[
            OutputArtifactSpec(artifact_id="public_notes", kind="experience_notes", path=PUBLIC_NOTES.as_posix(),
                               media_type="application/json", json_schema=PublicNotes.model_json_schema(by_alias=True),
                               agent_writable=False),
            OutputArtifactSpec(artifact_id="extraction", kind="experience_extraction", path=RESULT.as_posix(),
                               media_type="application/json", json_root="experiences"),
            OutputArtifactSpec(artifact_id="experience_index", kind="experience_index", path=INDEX.as_posix(),
                               media_type="application/yaml"),
        ])

    def review(self, job: DiscoveryJob, workspace_path: str) -> ReviewResult:
        workspace = Path(workspace_path)
        job_mode = _is_job_playbook_mode(job.spec)
        try:
            immutable = {
                ref.path: ref.checksum
                for ref in job.artifacts
                if ref.producer_stage in ("domain_prepare", "domain_modeling")
            }
            checked_paths = (JOB_MANIFEST, PLAYBOOK_JSON, PLAYBOOK_MD) if job_mode else (RAW, TRAJECTORY, OUTLINE)
            for relative in checked_paths:
                if _checksum(resolve_workspace_path(workspace, relative)) != immutable.get(relative):
                    raise DeliveryError(f"Prepared WT evidence changed: {relative}")
            extraction = verify_delivery(workspace)
        except (ValueError, OSError) as exc:
            # Validation exceptions may embed values from the trace.
            message = str(exc) if isinstance(exc, DeliveryError) else f"Invalid extraction or unreadable artifact ({type(exc).__name__})."
            return ReviewResult(review_id=new_id("review"), job_id=job.job_id, status="failed", warnings=[message])
        if self.settings.compact_workspace:
            compact_workspace(workspace, job.artifacts)
        return ReviewResult(review_id=new_id("review"), job_id=job.job_id, status="pass",
                            metrics={"experience_count": len(extraction.experiences), "extraction_status": extraction.status})

    def result_ids(self, workspace_path: str) -> list[str]:
        try:
            result = Extraction.model_validate_json(resolve_workspace_path(Path(workspace_path), RESULT.as_posix()).read_bytes())
            return [item.name for item in result.experiences]
        except (ValueError, OSError):
            return []


def create_plugin(config: DataElfConfig, manifest: DomainManifest) -> Trace2ExpPlugin:
    return Trace2ExpPlugin(config, manifest)
