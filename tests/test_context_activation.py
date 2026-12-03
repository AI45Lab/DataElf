"""One role readiness decision controls composition, the subprocess and optional fallback."""
import json
import sqlite3

import pytest

from dataelf.context import launch
from dataelf.context.config import KEY, ContextConfig
from dataelf.context.identity import ARCHIVE_DIR_NAME
from dataelf.discovery.policies import CLI_SKILL_REVIEW


def session(workspace):
    task = {"workspace": str(workspace), "workflow_policy": CLI_SKILL_REVIEW,
            "role": "reviewer", "review_mode": "local", "review_object_hash": "bound"}
    path = workspace / "reviews" / "analysis" / "sessions" / "test" / "context.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(task))
    return task, path


def test_ready_activates_backend_once_and_reuses_decision(tmp_path, monkeypatch):
    task, path = session(tmp_path)
    opened = []
    real_store = launch.ArchiveStore

    def open_store(workspace, role, **kwargs):
        store = real_store(workspace, role, **kwargs)
        opened.append(store)
        return store

    monkeypatch.setattr(launch, "ArchiveStore", open_store)
    activation = launch.activate_role(task, {KEY: '{"result_offload_enabled":false}'}, context_path=path)
    assert activation.ready and activation.options.enabled and not activation.options.result_offload_enabled
    assert set(launch.prompt_registry({}, activation.options)) == set(launch.TOOLS)
    assert (tmp_path / ARCHIVE_DIR_NAME / "index.sqlite").is_file()
    assert [store.role for store in opened] == ["analysis:local:bound:reviewer"]
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].db.execute("SELECT 1")

    env = {KEY: "invalid late override"}
    assert launch.configure(env, task, tmp_path, activation)
    assert env[launch.FLAG] == "1" and env["TMPDIR"] == str(tmp_path / ".pi-tmp")
    assert env[KEY] == activation.options.model_dump_json()
    assert len(opened) == 1


@pytest.mark.parametrize("conflict", ["tmp_file", "tmp_symlink", "objects_file", "objects_symlink",
                                      "lock_directory", "bad_index", "journal_mode", "binding"])
def test_activation_failure_degrades_and_keeps_named_conflict(tmp_path, conflict):
    task, path = session(tmp_path)
    env = {launch.FLAG: "1", KEY: "{}"}
    archive = tmp_path / ARCHIVE_DIR_NAME
    if conflict.startswith("tmp"):
        occupied = tmp_path / ".pi-tmp"
    else:
        archive.mkdir()
        occupied = {
            "objects_file": archive / "objects", "objects_symlink": archive / "objects",
            "lock_directory": archive / ".initialize.lock", "bad_index": archive / "index.sqlite",
            "binding": tmp_path / "domain_services.json", "journal_mode": archive / "index.sqlite",
        }[conflict]

    if conflict.endswith("symlink"):
        occupied.symlink_to(tmp_path / "missing")
    elif conflict == "lock_directory":
        occupied.mkdir()
    elif conflict == "journal_mode":
        launch.ArchiveStore(tmp_path, "analysis_author", journal_mode="delete").close()
        env[KEY] = '{"sqlite_journal_mode":"wal"}'
    else:
        occupied.write_bytes(b"occupied")

    # configure's legacy direct-call signature must run the identical safe activation.
    assert not launch.configure(env, task, tmp_path, ContextConfig.model_validate_json(env[KEY]), context_path=path)
    options = ContextConfig.model_validate_json(env[KEY])
    assert not options.enabled and not options.result_offload_enabled
    assert launch.FLAG not in env and "TMPDIR" not in env
    assert launch.prompt_registry({"business": {}}, options) == {"business": {}}
    row = json.loads((path.parent / "context_offload.jsonl").read_text())
    assert (row["event"], row["role"], row["operation"]) == ("initialization_failed", "analysis:local:bound:reviewer", "activate_role")
    assert row["code"] and row["reason"] and row["error_type"]
    if conflict.startswith("objects"):
        assert not (archive / ".initialize.lock").exists()
    if conflict.endswith("symlink"):
        assert occupied.is_symlink() and occupied.readlink() == tmp_path / "missing"
    elif conflict == "lock_directory":
        assert occupied.is_dir()
    elif conflict == "journal_mode":
        with sqlite3.connect(occupied) as db:
            assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        db.close()
    else:
        assert occupied.read_bytes() == b"occupied"


def test_policy_and_explicit_configuration_are_resolved_before_disk(tmp_path):
    options = launch.activate_role({"workflow_policy": "legacy"}, {KEY: "invalid"}, workspace=tmp_path)
    assert not options.ready and not options.options.result_offload_enabled
    modern = {"request": {"workspace": str(tmp_path), "workflow_policy": CLI_SKILL_REVIEW}}
    disabled = launch.activate_role(modern, {KEY: '{"enabled":false}'})
    assert not disabled.ready and not disabled.options.result_offload_enabled
    with pytest.raises(ValueError, match=KEY):
        launch.activate_role(modern, {KEY: 'invalid'})
    assert list(tmp_path.iterdir()) == []


def test_pipeline_honors_pi_task_override_before_registering_session(tmp_path, monkeypatch):
    from dataelf.config import DataElfConfig
    from dataelf.discovery.run_control import RunCancelled
    from dataelf.ontology.config import OntologyConfig
    from dataelf.ontology.contracts import OntologyRequest
    from dataelf.ontology.pipeline import run_ontology
    from dataelf.ontology.runtime import PiOntologyAgent

    class InspectSession(PiOntologyAgent):
        def __call__(self, role, context, directory, role_config):
            assert directory.is_dir()
            assert not (tmp_path / ".dataelf-context-logs.json").exists()
            raise RunCancelled("checked disabled session")

    monkeypatch.setenv(KEY, '{"enabled":true}')
    agent = InspectSession(DataElfConfig(env={KEY: '{"enabled":true}'}),
                           runtime_env={KEY: '{"enabled":false}'})
    request = OntologyRequest(domain="ai_index", workspace=tmp_path, workflow_policy=CLI_SKILL_REVIEW)
    with pytest.raises(RunCancelled, match="checked disabled session"):
        run_ontology(request, config=OntologyConfig(output_subdir="graphs/research"), agent=agent)
    assert not (tmp_path / ".dataelf-context-logs.json").exists()
