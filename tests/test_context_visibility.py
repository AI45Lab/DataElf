"""The host archive is accessed by role-bound references, outside the business file view."""
import hashlib
import json
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dataelf.context.identity import ARCHIVE_DIR_NAME
from dataelf.context.store import ArchiveStore
from dataelf.context.tools import execute
from dataelf.discovery import workflow
from dataelf.discovery.analysis_review.tools import dispatch
from dataelf.discovery.artifacts import (ArtifactContractError, authorize_diagnostic_log, inventory_artifacts,
                                         is_context_diagnostic_log,
                                         validate_outputs, workspace_files)
from dataelf.discovery.contracts import (ArtifactRef, DiscoveryJob, ExplorerRunResult, JobSpec,
                                         OutputArtifactSpec, OutputContract, ReviewResult)
from dataelf.discovery.domain_services import bind
from dataelf.discovery.legacy import completion
from tests.test_ai_index_analysis_review import setup
from tests.test_context_identity import archive_workspace, business_database, business_snapshot


def write(root, relative, value):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)
    return path


def write_host_log(root, relative, value):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    assert authorize_diagnostic_log(root, path) == path
    path.write_text(value)
    return path


@pytest.fixture
def case(tmp_path, request):
    mode = getattr(request, "param", "delete")
    with archive_workspace(tmp_path, mode) as workspace:
        yield from prepared_case(workspace, mode)


def prepared_case(tmp_path, mode):
    context, spec, _ = setup(tmp_path)
    context.update(domain=spec.domain, workflow_policy=spec.workflow_policy)
    bind(tmp_path, spec.domain)
    reviewer = ArchiveStore(tmp_path, "analysis:formal:candidate-a:reviewer", journal_mode=mode)
    saved = reviewer.save(b'{"verified": true}', raw=True, tool="check")
    private_path = f"{ARCHIVE_DIR_NAME}/objects/{saved['hash']}"
    other_private = [".pi-tmp/session.json", "reviews/audit.json", "submissions/audit.json"]
    for relative in other_private:
        write(tmp_path, relative, "{}")
    journal = "ontology/runs/demo/sessions/001/context_offload.jsonl"
    write_host_log(tmp_path, journal, "{}")
    (tmp_path / "public").mkdir()
    (tmp_path / "public/alias.json").symlink_to(tmp_path / private_path)
    (tmp_path / "public/linked").symlink_to(reviewer.root / "objects", target_is_directory=True)
    request = write(tmp_path, "reviews/author/context.json", json.dumps(context))
    try:
        yield tmp_path, spec, private_path, journal, request, reviewer, saved["ref"]
    finally:
        reviewer.close()


@pytest.mark.parametrize("case", ["delete", "wal"], indirect=True)
@pytest.mark.parametrize("route", ["modern", "legacy"])
@pytest.mark.parametrize("finish", ["success", "failure"])
def test_terminal_inventory_is_authorized(case, route, finish):
    workspace, spec, private_path, journal, _, reviewer, ref = case
    declared = [private_path, f"public/../{ARCHIVE_DIR_NAME}/index.sqlite", ".pi-tmp/session.json",
                "domain_services.json", "public/alias.json", journal, "raw/values.json"]
    second_log = "reviews/analysis/sessions/002/context_offload.jsonl"
    write_host_log(workspace, second_log, "{}")
    job = DiscoveryJob(job_id="fixture", spec=spec, workspace_path=str(workspace),
                       artifacts=[ArtifactRef(artifact_id=f"declared_{i}", kind="file", role="evidence",
                                              path=relative, producer_stage="test")
                                  for i, relative in enumerate(declared)])
    store = workflow.NullStore()
    if finish == "success":
        finalize = workflow.finalize_job if route == "modern" else completion._finalize
        review = ReviewResult(review_id="review", job_id=job.job_id, status="pass")
        result = finalize(job, store, workspace, None, review)
        assert result.status == "completed"
    else:
        fail = workflow.fail_job if route == "modern" else completion._fail
        result = fail(job, store, workspace, "analysis", "TEST_INTERRUPTED", "Test fixture")
        assert result.status == "failed"
    manifest = json.loads((workspace / "artifact_manifest.json").read_text())["artifacts"]
    assert manifest == [a.model_dump(mode="json") for a in result.artifacts]
    roles = {a["path"]: a["role"] for a in manifest}
    assert not set(declared[:-2]).intersection(roles)
    assert not any(p.startswith((ARCHIVE_DIR_NAME + "/", ".pi-tmp/")) for p in roles)
    assert roles[journal] == roles[second_log] == "log"
    assert roles["raw/values.json"] == "evidence"
    assert "insights/final_brief.md" in roles
    assert execute(reviewer, "context_read", {"ref": ref})["text"] == '{"verified": true}'


def test_business_tools_separate_private_files_and_audit(case):
    workspace, _, private_path, journal, request, reviewer, ref = case
    denied = [private_path, "public/../" + private_path, "public/linked/" + Path(private_path).name,
              "public/alias.json", ".pi-tmp/session.json", "domain_services.json", "reviews/audit.json",
              "submissions/audit.json", journal]
    # A business directory may itself contain a source folder named 'context'.
    write(workspace, "raw/context/record.json", '{"value": 0}')
    listed = dispatch(request, "analysis_inspect", {"resource": "files", "limit": 100})["paths"]
    assert "raw/context/record.json" in listed
    assert not any(path.startswith((ARCHIVE_DIR_NAME + "/", ".pi-tmp/", "submissions/", "reviews/")) for path in listed)
    assert not set(listed).intersection(denied)
    for path in denied:
        for tool in ("analysis_read", "ai_index_register"):
            with pytest.raises(ArtifactContractError, match="context_read"):
                dispatch(request, tool, {"path": path})
    assert dispatch(request, "analysis_read", {"path": "raw/context/record.json"})["text"] == '{"value": 0}'
    record = dispatch(request, "ai_index_register", {"path": "raw/context/record.json"})["query"]
    assert record["outcome"] == "success_data"
    assert execute(reviewer, "context_read", {"ref": ref})["text"] == '{"verified": true}'


def test_reviewer_can_read_its_bound_snapshot_and_scratch(case):
    from dataelf.ontology.collaboration import ReviewLedger

    workspace, _, _, _, original_request, _, _ = case
    context = json.loads(original_request.read_text())
    snapshot = workspace / "submissions/candidate/files"
    scratch = workspace / "reviews/reviewer/scratch"
    write(snapshot, "answer.md", "Bound approved claim")
    write(snapshot, "reviews/context_offload.jsonl", "Snapshot business evidence")
    write(scratch, "calc/result.json", '{"recomputed": 1}')
    relative = "reviews/analysis/sessions/001/context_offload.jsonl"
    scratch_file = write(scratch, relative, "Private recomputation")
    (scratch / "outside-link").symlink_to(workspace / "reviews/audit.json")
    context.update(role="reviewer", review_snapshot=str(snapshot), review_scratch=str(scratch))
    request = write(workspace, "reviews/reviewer/context.json", json.dumps(context))
    listed = dispatch(request, "analysis_inspect", {"resource": "files"})["paths"]
    assert listed == ["answer.md", "reviews/context_offload.jsonl"]
    assert dispatch(request, "analysis_read", {"path": "reviews/context_offload.jsonl"})["text"] == "Snapshot business evidence"
    assert dispatch(request, "analysis_read", {"path": "answer.md"})["text"] == "Bound approved claim"
    assert dispatch(request, "analysis_read", {"path": "scratch/calc/result.json"})["text"] == '{"recomputed": 1}'
    assert dispatch(request, "analysis_read", {"path": "scratch/" + relative})["text"] == "Private recomputation"
    assert ReviewLedger(workspace, "analysis").dependency(context, "scratch/" + relative) == scratch_file
    with pytest.raises(ArtifactContractError, match="resolves outside workspace"):
        dispatch(request, "analysis_read", {"path": "scratch/outside-link"})


@pytest.mark.parametrize("route", ["legacy", "reviewed-disabled"])
def test_business_context_directory_remains_in_delivery(tmp_path, route, monkeypatch):
    from dataelf.discovery.policies import CLI_SKILL_REVIEW

    policy = "legacy" if route == "legacy" else CLI_SKILL_REVIEW
    if route == "reviewed-disabled":
        monkeypatch.setenv("DATAELF_CONTEXT_OPTIONS", '{"enabled":false}')
    spec = JobSpec(domain="ai_index", objective="Summarize the observations", workflow_policy=policy)
    job = DiscoveryJob(job_id="fixture", spec=spec, workspace_path=str(tmp_path))
    contract = OutputContract(contract_id="report", artifacts=[
        OutputArtifactSpec(artifact_id="report", kind="report", path="context/report.md"),
    ])
    (tmp_path / "reviews").mkdir()
    directory = business_database(tmp_path)
    write(tmp_path, "context/notes.json", '{"value": 0}')
    fingerprint = business_snapshot(directory)
    store = workflow.NullStore()
    decision = ReviewResult(review_id="review", job_id=job.job_id, status="pass")
    if route == "legacy":
        explorer, plugin = Mock(), Mock()
        explorer.run.return_value = ExplorerRunResult(status="completed")
        plugin.review.return_value = decision
        plugin.result_ids.return_value = ["report"]
        result = completion.execute(job, None, store, tmp_path, plugin, {}, explorer, contract)
        explorer.run.assert_called_once_with(job, {})
        plugin.review.assert_called_once_with(job, str(tmp_path))
    else:
        job.artifacts, warnings = validate_outputs(tmp_path, contract)
        assert not warnings
        result = workflow.finalize_job(job, store, tmp_path, None, decision)
    assert result.status == "completed"
    manifest = json.loads((tmp_path / "artifact_manifest.json").read_text())["artifacts"]
    assert manifest == [a.model_dump(mode="json") for a in result.artifacts]
    roles = {a["path"]: a["role"] for a in manifest}
    assert roles["context/report.md"] == "output" and roles["context/notes.json"] == "evidence"
    assert roles["context/index.sqlite"] == "evidence"
    assert business_snapshot(directory) == fingerprint
    if route == "reviewed-disabled":
        request = write(tmp_path, "reviews/analyst/task.json", json.dumps({
            "workspace": str(tmp_path), "role": "analyst", "workflow_policy": policy, "domain": spec.domain,
        }))
        assert "context/notes.json" in dispatch(request, "analysis_inspect", {"resource": "files"})["paths"]
        assert dispatch(request, "analysis_read", {"path": "context/report.md"})["text"] == "Business report"
        assert dispatch(request, "ai_index_register", {"path": "context/notes.json"})["query"]["outcome"] == "success_data"


@pytest.mark.parametrize("kind", ["empty_directory", "business_sqlite", "regular_file"])
def test_preexisting_business_context_with_active_archive(tmp_path, kind):
    from dataelf.context.launch import configure, role_options
    from dataelf.discovery.policies import CLI_SKILL_REVIEW

    business = tmp_path / "context"
    report = business / "report.md"
    if kind == "business_sqlite":
        business_database(tmp_path)
        fingerprint = business_snapshot(business)
    elif kind == "regular_file":
        report = write(tmp_path, "context", "Preexisting business file")
    else:
        business.mkdir()
    task = {"workspace": str(tmp_path), "workflow_policy": CLI_SKILL_REVIEW}
    options = role_options(task, {"DATAELF_CONTEXT_OPTIONS": '{"enabled":true}'})
    assert options.enabled and configure({}, task, tmp_path, options)
    with closing(ArchiveStore(tmp_path, "analysis_author")) as store:
        ref = store.save(b"archived result", raw=True)["ref"]
        assert execute(store, "context_read", {"ref": ref})["text"] == "archived result"
        assert store.root == tmp_path / ARCHIVE_DIR_NAME
    if kind == "empty_directory":
        report.write_text("Business report created after role startup")
    contract = OutputContract(contract_id="business", artifacts=[
        OutputArtifactSpec(artifact_id="answer", kind="report", path=str(report.relative_to(tmp_path)))])
    artifacts, warnings = validate_outputs(tmp_path, contract)
    assert not warnings
    spec = JobSpec(domain="synthetic", objective="Report on the supplied inputs", workflow_policy=CLI_SKILL_REVIEW)
    job = DiscoveryJob(job_id="fixture", spec=spec, workspace_path=str(tmp_path), artifacts=artifacts)
    decision = ReviewResult(review_id="review", job_id=job.job_id, status="pass")
    result = workflow.finalize_job(job, workflow.NullStore(), tmp_path, None, decision)
    assert result.status == "completed"
    records = json.loads((tmp_path / "artifact_manifest.json").read_text())["artifacts"]
    files = {row["path"]: row for row in records}
    output = files[report.relative_to(tmp_path).as_posix()]
    assert output["role"] == "output"
    assert output["checksum"] == "sha256:" + hashlib.sha256(report.read_bytes()).hexdigest()
    assert all(Path(name).parts[0] not in {ARCHIVE_DIR_NAME, ".pi-tmp", "domain_services.json"} for name in files)
    if kind == "business_sqlite":
        assert files["context/index.sqlite"]["role"] == "evidence"
        assert business_snapshot(business) == fingerprint


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("view", ["business_listing", "inventory", "selected_files"])
def test_business_folder_uses_single_directory_scan(tmp_path, monkeypatch, registered, view):
    from dataelf.discovery.analysis_review.submissions import selected_files

    folder = tmp_path / "context"
    folder.mkdir()
    for number in range(500):
        (folder / f"{number}.txt").touch()
    registry = tmp_path / ".dataelf-context-logs.json"
    if registered:
        host = tmp_path / "sessions/one/context_offload.jsonl"
        host.parent.mkdir(parents=True)
        authorize_diagnostic_log(tmp_path, host)
    calls = {"scandir": 0, "listdir": 0, "open": 0, "decode": 0}

    def counted(name, target):
        original = getattr(os, name)
        def count(path, *args, **kwargs):
            if path == target or path == str(target):
                calls[name] += 1
            return original(path, *args, **kwargs)
        return count

    for name, target in [("scandir", folder), ("listdir", folder), ("open", registry)]:
        monkeypatch.setattr(os, name, counted(name, target))
    decode = json.loads

    def counted_decode(value, *args, **kwargs):
        result = decode(value, *args, **kwargs)
        if isinstance(result, dict) and "logs" in result:
            calls["decode"] += 1
        return result

    monkeypatch.setattr(json, "loads", counted_decode)
    if view == "business_listing":
        files = list(workspace_files(tmp_path, business=True))
    elif view == "inventory":
        files = inventory_artifacts(tmp_path, [])
    else:
        files = selected_files(tmp_path, folders=["context"])
    assert len(files) == 500
    assert calls == {"scandir": 1, "listdir": 0, "open": 1, "decode": int(registered)}


class WholeWorkspaceSubmission:
    submission_dirs = (".", ARCHIVE_DIR_NAME, f"{ARCHIVE_DIR_NAME}/objects", "archive_link/objects")
    writable_dirs = ("context",)

    @staticmethod
    def source_schemas(role):
        return {}

    @staticmethod
    def validate_submission(workspace, contract, spec):
        return validate_outputs(workspace, contract)


@pytest.mark.parametrize("directory", [
    "ontology/runs/r/sessions/s", "reviews/sessions/s", "reviews/analysis/sessions/s",
    "reviews/graph/collaboration/requests/r/sessions/s", "arbitrary/nested",
])
def test_diagnostic_log_must_be_registered_by_a_host_session(tmp_path, directory):
    relative = Path(directory, "context_offload.jsonl")
    path = write(tmp_path, relative, "role output")
    assert not is_context_diagnostic_log(relative, tmp_path)
    assert not is_context_diagnostic_log(path, tmp_path)
    assert not (tmp_path / ".dataelf-context-logs.json").exists()
    assert authorize_diagnostic_log(tmp_path, path) == path
    assert is_context_diagnostic_log(relative, tmp_path) and is_context_diagnostic_log(path, tmp_path)
    assert not is_context_diagnostic_log(tmp_path.parent / relative, tmp_path)
    assert not is_context_diagnostic_log(relative.with_name("report.jsonl"), tmp_path)


class QuarterlyObservations(WholeWorkspaceSubmission):
    @staticmethod
    def evidence(workspace):
        # All evidence is provided by the two request sources in this synthetic domain.
        return SimpleNamespace(sources=lambda: [], reviewer_dependencies=lambda family: {})

    writable_dirs = ("context", "graphs/research/deliverables", "ontology/runs/biz")


def custom_graph_session(workspace, monkeypatch):
    """The pipeline owns session registration, including injected agents without a Pi launcher."""
    from dataelf.discovery.policies import CLI_SKILL_REVIEW
    from dataelf.ontology import run_ontology
    from dataelf.ontology.config import OntologyConfig
    from tests.test_common_ontology import retail_contract, retail_request

    monkeypatch.setenv("DATAELF_CONTEXT_OPTIONS", '{"enabled":true,"sqlite_journal_mode":"delete"}')
    request = retail_request(workspace).model_copy(update={"workflow_policy": CLI_SKILL_REVIEW})
    bind(workspace, request.domain, agent_services="tests.test_context_visibility:QuarterlyObservations")
    logs = []

    def bridge(task, op, **args):
        result = subprocess.run([sys.executable, "-m", "dataelf.context.bridge", str(task)],
                                input=json.dumps({"op": op, "args": args}), text=True, capture_output=True,
                                cwd=Path(__file__).resolve().parents[1], timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout)

    def agent(role, context, directory, config):
        assert len(logs) < 2, "Unexpected retry in the deterministic graph fixture"
        log = directory / "context_offload.jsonl"
        assert directory.parent.parent.parent == workspace / "graphs/research/runs"
        assert is_context_diagnostic_log(log, workspace)  # Before the agent runs any bridge or activation.
        task = write(directory, "context.json", json.dumps({**context, "role": role}))
        assert bridge(task, "setup")["diagnostic_path"] == str(log)
        data = "Quarterly observations " * 100
        saved = bridge(task, "offload", session=directory.name, kind="custom_text",
                       event={"toolName": "inspect_observations", "toolCallId": "counts",
                              "content": [{"type": "text", "text": data}]})
        assert bridge(task, "context_read", ref=saved["ref"])["text"] == data
        assert [json.loads(row)["event"] for row in log.read_text().splitlines()] == [
            "initialized", "persisted", "context_read"]
        logs.append(log.relative_to(workspace).as_posix())
        if role == "modeler":
            return retail_contract().model_dump(mode="json")
        return {"verdict": "approve", "summary": "Checked retail graph", "issues": []}

    graph = run_ontology(request, config=OntologyConfig(output_subdir="graphs/research"), agent=agent)
    assert graph.status == "completed", graph.error_message
    assert len(logs) == 2
    return logs


@pytest.mark.parametrize("route", ["modern", "legacy"])
def test_required_business_jsonl_retains_role_and_checksum_through_delivery(tmp_path, route, monkeypatch):
    from dataelf.discovery.analysis_review.submissions import freeze, install
    from dataelf.discovery.policies import CLI_SKILL_REVIEW

    business = ["context/context_offload.jsonl", "graphs/research/deliverables/context_offload.jsonl",
                "ontology/runs/biz/sessions/001/context_offload.jsonl"]
    undeclared = "insights/context_offload.jsonl"
    checksums = {}
    contents = {}
    for i, path in enumerate(business):
        contents[path] = json.dumps({"period": i + 1, "count": i * 12}) + "\n"
        write(tmp_path, path, contents[path])
        checksums[path] = "sha256:" + hashlib.sha256(contents[path].encode()).hexdigest()
    write(tmp_path, undeclared, '{"source":"observations"}\n')
    logs = custom_graph_session(tmp_path, monkeypatch)
    private = {*logs, ".dataelf-context-logs.json"}
    spec = JobSpec(domain="retail", objective="Deliver the observed quarterly counts",
                   workflow_policy=CLI_SKILL_REVIEW if route == "modern" else "legacy")
    outputs = [OutputArtifactSpec(artifact_id=f"counts_{i}", kind="dataset", path=path,
                                  media_type="application/x-ndjson", required=True) for i, path in enumerate(business)]
    contract = OutputContract(contract_id="quarterly", artifacts=outputs)
    artifacts, warnings = validate_outputs(tmp_path, contract)
    assert not warnings and [(a.path, a.role, a.checksum) for a in artifacts] == [
        (path, "output", checksum) for path, checksum in checksums.items()]
    for path in private:
        with pytest.raises(ArtifactContractError, match="Host files"):
            validate_outputs(tmp_path, contract.model_copy(update={"artifacts": [outputs[0].model_copy(update={"path": path})]}))
    job = DiscoveryJob(job_id="quarterly", spec=spec, workspace_path=str(tmp_path))
    store = workflow.NullStore()
    review = ReviewResult(review_id="review", job_id=job.job_id, status="pass")
    if route == "modern":
        context = {"workspace": str(tmp_path), "role": "analyst", "spec": spec.model_dump(mode="json"),
                   "domain": spec.domain, "workflow_policy": spec.workflow_policy, "contract": contract.model_dump(mode="json")}
        request = write(tmp_path, "reviews/analysis/sessions/0001_analyst/context.json", json.dumps(context))
        query = {"resource": "files", "limit": 100}
        listed = []
        while query:
            page = dispatch(request, "analysis_inspect", query)
            listed.extend(page["paths"])
            query = (page.get("next_request") or {}).get("arguments")
        assert {*business, undeclared} <= set(listed) and private.isdisjoint(listed)
        for path in business:
            assert dispatch(request, "analysis_read", {"path": path})["text"] == contents[path]
        for path in private:
            with pytest.raises(ArtifactContractError, match="context_read"):
                dispatch(request, "analysis_read", {"path": path})
        submission = freeze(context, "quarterly", response_path=business[0])
        assert private.isdisjoint(submission["files"])
        assert submission["response"] == contents[business[0]]
        for path in business:
            assert submission["files"][path] == checksums[path].removeprefix("sha256:")
        decision = {"submission_id": submission["submission_id"], "submission_hash": submission["submission_hash"],
                    "verdict": "approve", "task_assessment": "fulfilled", "summary": "Observations checked",
                    "checks": [{"location": business[0], "method": "compare JSONL rows", "evidence": business, "result": "match"}]}
        job.artifacts = install(tmp_path, submission, decision)
        result = workflow.finalize_job(job, store, tmp_path, None, review)
    else:
        explorer, plugin = Mock(), Mock()
        explorer.run.return_value = ExplorerRunResult(status="completed")
        plugin.review.return_value = review
        plugin.result_ids.return_value = [output.artifact_id for output in outputs]
        result = completion.execute(job, None, store, tmp_path, plugin, {}, explorer, contract)
        plugin.review.assert_called_once_with(job, str(tmp_path))
    assert result.status == "completed"
    manifest = json.loads((tmp_path / "artifact_manifest.json").read_text())["artifacts"]
    assert manifest == [a.model_dump(mode="json") for a in result.artifacts]
    rows = {a["path"]: a for a in manifest}
    assert ".dataelf-context-logs.json" not in rows
    assert all(rows[p]["role"] == "output" and rows[p]["checksum"] == checksums[p] for p in business)
    assert rows[undeclared]["role"] == "evidence" and all(rows[log]["role"] == "log" for log in logs)


def test_domain_submission_scope_cannot_include_private_archive(tmp_path):
    from dataelf.discovery.analysis_review.submissions import freeze, verify

    bind(tmp_path, "synthetic", agent_services=__name__ + ":WholeWorkspaceSubmission")
    report = write(tmp_path, "context/report.md", "Published answer")
    with closing(ArchiveStore(tmp_path, "analysis:formal:binding:reviewer")) as archive:
        key = archive.save(b"private reviewer trace", raw=True)["hash"]
    private = tmp_path / ARCHIVE_DIR_NAME
    (tmp_path / "archive_link").symlink_to(private, target_is_directory=True)
    (tmp_path / "private_alias.txt").symlink_to(private / "objects" / key)
    write(tmp_path, ".pi-tmp/stdout", "private output")
    write(tmp_path, "reviews/log.json", "review history")
    write_host_log(tmp_path, "ontology/runs/demo/sessions/001/context_offload.jsonl", "archive installation log")
    output = OutputArtifactSpec(artifact_id="answer", kind="report", path="context/report.md")
    contract = OutputContract(contract_id="business", artifacts=[output])
    context = {"workspace": str(tmp_path), "spec": {"domain": "synthetic"}, "contract": contract.model_dump()}
    submission = freeze(context, "ok", response_path=output.path)
    assert submission["files"] == {output.path: hashlib.sha256(report.read_bytes()).hexdigest()}
    assert submission["response"] == report.read_text()
    frozen = verify(tmp_path, submission)
    assert list(frozen.rglob("*.md")) == [frozen / output.path]
    assert freeze(context, "ok", response_path=output.path) == submission
    for alias in (str(private / "index.sqlite"), "archive_link/objects/" + key, "private_alias.txt"):
        with pytest.raises(ArtifactContractError, match="context_read"):
            freeze(context, "private-response", response_path=alias)
        with pytest.raises(ArtifactContractError, match="Host files"):
            validate_outputs(tmp_path, contract.model_copy(update={"artifacts": [output.model_copy(update={"path": alias})]}))


def test_bound_graph_bundle_is_filtered_in_workspace_scope(tmp_path):
    from dataelf.discovery.analysis_review.submissions import selected_files
    from dataelf.ontology.graph import GraphService
    from tests.test_common_ontology import retail_contract, retail_request

    root = tmp_path / "ontology/graphs"
    service = GraphService(root, tmp_path)
    ref = service.workspace("create", graph_id="sample", review_policy="required")
    service.materialize(ref, retail_contract(), retail_request(tmp_path).sources)
    service.review(ref, service.binding(service.state(ref)), {"verdict": "approve", "summary": "checked", "issues": []})
    published = service.commit(ref, expected_base=None, idempotency_key="once")
    assert published.status == "completed"
    bundle = service.store.path(service.ref(published.graph_ref))
    with closing(ArchiveStore(tmp_path, "analysis:formal:candidate:reviewer")) as store:
        row = store.save(b"private graph review", raw=True)
        (bundle / "private-alias.txt").symlink_to(store.root / "objects" / row["hash"])
    refs = [published.graph_ref.model_dump(exclude_none=True)]
    files = selected_files(tmp_path, root, refs, folders=())
    graph = bundle / "graph.nq"
    assert files[graph.relative_to(tmp_path).as_posix()] == hashlib.sha256(graph.read_bytes()).hexdigest()
    assert (bundle / "private-alias.txt").relative_to(tmp_path).as_posix() not in files
    (tmp_path / "graph-alias").symlink_to(tmp_path / ARCHIVE_DIR_NAME, target_is_directory=True)
    with pytest.raises(ArtifactContractError, match="context_read"):
        selected_files(tmp_path, tmp_path / "graph-alias", refs, folders=())
