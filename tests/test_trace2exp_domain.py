"""Run the registered domain with synthetic WT data and a local Pi test double."""

import json
import sys
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from dataelf.config import DataElfConfig, ExplorerConfig, PiConfig, RuntimeConfig
from dataelf.discovery.agent_resources import resolve_domain_resources
from dataelf.discovery.contracts import JobSpec
from dataelf.discovery.domain_registry import DomainRegistry
from dataelf.discovery.entry import run_job
from dataelf.domains.trace2exp import source
from dataelf.domains.trace2exp.config import Trace2ExpConfig
from dataelf.domains.trace2exp.outline import MAX_OUTLINE_BYTES, OUTLINE, build_outline


RAW = "raw/trace2exp/record.json"
TRAJECTORY = "tables/trace2exp/trajectory.json"
RESULT = "results/extraction.json"
INDEX = "experience/index.yaml"
PUBLIC = "experience/exp-public-api.json"
FILTERS = {"job_id": "job-1", "session_id": "session-1", "record_id": "record-1", "reward": 0}
EXPERIENCE = {
    "name": "check_column_units",
    "kind": "failure_lesson",
    "description": "核对列单位后再计算总计。",
    "trigger": "合计含有不同单位的数据列时。",
    "content": "先从表头确认每列的单位，再把所有数值换算成同一单位后求和。",
    "tags": ["units"],
    "evidence": [{"pointer": "/chosen_trace/0/content", "quote": "mixed units"}],
}


@pytest.fixture
def wt_record(monkeypatch):
    row = {
        "id": "record-1", "job_id": "job-1", "session_id": "session-1",
        "step_id": "step-3", "created_at": "2026-12-10T08:00:00Z",
        "reward": 0, "env_name": "example_env", "is_session_completed": True,
        "chosen_trace": [
            {"role": "tool", "content": "Calculation failed: mixed units."},
            {"role": "tool", "content": "After normalizing to grams, totals reconciled."},
        ],
    }
    calls = []

    def acquire(workspace, parameters, *, tool_python, profile="test"):
        assert profile == "test"
        calls.append(parameters)
        assert (workspace / "job_spec.json").is_file()
        return row

    monkeypatch.setattr(source, "acquire", acquire)
    return row, calls


@pytest.fixture
def config(tmp_path):
    # Keep the simulated model answer out of the job workspace and prompt.
    binary = tmp_path / "test-pi"
    binary.write_text(f"""#!{sys.executable} -B
import json, os
from pathlib import Path
from dataelf.domains.trace2exp.delivery import write_delivery

ws = Path(os.environ["DATAELF_JOB_WORKSPACE"])
assert (ws / {RAW!r}).is_file() and (ws / {TRAJECTORY!r}).is_file()
assert not (ws / {RESULT!r}).exists()
scenario = json.loads(Path(__file__).with_suffix(".json").read_text())
result = scenario["result"]
path = ws / {RESULT!r}
path.write_text(json.dumps(result))
write_delivery(ws)
if scenario.get("tamper_with"):
    target = ws / scenario["tamper_with"]
    target.write_bytes(target.read_bytes() + b" ")
if scenario.get("break_reference"):
    result["experiences"][0]["evidence"][0]["pointer"] = "/reward"
    path.write_text(json.dumps(result))
if scenario.get("change_public_title"):
    public_path = ws / {PUBLIC!r}
    notes = json.loads(public_path.read_text())
    notes[0]["title"] = "未获证据支持的标题"
    public_path.write_text(json.dumps(notes))
if scenario.get("omit"):
    (ws / scenario["omit"]).unlink()
if scenario.get("overwrite_raw") is not None:
    target, text = scenario["overwrite_raw"]
    (ws / target).write_text(text, encoding="utf-8")
print(json.dumps({{"type": "agent_end"}}))
""", encoding="utf-8")
    binary.chmod(0o755)
    return DataElfConfig(
        runtime=RuntimeConfig(workspace_dir=tmp_path / "state", workspaces_dir=tmp_path / "jobs"),
        explorer=ExplorerConfig(pi=PiConfig(binary=str(binary), log_mode="quiet", cwd=tmp_path)),
    )


def analyze(config, result, *, parameters=None, **scenario):
    Path(config.explorer.pi.binary).with_suffix(".json").write_text(
        json.dumps({"result": result, **scenario}), encoding="utf-8",
    )
    spec = JobSpec(domain="trace2exp", objective="从这条轨迹提炼可复用的经验", parameters=parameters or {})
    return run_job(spec, config)


def test_single_record_extraction_through_pi(config, wt_record):
    row, calls = wt_record
    recovery = {
        "name": "verify_converted_total", "kind": "success_pattern",
        "description": "统一单位后对账。", "trigger": "完成单位换算后",
        "content": "将总计与来源账目复核。", "tags": ["verification"],
        "evidence": [{"pointer": "/chosen_trace/1/content", "quote": "totals reconciled"}],
        "note": {
            "title": "换算后再对账", "coverText": "统一到克后核对合计值", "category": "General",
            "result": "统一单位后账目相符。",
            "steps": [{"mention": "@verification", "desc": "复核以克为单位的总计。", "evidence_index": 0}],
        },
    }
    result = {"status": "extracted", "experiences": [EXPERIENCE, recovery]}
    job = analyze(config, result, parameters=FILTERS)
    assert job.status == "completed", job.error_message
    assert calls == [FILTERS]
    ws = Path(job.workspace_path)
    raw_snapshot = json.loads((ws / RAW).read_text())
    assert "chosen_trace" not in raw_snapshot
    assert raw_snapshot["id"] == row["id"]
    assert raw_snapshot["step_id"] == "step-3"
    assert raw_snapshot["created_at"] == "2026-12-10T08:00:00Z"
    assert raw_snapshot["chosen_trace_sha256"].startswith("sha256:")
    assert raw_snapshot["chosen_trace_bytes"] > 0
    # Default compact_workspace=True prunes temporary trace copies, bulky logs, and empty dirs after review passes.
    assert not (ws / TRAJECTORY).exists()
    assert not (ws / OUTLINE).exists()
    assert not (ws / "tables").exists()
    assert not (ws / "logs/pi_events.jsonl").exists()
    assert not (ws / "logs/pi_stdout.log").exists()
    assert (ws / "logs/pi_summary.json").is_file()
    assert [p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_dir() and not any(p.iterdir())] == []
    assert json.loads((ws / RESULT).read_text()) == result
    skills = [Path("experience/example") / e["name"] / "SKILL.md" for e in result["experiences"]]
    for item, path in zip(result["experiences"], skills, strict=True):
        assert item["content"] in (ws / path).read_text()
    names = [EXPERIENCE["name"], recovery["name"]]
    index = yaml.safe_load((ws / INDEX).read_text())
    assert [e["name"] for e in index["environments"]["example"]] == names
    notes = json.loads((ws / PUBLIC).read_text())
    assert {note["description"] for note in notes} == {item["description"] for item in result["experiences"]}
    assert any(note["title"] == recovery["note"]["title"] for note in notes)
    assert json.loads((ws / "workspace_index.json").read_text())["result_ids"] == names
    inventory = json.loads((ws / "artifact_manifest.json").read_text())["artifacts"]
    manifest_paths = {a["path"] for a in inventory}
    assert all((ws / a["path"]).is_file() for a in inventory)
    assert {RAW, RESULT, INDEX, "logs/pi_summary.json", *(p.as_posix() for p in skills)} <= manifest_paths
    assert manifest_paths.isdisjoint({TRAJECTORY, OUTLINE, "logs/pi_events.jsonl", "logs/pi_stdout.log", "logs/pi_stderr.log"})
    summary_artifact, = [a for a in inventory if a["path"] == "logs/pi_summary.json"]
    assert summary_artifact["role"] == "log"
    assert summary_artifact["producer_stage"] == "domain_review"
    public_artifact, = [a for a in inventory if a["path"] == PUBLIC]
    assert public_artifact["role"] == "output"
    assert public_artifact["media_type"] == "application/json"
    assert public_artifact["artifact_id"] in job.spec.requested_outputs
    prompt = (ws / "prompts/discovery_prompt.md").read_text()
    assert all(text in prompt for text in (TRAJECTORY, RESULT, PUBLIC, job.spec.objective))
    command = json.loads((ws / "logs/pi_command.json").read_text())["command"]
    loaded_skills = [Path(command[i + 1]) for i, arg in enumerate(command) if arg == "--skill"]
    assert loaded_skills and all(p.is_relative_to(DomainRegistry().domain_path("trace2exp")) for p in loaded_skills)


def test_evidence_insufficient_is_completed_without_skills(config, wt_record):
    result = {"status": "no_extraction", "experiences": [], "reason": "可见记录仅含一条错误信息。"}
    job = analyze(config, result)
    assert job.status == "completed", job.error_message
    assert wt_record[1] == [{}]
    ws = Path(job.workspace_path)
    assert json.loads((ws / "workspace_index.json").read_text())["result_ids"] == []
    assert yaml.safe_load((ws / INDEX).read_text())["stats"]["total_experiences"] == 0
    assert json.loads((ws / PUBLIC).read_text()) == []
    assert not list((ws / "experience").rglob("SKILL.md"))


@pytest.mark.parametrize("scenario, expected_code", [
    ({"tamper_with": RAW}, "DOMAIN_REVIEW_FAILED"),
    ({"tamper_with": TRAJECTORY}, "DOMAIN_REVIEW_FAILED"),
    ({"tamper_with": OUTLINE}, "DOMAIN_REVIEW_FAILED"),
    ({"break_reference": True}, "DOMAIN_REVIEW_FAILED"),
    ({"change_public_title": True}, "DOMAIN_REVIEW_FAILED"),
    ({"omit": INDEX}, "OUTPUT_CONTRACT_FAILED"),
    ({"omit": PUBLIC}, "OUTPUT_CONTRACT_FAILED"),
    ({"omit": RESULT}, "OUTPUT_CONTRACT_FAILED"),
    ({"overwrite_raw": [RESULT, ""]}, "OUTPUT_CONTRACT_FAILED"),
    ({"overwrite_raw": [RESULT, "{not-valid-json"]}, "OUTPUT_CONTRACT_FAILED"),
    ({"overwrite_raw": [RESULT, '{"status": "extracted", "experiences": "not-a-list"}']}, "OUTPUT_CONTRACT_FAILED"),
])
def test_invalid_delivery_is_rejected(config, wt_record, scenario, expected_code):
    job = analyze(config, {"status": "extracted", "experiences": [EXPERIENCE]}, **scenario)
    assert job.status == "failed"
    assert job.error_code == expected_code, job.error_message
    assert json.loads((Path(job.workspace_path) / "workspace_index.json").read_text())["result_ids"] == []


def test_zero_matches_stops_before_pi(config, monkeypatch):
    def missing(*args, **kwargs):
        raise source.SourceError("TRACE2EXP_NO_RECORDS")

    monkeypatch.setattr(source, "acquire", missing)
    job = analyze(config, {})
    assert job.status == "failed" and job.error_code == "TRACE2EXP_NO_RECORDS"
    assert not (Path(job.workspace_path) / "logs/pi_command.json").exists()


def test_invalid_config_and_modeling(config, wt_record):
    registry = DomainRegistry()
    assert registry.load_manifest("trace2exp").domain == "trace2exp"
    for settings in ({"unknown_setting": 1}, {"profile": "other"}):
        with pytest.raises(ValidationError):
            registry.load_plugin("trace2exp", config.model_copy(update={"domains": {"trace2exp": settings}}))
    enabled = config.model_copy(update={"domains": {"trace2exp": {"modeling": {"enabled": True}}}})
    job = analyze(enabled, {})
    assert job.status == "failed" and job.error_code == "TRACE2EXP_MODELING_UNSUPPORTED"
    assert not wt_record[1]


def test_persist_raw_trace_opt_in(config, wt_record):
    row, _ = wt_record
    opt_in = config.model_copy(update={"domains": {"trace2exp": {"persist_raw_trace": True}}})
    job = analyze(opt_in, {"status": "extracted", "experiences": [EXPERIENCE]})
    assert job.status == "completed", job.error_message
    raw_snapshot = json.loads((Path(job.workspace_path) / RAW).read_text())
    assert raw_snapshot["chosen_trace"] == row["chosen_trace"]
    assert raw_snapshot["chosen_trace_sha256"].startswith("sha256:")


def test_compact_workspace_opt_out_preserves_intermediate_files(config, wt_record):
    row, _ = wt_record
    keep_all = config.model_copy(update={"domains": {"trace2exp": {"compact_workspace": False}}})
    job = analyze(keep_all, {"status": "extracted", "experiences": [EXPERIENCE]})
    assert job.status == "completed", job.error_message
    ws = Path(job.workspace_path)
    raw_snapshot = json.loads((ws / RAW).read_text())
    trajectory = json.loads((ws / TRAJECTORY).read_text())
    assert trajectory["record_id"] == row["id"]
    assert trajectory["step_id"] == "step-3"
    assert trajectory["created_at"] == "2026-12-10T08:00:00Z"
    assert trajectory["trace_sha256"] == raw_snapshot["chosen_trace_sha256"]
    assert trajectory["chosen_trace"] == row["chosen_trace"]
    outline = json.loads((ws / OUTLINE).read_text())
    assert outline["record_id"] == row["id"]
    assert outline["message_count"] == 2
    assert outline["entries"][0]["pointer"] == "/chosen_trace/0/content"
    assert (ws / "logs/pi_events.jsonl").is_file()
    inventory = json.loads((ws / "artifact_manifest.json").read_text())["artifacts"]
    manifest_paths = {a["path"] for a in inventory}
    assert all((ws / a["path"]).is_file() for a in inventory)
    assert {RAW, TRAJECTORY, OUTLINE, "logs/pi_events.jsonl", "logs/pi_stdout.log"} <= manifest_paths


def test_normalize_spec_preserves_explicit_outputs_and_rejects_invalid(config):
    plugin = DomainRegistry().load_plugin("trace2exp", config)
    default_spec = plugin.normalize_spec(JobSpec(domain="trace2exp", objective="extract"))
    assert default_spec.requested_outputs == ["public_notes", "extraction", "experience_index"]

    subset_spec = plugin.normalize_spec(
        JobSpec(domain="trace2exp", objective="extract", requested_outputs=["public_notes", "public_notes"])
    )
    assert subset_spec.requested_outputs == ["public_notes"]

    with pytest.raises(ValueError):
        plugin.normalize_spec(JobSpec(domain="trace2exp", objective="extract", requested_outputs=["unknown"]))
    with pytest.raises(ValueError):
        plugin.normalize_spec(JobSpec(domain="trace2exp", objective="extract", inputs={"path": "x"}))


def test_config_env_overrides(config, monkeypatch):
    monkeypatch.setenv("DATAELF_TRACE2EXP_TOOL_PYTHON", sys.executable)
    monkeypatch.setenv("WT_SDK_PROFILE", "test")
    parsed = Trace2ExpConfig.from_mapping({"tool_python": "/nonexistent/python"})
    assert parsed.tool_python == sys.executable
    assert parsed.profile == "test"

    monkeypatch.setenv("WT_SDK_PROFILE", "production")
    with pytest.raises(ValidationError):
        DomainRegistry().load_plugin("trace2exp", config)


def test_trace2exp_skill_is_not_loaded_for_other_domains(config):
    registry = DomainRegistry()
    trace2exp_root = registry.domain_path("trace2exp")
    for other_domain in ("finance", "trajectory_analysis"):
        plugin = registry.load_plugin(other_domain, config)
        spec = JobSpec(domain=other_domain, objective="check isolation")
        resources = resolve_domain_resources(registry.domain_path(other_domain), plugin, spec, config)
        assert all(not p.is_relative_to(trace2exp_root) for p in resources.skills)
        assert all(not p.is_relative_to(trace2exp_root) for p in resources.extensions)


def test_build_outline_compacts_large_trace_and_preserves_pointers():
    trace = [
        {"role": "system", "content": "Huge system prompt " * 500},
        {"role": "user", "content": "Solve task X"},
    ]
    for i in range(120):
        trace.append({
            "role": "assistant",
            "content": [{"type": "text", "text": f"Step {i} reasoning"}],
            "tool_calls": [{"function": {"name": "Bash", "arguments": json.dumps({"command": f"echo {i}"})}}],
        })
        trace.append({
            "role": "tool",
            "content": ("padding " * 100) + (f"ERROR at step {i}" if i % 10 == 0 else "ok"),
        })
    normalized = {
        "record_id": "rec-big", "job_id": "j", "session_id": "s",
        "env_type": "harbor", "env_name": "harbor", "agent_model": "m",
        "reward": 0.0, "is_truncated": True, "is_session_completed": True,
        "chosen_trace": trace,
    }
    outline = build_outline(normalized)
    encoded = json.dumps(outline, ensure_ascii=False, indent=2).encode("utf-8")
    assert len(encoded) <= MAX_OUTLINE_BYTES
    assert outline["skipped_system_indices"] == [0]
    assert outline["omitted_entries"] > 0
    assert outline["entries"][0]["pointer"] == "/chosen_trace/1/content"
    assert any(e.get("pointer", "").endswith("/content/0/text") for e in outline["entries"])
