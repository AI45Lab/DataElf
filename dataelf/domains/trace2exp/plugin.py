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
from .config import Trace2ExpConfig
from .delivery import INDEX, PUBLIC_NOTES, RESULT, DeliveryError, Extraction, verify_delivery
from .prompt import extraction_prompt
from .public_notes import PublicNotes


RAW = "raw/trace2exp/record.json"
TRAJECTORY = "tables/trace2exp/trajectory.json"


def _trace_digest(trace: object) -> tuple[str, int]:
    encoded = json.dumps(trace, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest(), len(encoded)


def _raw_snapshot(row: dict, *, include_trace: bool) -> dict:
    trace_sha256, trace_bytes = _trace_digest(row.get("chosen_trace"))
    snapshot = {key: value for key, value in row.items() if include_trace or key != "chosen_trace"}
    snapshot["chosen_trace_sha256"] = trace_sha256
    snapshot["chosen_trace_bytes"] = trace_bytes
    return snapshot


def _normalize(row: dict) -> dict:
    env_name = row.get("env_name")
    if env_name is not None and not isinstance(env_name, str):
        raise ValueError("Invalid WT environment name")
    env_type = re.sub(r"[-_]env(?:ironment)?$", "", (env_name or "").lower())
    env_type = re.sub(r"[^a-z0-9]+", "_", env_type).strip("_")
    trace = row.get("chosen_trace")
    trace_sha256, _ = _trace_digest(trace)
    return {
        "prepared_at": now_utc().isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "record_id": row["id"],
        "job_id": row.get("job_id"),
        "session_id": row.get("session_id"),
        "step_id": row.get("step_id"),
        "created_at": row.get("created_at"),
        "env_type": env_type[:64].rstrip("_") or "wt_serving",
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
        if self.settings.modeling.enabled or spec.modeling_strategy is not None:
            return StageResult(status="failed", error_code="TRACE2EXP_MODELING_UNSUPPORTED",
                               error_message="Run trace2exp with modeling disabled.")
        workspace = Path(workspace_path)
        try:
            for folder in self.manifest.workspace_dirs:
                resolve_workspace_path(workspace, folder).mkdir(parents=True, exist_ok=True)
            row = source.acquire(
                workspace,
                spec.parameters,
                tool_python=self.settings.tool_python,
                profile=self.settings.profile,
            )
            artifacts = []
            raw_payload = _raw_snapshot(row, include_trace=self.settings.persist_raw_trace)
            for relative, kind, payload in (
                (RAW, "wt_record", raw_payload),
                (TRAJECTORY, "trajectory", _normalize(row)),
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

    def create_modeler(self, spec: JobSpec, config: DataElfConfig) -> None:
        return None

    def build_prompt(self, job: DiscoveryJob, context: DiscoveryContext) -> str:
        return extraction_prompt()

    def output_contract(self, spec: JobSpec) -> OutputContract:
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
        try:
            prepared = {ref.path: ref.checksum for ref in job.artifacts if ref.producer_stage == "domain_prepare"}
            for relative in (RAW, TRAJECTORY):
                if _checksum(resolve_workspace_path(workspace, relative)) != prepared.get(relative):
                    raise DeliveryError(f"Prepared WT evidence changed: {relative}")
            extraction = verify_delivery(workspace)
        except (ValueError, OSError) as exc:
            # Validation exceptions may embed values from the trace.
            message = str(exc) if isinstance(exc, DeliveryError) else f"Invalid extraction or unreadable artifact ({type(exc).__name__})."
            return ReviewResult(review_id=new_id("review"), job_id=job.job_id, status="failed", warnings=[message])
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
