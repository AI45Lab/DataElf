import json
import re
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from dataelf.domains.trace2exp.delivery import INDEX, RESULT, TRAJECTORY, verify_delivery, write_delivery


PUBLIC = Path("experience/exp-public-api.json")
NOTE = {
    "title": "读取前先核实文件是否存在", "category": "Debug",
    "coverText": "输入文件缺失时先检查路径", "result": "核实了输入文件缺失。",
    "steps": [{"mention": "@file_check", "desc": "查看读取文件时的反馈。", "evidence_index": 0}],
}


def seed(workspace: Path, trace=None):
    trajectory = {
        "record_id": "wt-22", "job_id": "job-a", "session_id": "session-a",
        "env_type": "wt_serving", "reward": 0,
        "chosen_trace": trace if trace is not None else [
            {"id": "step-9", "observation": "The input file was absent.", "reward": 0}
        ],
    }
    result = {
        "status": "extracted",
        "experiences": [{
            "name": "check_input", "kind": "failure_lesson", "description": "先核实输入",
            "trigger": "需要读取用户文件", "content": "先检查输入文件是否存在。",
            "tags": ["files"],
            "evidence": [{"pointer": "/chosen_trace/0/observation", "quote": "file was absent"}],
        }],
    }
    save(workspace / TRAJECTORY, trajectory)
    save(workspace / RESULT, result)
    return result


def save(path, value):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def test_delivery_generates_job_local_files_and_is_idempotent(tmp_path):
    result = seed(tmp_path)
    write_delivery(tmp_path)
    assert verify_delivery(tmp_path).experiences[0].name == "check_input"
    index = yaml.safe_load((tmp_path / INDEX).read_text())
    assert index["stats"] == {"total_experiences": 1, "processed_sessions": 1}
    entry, = index["environments"]["wt_serving"]
    assert entry["path"] == "wt_serving/check_input"
    path = tmp_path / "experience" / entry["path"] / "SKILL.md"
    _, header, content = path.read_text().split("---", 2)
    metadata = yaml.safe_load(header)
    assert metadata["source_record"] == "wt-22"
    assert metadata["evidence"] == result["experiences"][0]["evidence"]
    assert metadata["source_sessions"] == ["session-a"]
    assert "success_rate" not in metadata
    assert "先检查输入" in content
    public_path = tmp_path / PUBLIC
    note, = json.loads(public_path.read_text())
    assert note["description"] == result["experiences"][0]["description"]
    assert result["experiences"][0]["content"] in note["content"]
    unchanged = path.stat().st_mtime_ns
    public_mtime = public_path.stat().st_mtime_ns
    write_delivery(tmp_path)
    assert path.stat().st_mtime_ns == unchanged
    assert public_path.stat().st_mtime_ns == public_mtime


def test_public_note_matches_api_fields_and_step_shapes(tmp_path):
    result = seed(tmp_path)
    item = result["experiences"][0]
    item["note"] = NOTE
    save(tmp_path / RESULT, result)
    write_delivery(tmp_path)
    note, = json.loads((tmp_path / PUBLIC).read_text())
    string_fields = {
        "_id", "title", "category", "description", "content", "result", "externalId", "author",
        "coverText", "authorStatus", "publishedAt", "createdAt", "imageUrl",
    }
    assert set(note) == string_fields | {
        "tags", "mentions", "steps", "stats", "likes", "views", "saves", "statusTags",
    }
    assert all(isinstance(note[key], str) for key in string_fields)
    assert re.fullmatch(r"[0-9a-f]{24}", note["_id"])
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", note["createdAt"])
    for key in ("title", "category", "coverText", "result"):
        assert note[key] == NOTE[key]
    assert note["description"] == item["description"]
    evidence, = item["evidence"]
    for fragment in (item["trigger"], item["content"], evidence["pointer"], evidence["quote"]):
        assert fragment in note["content"]
    assert "#files" in note["tags"]
    assert note["mentions"] == ["@file_check"]
    assert note["steps"] == [{"mention": "@file_check", "desc": "查看读取文件时的反馈。"}]
    assert isinstance(note["statusTags"], list)
    assert isinstance(note["stats"], list) and note["stats"]
    for stat in note["stats"]:
        assert set(stat) == {"label", "value"}
        assert all(isinstance(value, str) for value in stat.values())
    assert all(type(note[key]) is int and note[key] == 0 for key in ("likes", "views", "saves"))
    assert note["publishedAt"] == note["imageUrl"] == ""


def test_public_identifiers_are_stable_per_source_record_and_experience(tmp_path):
    identities = {}
    for run, record_id in (("first", "wt-22"), ("retry", "wt-22"), ("other", "wt-23")):
        ws = tmp_path / run
        result = seed(ws)
        trajectory = json.loads((ws / TRAJECTORY).read_text())
        trajectory["record_id"] = record_id
        save(ws / TRAJECTORY, trajectory)
        result["experiences"].append({
            **result["experiences"][0], "name": "check_output", "description": "核实输出",
        })
        if run == "retry":
            result["experiences"].reverse()
        save(ws / RESULT, result)
        write_delivery(ws)
        notes = json.loads((ws / PUBLIC).read_text())
        assert len(notes) == 2
        identities[run] = {note["description"]: note for note in notes}
    for field in ("_id", "externalId"):
        for description, first in identities["first"].items():
            assert identities["retry"][description][field] == first[field]
        values = [note[field] for run in ("first", "other") for note in identities[run].values()]
        assert all(values) and len(set(values)) == 4


@pytest.mark.parametrize("index", [-1, 1, True])
def test_note_steps_require_valid_evidence_indices(tmp_path, index):
    result = seed(tmp_path)
    result["experiences"][0]["note"] = {
        **NOTE, "steps": [{**NOTE["steps"][0], "evidence_index": index}],
    }
    save(tmp_path / RESULT, result)
    with pytest.raises(ValueError):
        write_delivery(tmp_path)
    assert not (tmp_path / PUBLIC).exists()


@pytest.mark.parametrize(("pointer", "quote"), [
    ("/chosen_trace/0/reward", "0"),
    ("/chosen_trace/0/id", "step-9"),
    ("/reward", "0"),
    ("/chosen_trace/00/observation", "file was absent"),
    ("/chosen_trace", "file was absent"),
    ("/chosen_trace/0", "file was absent"),
    ("/chosen_trace/9/observation", "file was absent"),
    ("/chosen_trace/0/observation", "invented evidence"),
    ("/chosen_trace/0/~2bad", "invalid escape"),
])
def test_rejects_invalid_evidence_before_publication(tmp_path, pointer, quote):
    result = seed(tmp_path)
    result["experiences"][0]["evidence"] = [{"pointer": pointer, "quote": quote}]
    save(tmp_path / RESULT, result)
    with pytest.raises(ValueError):
        write_delivery(tmp_path)
    assert not (tmp_path / INDEX).exists()


@pytest.mark.parametrize(("trace", "pointer", "quote"), [
    ("Detailed observation: input file was absent.", "/chosen_trace", "input file"),
    ({"a/b~c": [10]}, "/chosen_trace/a~1b~0c/0", "10"),
])
def test_valid_string_and_escaped_pointers(tmp_path, trace, pointer, quote):
    result = seed(tmp_path, trace)
    result["experiences"][0]["evidence"] = [{"pointer": pointer, "quote": quote}]
    save(tmp_path / RESULT, result)
    assert write_delivery(tmp_path) == verify_delivery(tmp_path)


def test_empty_extraction_requires_reason_and_produces_an_empty_index(tmp_path):
    seed(tmp_path)
    result = {"status": "no_extraction", "experiences": []}
    save(tmp_path / RESULT, result)
    with pytest.raises(ValidationError):
        write_delivery(tmp_path)
    result["reason"] = "缺少可复用的行为证据。"
    save(tmp_path / RESULT, result)
    write_delivery(tmp_path)
    assert verify_delivery(tmp_path).experiences == []
    assert json.loads((tmp_path / PUBLIC).read_text()) == []
    assert yaml.safe_load((tmp_path / INDEX).read_text())["stats"]["total_experiences"] == 0
    assert not list((tmp_path / "experience").rglob("SKILL.md"))


def test_rejects_conflicting_or_escaping_experience_names(tmp_path):
    result = seed(tmp_path)
    result["experiences"].append(result["experiences"][0].copy())
    save(tmp_path / RESULT, result)
    with pytest.raises(ValidationError):
        write_delivery(tmp_path)
    result["experiences"][0]["name"] = "../outside"
    save(tmp_path / RESULT, result)
    with pytest.raises(ValidationError):
        write_delivery(tmp_path)


def test_verification_checks_contents_and_rejects_undeclared_files(tmp_path):
    seed(tmp_path)
    write_delivery(tmp_path)
    shadow = tmp_path / "experience/wt_serving/another/SKILL.md"
    shadow.parent.mkdir()
    shadow.write_text("another skill")
    with pytest.raises(ValueError):
        verify_delivery(tmp_path)
    shadow.unlink()
    share = tmp_path / "experience/wt_serving/check_input/SKILL.md"
    share.write_text("changed skill")
    with pytest.raises(ValueError):
        verify_delivery(tmp_path)


def test_write_delivery_upgrades_a_complete_legacy_directory(tmp_path):
    seed(tmp_path)
    write_delivery(tmp_path)
    public_path = tmp_path / PUBLIC
    original = public_path.read_bytes()
    public_path.unlink()
    with pytest.raises(ValueError):
        verify_delivery(tmp_path)
    assert not public_path.exists()
    write_delivery(tmp_path)
    assert public_path.read_bytes() == original
    assert verify_delivery(tmp_path).experiences[0].name == "check_input"


def test_upgrade_preserves_conflicting_files(tmp_path):
    seed(tmp_path)
    write_delivery(tmp_path)
    public_path = tmp_path / PUBLIC
    public_path.write_text("[]")
    with pytest.raises(ValueError):
        write_delivery(tmp_path)
    assert public_path.read_text() == "[]"
    public_path.unlink()
    (tmp_path / INDEX).write_text("unrelated index")
    with pytest.raises(ValueError):
        write_delivery(tmp_path)
    assert (tmp_path / INDEX).read_text() == "unrelated index"
    assert not public_path.exists()


def test_upgrade_rejects_directory_at_public_file_path(tmp_path):
    seed(tmp_path)
    write_delivery(tmp_path)
    public_path = tmp_path / PUBLIC
    public_path.unlink()
    public_path.mkdir()
    with pytest.raises(ValueError):
        write_delivery(tmp_path)
    assert public_path.is_dir()


def test_rejects_symlink_to_another_workspace(tmp_path):
    workspace = tmp_path / "job"
    seed(workspace)
    outside = tmp_path / "other"
    outside.mkdir()
    (workspace / "experience").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        write_delivery(workspace)
    assert not list(outside.iterdir())
    (workspace / "experience").unlink()
    result = (workspace / RESULT).read_bytes()
    (workspace / RESULT).unlink()
    (outside / "draft").write_bytes(result)
    (workspace / RESULT).symlink_to(outside / "draft")
    with pytest.raises(ValueError):
        write_delivery(workspace)
