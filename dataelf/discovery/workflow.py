from __future__ import annotations

import json
import os
import logging
from pathlib import Path
from typing import Any, Protocol

from dataelf.config import DataElfConfig
from dataelf.discovery.artifacts import ArtifactContractError, validate_outputs, validate_stage_artifacts, write_artifact_manifest
from dataelf.discovery.agent_resources import resolve_domain_resources
from dataelf.discovery.contracts import (
    ArtifactRef,
    DiscoveryContext,
    DiscoveryJob,
    DomainPlugin,
    JobSpec,
    InsightsExplorer,
    ReviewResult,
)
from dataelf.discovery.domain_registry import DomainRegistry
from dataelf.discovery.explorer_factory import create_explorer
from dataelf.discovery.execution_policy import reviewed_analysis
from dataelf.discovery.prompt_builder import write_discovery_prompt
from dataelf.discovery.workspace import prepare_workspace
from dataelf.discovery.redaction import redact_text, redact_data, secret_values
from dataelf.discovery.run_control import RunControl, RunCancelled, activate_run, check_cancelled, current_run
from dataelf.schemas import new_id, now_utc
from dataelf.stores.sqlite_store import SQLiteStore


logger = logging.getLogger("dataelf.discovery")


class StoreLike(Protocol):
    def save_discovery_job(self, job: DiscoveryJob) -> None: ...
    def add_trace_event(self, job_id: str, event_type: str, payload: dict[str, Any]) -> str: ...
    def save_quality_review(self, review: ReviewResult) -> None: ...


class NullStore:
    def save_discovery_job(self, job: DiscoveryJob) -> None:
        return None

    def add_trace_event(self, job_id: str, event_type: str, payload: dict[str, Any]) -> str:
        logger.debug("trace skipped: %s %s %s", job_id, event_type, payload)
        return ""

    def save_quality_review(self, review: ReviewResult) -> None:
        return None


def run_selected_job(
    spec: JobSpec, config: DataElfConfig, registry: DomainRegistry | None = None,
    *, plugin: DomainPlugin | None = None, explorer: InsightsExplorer | None = None,
    control: RunControl | None = None,
) -> DiscoveryJob:
    """Execute an explicitly selected new workflow. Legacy owns its own runtime."""
    if spec.workflow_policy == 'legacy' or spec.workflow_profile == 'server':
        raise ValueError('New discovery workflow cannot execute legacy or server jobs')
    from .flows import execution_flow, resolve_spec
    saved_spec = None
    if control and control.workspace_path:
        saved_path = Path(control.workspace_path)/'job_spec.json'
        if saved_path.exists():
            saved_spec = JobSpec.from_saved(json.loads(saved_path.read_text()))
    spec = resolve_spec(spec, config, saved_spec)
    config = config.model_copy(update={"workflow_policy": spec.workflow_policy})
    control = control or RunControl()
    control.secrets.update(secret_values(config.model_dump()) | secret_values(os.environ))
    config.ensure_dirs()
    store = _create_store(config)
    domain_registry = registry or DomainRegistry()
    injected_plugin = plugin is not None
    with activate_run(control):
        job = _initialize_job(spec, config, store)
        workspace = prepare_workspace(Path(job.workspace_path), spec)
        control.workspace_path = workspace
        job.artifacts.append(ArtifactRef(
            artifact_id="job_spec", kind="job_spec", path="job_spec.json", role="input",
            producer_stage="core", media_type="application/json",
        ))
        try:
            control.emit("initialization")
            control.check()
            if spec.workflow_profile == "server" and (plugin is None or explorer is None):
                raise ValueError("server profile requires explicit plugin and explorer components")
            plugin = plugin if injected_plugin else domain_registry.load_plugin(spec.domain, config)
            normalized = plugin.normalize_spec(spec)
            if normalized.workflow_policy != spec.workflow_policy:
                raise ValueError("Plugin cannot change the saved workflow selection")
            spec = JobSpec.model_validate(normalized.model_dump())
            execute = execution_flow(spec, plugin.manifest)
            from .domain_services import bind
            bind(workspace, spec.domain, agent_services=plugin.manifest.agent_services,
                 registry=domain_registry, injected=injected_plugin)
            job.spec = spec
            job.context["audit_dirs"] = list(plugin.manifest.audit_dirs)
            prepare_workspace(workspace, spec)
            try:
                # Injected profiles own their resource declarations. Do not
                # implicitly load research resources from the domain directory.
                agent_resources = resolve_domain_resources(
                    domain_registry.domain_path(spec.domain), plugin, spec, config,
                    discover=not injected_plugin,
                )
            except (FileNotFoundError, ValueError) as exc:
                return _fail(job, store, workspace, "agent_resources", "AGENT_RESOURCES_INVALID", redact_text(exc, control.secrets))
            context = DiscoveryContext(
                workspace_path=str(workspace), spec=spec, manifest=plugin.manifest,
                model=config.explorer.pi.model, env=dict(config.env), agent_resources=agent_resources,
            )
            return _run_stages(job, config, store, workspace, plugin, context, explorer, execute)
        except Exception as exc:
            code = "RUN_CANCELLED" if isinstance(exc, RunCancelled) else getattr(exc, "code", f"{control.stage.upper()}_FAILED")
            message = redact_text(exc, secret_values(config.model_dump()))
            return _fail(job, store, workspace, control.stage, code, message)
        finally:
            close = getattr(store, "close", None)
            if callable(close):
                close()


def _stage(name: str) -> None:
    check_cancelled()
    control = current_run()
    if control:
        control.emit(name)


def _run_stages(job, config, store, workspace, plugin, context, explorer, execute):
    spec = job.spec
    _stage("domain_prepare")
    preparation = plugin.prepare(spec, str(workspace), config)
    _trace_stage(store, job, "domain_prepare", preparation)
    if preparation.status != "completed":
        return _fail(job, store, workspace, "domain_prepare", preparation.error_code, preparation.error_message)
    try:
        validate_stage_artifacts(
            workspace, preparation.artifacts,
            authorized_outside=preparation.authorized_outside,
        )
    except ArtifactContractError as exc:
        return _fail(job, store, workspace, "domain_prepare", "STAGE_ARTIFACT_INVALID", str(exc))
    job.artifacts.extend(preparation.artifacts)
    context = context.model_copy(update={
        "domain_context": preparation.context,
        "env": {**context.env, **preparation.env},
        "artifacts": list(job.artifacts),
    })

    _stage("domain_prepared")
    modeler = plugin.create_modeler(spec, config)
    if modeler is not None:
        _stage("domain_modeling")
        modeling = modeler.run(job, context)
        _trace_stage(store, job, "domain_modeling", modeling)
        if modeling.status != "completed":
            return _fail(job, store, workspace, "domain_modeling", modeling.error_code, modeling.error_message)
        try:
            validate_stage_artifacts(workspace, modeling.artifacts)
        except ArtifactContractError as exc:
            return _fail(job, store, workspace, "domain_modeling", "STAGE_ARTIFACT_INVALID", str(exc))
        job.artifacts.extend(modeling.artifacts)
        context = context.model_copy(update={
            "domain_context": {**context.domain_context, **modeling.context},
            "env": {**context.env, **modeling.env},
            "artifacts": list(job.artifacts),
        })

    _stage("prompt_composition")
    contract = plugin.output_contract(spec)
    prompt_path = write_discovery_prompt(job, context, plugin.build_prompt(job, context), contract)
    job.artifacts.append(ArtifactRef(
        artifact_id="discovery_prompt", kind="prompt", path="prompts/discovery_prompt.md",
        role="input", producer_stage="prompt_composer", media_type="text/markdown",
    ))
    context = context.model_copy(update={"prompt_path": str(prompt_path)})
    _stage("explorer")
    explorer = explorer or create_explorer(config)
    return execute(job, config, store, workspace, plugin, context, explorer, contract)


def _create_store(config: DataElfConfig) -> StoreLike:
    if not config.runtime.enable_sqlite:
        return NullStore()
    store = SQLiteStore(config.runtime.sqlite_path)
    store.init_schema()
    return store


def _initialize_job(spec: JobSpec, config: DataElfConfig, store: StoreLike) -> DiscoveryJob:
    control = current_run()
    job_id = (control.job_id if control else None) or new_id("job")
    job = DiscoveryJob(
        job_id=job_id, spec=spec, status="running",
        workspace_path=str((control.workspace_path if control else None) or config.runtime.workspaces_dir / job_id),
    )
    store.save_discovery_job(job)
    store.add_trace_event(job.job_id, "job_initialized", {
        "domain": spec.domain, "objective": spec.objective, "workspace_path": job.workspace_path,
    })
    return job


def _trace_stage(store: StoreLike, job: DiscoveryJob, stage: str, result: Any) -> None:
    control = current_run()
    payload = result.model_dump(mode="json")
    has_environment = "env" in payload
    environment = payload.pop("env", {})
    secrets = secret_values(environment)
    if control:
        control.secrets.update(secrets)
        secrets = control.secrets
    payload = redact_data(payload, secrets)
    # Preserve main's presence-only database trace without persisting values.
    if has_environment:
        payload["env"] = {key: bool(value) for key, value in environment.items()}
    store.add_trace_event(job.job_id, f"{stage}_completed", payload)
    if control:
        # The workspace trace additionally excludes the environment field.
        control.record(f"{stage}_completed", payload)


def _fail(
    job: DiscoveryJob,
    store: StoreLike,
    workspace: Path,
    stage: str,
    error_code: str | None,
    error_message: str | None,
) -> DiscoveryJob:
    code = error_code or f"{stage.upper()}_FAILED"
    control = current_run()
    message = redact_text(error_message or f"{stage} failed.", control.secrets if control else ())
    review = ReviewResult(
        review_id=new_id("review"), job_id=job.job_id, status="skipped",
        warnings=[f"Skipped because {stage} failed ({code}): {message}"],
        metrics={"failed_stage": stage},
    )
    _write_review(workspace, review)
    store.save_quality_review(review)
    return _finalize(job, store, workspace, None, review, code, message)


def _finalize(
    job: DiscoveryJob,
    store: StoreLike,
    workspace: Path,
    plugin: DomainPlugin | None,
    review: ReviewResult,
    error_code: str | None = None,
    error_message: str | None = None,
) -> DiscoveryJob:
    if not error_code:
        _stage("finalization")
    # Preserve intermediate evidence, including artifacts written before a
    # component raised. Never inventory a path outside this run's workspace.
    known = {item.path for item in job.artifacts}
    for path in sorted(workspace.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(workspace).as_posix()
        if any(relative.startswith(directory.rstrip('/') + '/') for directory in job.context.get('audit_dirs', [])):
            # Old submissions and reviewer scratch are audit logs, never output
            # or analysis evidence selected merely because a file exists.
            if relative in known:continue
            job.artifacts.append(ArtifactRef(artifact_id=f'analysis_audit_{len(job.artifacts)}',kind='analysis_audit',
                path=relative,role='log',producer_stage='analysis_review'))
            known.add(relative)
            continue
        if relative in known or relative in {"artifact_manifest.json", "workspace_index.json"}:
            continue
        if not path.resolve().is_relative_to(workspace.resolve()):
            continue
        job.artifacts.append(ArtifactRef(artifact_id=f"workspace_file_{len(job.artifacts)}", kind="workspace_file",
            path=relative, role="evidence", producer_stage="finalization"))
    job.status = "failed" if error_code else "completed"
    job.error_code = error_code
    job.error_message = error_message
    job.updated_at = now_utc()
    write_artifact_manifest(workspace, job.artifacts)
    result_ids = plugin.result_ids(str(workspace)) if plugin and not error_code else []
    index = {
        "job_id": job.job_id,
        "status": job.status,
        "spec": job.spec.model_dump(mode="json"),
        "error": {"code": error_code, "message": error_message} if error_code else None,
        "result_ids": result_ids,
        "context": job.context,
        "review": review.model_dump(mode="json"),
        "artifact_manifest": "artifact_manifest.json",
    }
    (workspace / "workspace_index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    store.save_discovery_job(job)
    store.add_trace_event(job.job_id, "job_finalized", {"status": job.status, "error_code": error_code})
    return job


def _write_review(workspace: Path, review: ReviewResult) -> None:
    path = workspace / "reviews" / "quality_review.json"
    path.write_text(review.model_dump_json(indent=2) + "\n", encoding="utf-8")


def run_job(*args, **kwargs):
    """Compatibility import; all entry selection is outside this behavior kernel."""
    from .entry import run_job as dispatch
    return dispatch(*args, **kwargs)


__all__ = ["NullStore", "run_job", "run_selected_job"]

# Public lifecycle hooks for domain-selected execution flows.
fail_job = _fail
finalize_job = _finalize
write_review = _write_review
