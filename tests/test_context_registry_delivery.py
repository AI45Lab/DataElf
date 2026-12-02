"""A diagnostic I/O error leaves the graph, approved report and prior log usable."""
import errno
import hashlib
import json
import os
from pathlib import Path

import pytest

from dataelf.context import launch
from dataelf.context.diagnostics import record
from dataelf.discovery import workflow
from dataelf.discovery.analysis_review.submissions import freeze, install
from dataelf.discovery.analysis_review.tools import dispatch
from dataelf.discovery.artifacts import ArtifactContractError, registered_diagnostic_logs, validate_outputs
from dataelf.discovery.contracts import DiscoveryJob, JobSpec, OutputArtifactSpec, OutputContract, ReviewResult
from dataelf.discovery.domain_services import bind
from dataelf.discovery.legacy import completion
from dataelf.discovery.policies import CLI_SKILL_REVIEW
from dataelf.ontology import run_ontology
from dataelf.ontology.artifacts import validate_result
from dataelf.ontology.config import OntologyConfig
from tests.test_common_ontology import retail_contract, retail_request
from tests.test_context_visibility import write


REGISTRY = ".dataelf-context-logs.json"
LOCK = ".dataelf-context-logs.lock"
TEMP_PREFIX = ".dataelf-context-logs.tmp."


def diagnostic_events(stderr):
    prefix = "CONTEXT_DIAGNOSTIC "
    return [json.loads(line.removeprefix(prefix))["event"]
            for line in stderr.splitlines() if line.startswith(prefix)]


@pytest.mark.parametrize("io_failure", [False, True], ids=["registered", "registration_eio"])
def test_pipeline_owns_one_optional_registration_per_custom_agent_session(tmp_path, monkeypatch, capsys, io_failure):
    request = retail_request(tmp_path).model_copy(update={"workflow_policy": CLI_SKILL_REVIEW})
    bind(tmp_path, request.domain, agent_services="tests.test_context_visibility:QuarterlyObservations")
    monkeypatch.setenv("DATAELF_CONTEXT_OPTIONS", '{"enabled":true,"sqlite_journal_mode":"delete"}')
    real_authorize = launch.authorize_diagnostic_log
    attempts = []
    def authorize(workspace, path):
        attempts.append(path)
        if io_failure:
            raise OSError(errno.EIO, "simulated optional registry error")
        return real_authorize(workspace, path)

    monkeypatch.setattr(launch, "authorize_diagnostic_log", authorize)
    sessions = []
    def agent(role, task, directory, settings):
        assert len(sessions) < 2, "Unexpected extra modeler/reviewer session"
        assert task["_diagnostic_log_attempted"] is True
        sessions.append((role, directory))
        record(directory / "context.json", "custom_role_started", workspace=tmp_path, role=role)
        if role == "modeler":
            return retail_contract().model_dump(mode="json")
        assert task["validation"]["status"] == "valid" and Path(task["graph_path"]).is_file()
        return {"verdict": "approve", "summary": "Verified candidate graph against the input observations", "issues": []}

    graph = run_ontology(request, config=OntologyConfig(output_subdir="graphs/research"), agent=agent)
    assert graph.status == "completed", graph.error_message
    assert validate_result(graph) is None
    assert graph.revision_id and Path(graph.nquads_path).stat().st_size > 0
    assert [role for role, _ in sessions] == ["modeler", "reviewer"]
    logs = [session / "context_offload.jsonl" for _, session in sessions]
    assert attempts == logs
    events = diagnostic_events(capsys.readouterr().err)
    if io_failure:
        assert events == ["diagnostic_registration_failed", "custom_role_started"] * 2
        assert not any(path.exists() for path in logs)
        assert not registered_diagnostic_logs(tmp_path)
    else:
        assert not events
        assert registered_diagnostic_logs(tmp_path) == {path.relative_to(tmp_path).as_posix() for path in logs}
        assert [json.loads(path.read_text())["event"] for path in logs] == ["custom_role_started"] * 2


def interrupt_temp_write(fd, data, original_write, fragments):
    """Simulate both a real short write and the next write failing on that same file."""
    target = Path(os.readlink(f"/proc/self/fd/{fd}"))
    if not target.name.startswith(TEMP_PREFIX):
        return original_write(fd, data)
    if not fragments:
        size = original_write(fd, data[:len(data) // 2])
        fragments.append((target, bytes(data[:size])))
        return size
    assert target == fragments[0][0] and target.read_bytes() == fragments[0][1]
    with pytest.raises(json.JSONDecodeError):
        json.loads(target.read_bytes())
    fragments.append((target, b""))
    raise OSError(errno.ENOSPC, "simulated write failure after a partial diagnostic registry record")


@pytest.mark.parametrize("route", ["modern", "legacy"])
def test_registry_short_write_preserves_delivery_and_first_log(tmp_path, monkeypatch, capsys, route):
    bind(tmp_path, "synthetic", agent_services="tests.test_context_visibility:WholeWorkspaceSubmission")
    spec = JobSpec(domain="synthetic", objective="Report the observed counts", workflow_policy=CLI_SKILL_REVIEW)
    report = "context/report.md"
    output = OutputArtifactSpec(artifact_id="observations", kind="report", path=report)
    contract = OutputContract(contract_id="observation-report", artifacts=[output])
    task = {"workspace": str(tmp_path), "workflow_policy": spec.workflow_policy, "domain": spec.domain,
            "role": "analyst", "spec": spec.model_dump(mode="json"), "contract": contract.model_dump(mode="json")}
    env = {"DATAELF_CONTEXT_OPTIONS": '{"enabled":true,"sqlite_journal_mode":"delete"}'}
    # Outside the built-in reviews/ exclusion: only actual registration can hide this file.
    first = write(tmp_path, "host_sessions/0001_analyst/context.json", json.dumps(task))
    first_log = first.with_name("context_offload.jsonl")
    assert launch.activate_role(task, env, workspace=tmp_path, context_path=first).ready
    record(first, "initialized", workspace=tmp_path)
    original = (tmp_path / REGISTRY).read_bytes()
    first_bytes = first_log.read_bytes()
    assert json.loads(first_bytes)["event"] == "initialized"
    assert (tmp_path / LOCK).is_file()

    second = write(tmp_path, "host_sessions/0002_analyst/context.json", json.dumps(task))
    fragments = []
    write_bytes = os.write
    with monkeypatch.context() as injection:
        injection.setattr(os, "write", lambda fd, data: interrupt_temp_write(fd, data, write_bytes, fragments))
        activation = launch.activate_role(task, env, workspace=tmp_path, context_path=second)
    assert len(fragments) == 2 and not list(tmp_path.glob(TEMP_PREFIX + "*"))
    assert activation.ready and activation.options.result_offload_enabled
    record(second, "initialized", workspace=tmp_path)
    assert not second.with_name("context_offload.jsonl").exists()
    assert diagnostic_events(capsys.readouterr().err) == ["diagnostic_registration_failed", "initialized"]
    first_relative = first_log.relative_to(tmp_path).as_posix()
    assert (tmp_path / REGISTRY).read_bytes() == original
    assert registered_diagnostic_logs(tmp_path) == {first_relative}

    # A previous process could have been killed before removing its temporary file.
    orphan = TEMP_PREFIX + "prior-attempt"
    write(tmp_path, orphan, "partial diagnostic metadata")
    private = {REGISTRY, LOCK, orphan}
    report_bytes = write(tmp_path, report, "Observed counts increased from zero to twelve.\n").read_bytes()
    expected_hash = hashlib.sha256(report_bytes).hexdigest()
    hidden = private | {first_relative}
    listing = dispatch(second, "analysis_inspect", {"resource": "files", "limit": 100})["paths"]
    assert report in listing and hidden.isdisjoint(listing)
    for name in hidden:
        with pytest.raises(ArtifactContractError, match="context_read"):
            dispatch(second, "analysis_read", {"path": name})
        with pytest.raises(ArtifactContractError, match="Host files"):
            validate_outputs(tmp_path, contract.model_copy(update={"artifacts": [output.model_copy(update={"path": name})]}))
    assert dispatch(second, "analysis_read", {"path": report})["text"] == report_bytes.decode()
    submitted = freeze(task, "submitted", response_path=report)
    assert submitted["files"][report] == expected_hash and hidden.isdisjoint(submitted["files"])
    checks = [{"location": report, "method": "compare observations", "evidence": [report], "result": "match"}]
    approval = {"submission_id": submitted["submission_id"], "submission_hash": submitted["submission_hash"],
                "verdict": "approve", "task_assessment": "fulfilled", "summary": "Both counts match", "checks": checks}
    installed = install(tmp_path, submitted, approval)
    validated, warnings = validate_outputs(tmp_path, contract)
    assert not warnings and validated == installed
    assert (tmp_path / report).read_bytes() == report_bytes
    approved_manifest = json.loads((tmp_path / "reviews/analysis/approved.json").read_text())
    assert approved_manifest["submission_hash"] == submitted["submission_hash"]

    job_spec = spec if route == "modern" else spec.model_copy(update={"workflow_policy": "legacy"})
    job = DiscoveryJob(job_id="observations", spec=job_spec, workspace_path=str(tmp_path), artifacts=installed)
    review = ReviewResult(review_id="review", job_id=job.job_id, status="pass")
    finalize = workflow.finalize_job if route == "modern" else completion._finalize
    result = finalize(job, workflow.NullStore(), tmp_path, None, review)
    assert result.status == "completed"
    manifest = json.loads((tmp_path / "artifact_manifest.json").read_text())["artifacts"]
    rows = {artifact["path"]: artifact for artifact in manifest}
    assert private.isdisjoint(rows) and rows[first_relative]["role"] == "log"
    assert rows[report]["role"] == "output" and rows[report]["checksum"] == "sha256:" + expected_hash
    assert first_log.read_bytes() == first_bytes and (tmp_path / REGISTRY).read_bytes() == original

    (tmp_path / REGISTRY).write_bytes(b'{"logs": [')
    with pytest.raises(ArtifactContractError, match="Invalid host diagnostic registry"):
        registered_diagnostic_logs(tmp_path)
