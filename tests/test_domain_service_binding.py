"""Compatibility of persisted service declarations across runs and role subprocesses."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from dataelf.discovery import domain_services as services
from dataelf.discovery.policies import context_offload_enabled


def test_historical_domain_only_binding_recovers_original_service(tmp_path):
    binding = tmp_path / "domain_services.json"
    original = '{"domain":"ai_index"}\n'
    binding.write_text(original)
    entry = services.DomainRegistry().load_manifest("ai_index").agent_services
    services.bind(tmp_path, "ai_index", agent_services=entry)
    assert "ai_index_read" in services.source_readers(tmp_path)
    assert json.loads(binding.read_text()) == {"domain": "ai_index", "agent_services": entry}
    with pytest.raises(ValueError, match="cannot change"):
        services.bind(tmp_path, "ai_index", agent_services="other:service")


def test_explicit_absence_never_falls_back_to_builtin(tmp_path):
    services.bind(tmp_path, "ai_index", agent_services=None)
    assert services.source_readers(tmp_path) == services.source_writers(tmp_path) == ()
    with pytest.raises(ValueError, match="has not declared"):
        services.evidence(tmp_path)
    with pytest.raises(ValueError, match="disagrees"):
        services.services({"workspace": tmp_path, "spec": {"domain": "other"}})


def test_malformed_service_binding_fails_instead_of_using_default(tmp_path):
    (tmp_path / "domain_services.json").write_text(json.dumps({"domain": "ai_index", "agent_services": []}))
    with pytest.raises(ValueError, match="module:object"):
        services.source_writers(tmp_path)


def test_review_alone_does_not_enable_offload(monkeypatch):
    from dataelf.discovery import policies
    policy = "custom_review"
    monkeypatch.setitem(policies._POLICIES, policy,
                        (None, {"research"}, policies.Capabilities(analysis_review=True)))
    assert policies.skill_review({"workflow_policy": policy})
    assert not context_offload_enabled({"workflow_policy": policy})
    for name in ("cli_skill_review_v1", "ai_index_cli_skill_review_v1"):
        assert context_offload_enabled({"request": {"workflow_policy": name}})


def test_ambiguous_old_workspace_requires_explicit_migration(tmp_path):
    path = tmp_path / "domain_services.json"
    original = '{"domain":"ai_index"}'
    path.write_text(original)
    with pytest.raises(ValueError, match="Ambiguous"):
        services.bind(tmp_path, "ai_index", agent_services="other:service", injected=True)
    assert path.read_text() == original
    services.bind(tmp_path, "ai_index", agent_services="types:SimpleNamespace", injected=True, confirm_migration=True)
    assert services.services(tmp_path) is SimpleNamespace


@pytest.mark.parametrize("injected", [False, True])
def test_explicit_source_needs_confirmation_even_if_it_matches_builtin(tmp_path, injected):
    default = services.DomainRegistry()
    root = tmp_path / "custom"
    folder = root / "ai_index"
    folder.mkdir(parents=True)
    (folder / "domain.yaml").write_bytes((default.domain_path("ai_index") / "domain.yaml").read_bytes())
    registry = default if injected else services.DomainRegistry(root)
    entry = registry.load_manifest("ai_index").agent_services
    binding = tmp_path / "domain_services.json"
    original = b'{"domain":"ai_index"}\n'
    binding.write_bytes(original)
    with pytest.raises(ValueError, match="migrate_binding"):
        services.bind(tmp_path, "ai_index", agent_services=entry, registry=registry, injected=injected)
    assert binding.read_bytes() == original


def test_independent_old_custom_workspace_has_actionable_error(tmp_path):
    path = tmp_path / "domain_services.json"
    path.write_text('{"domain":"custom"}')
    with pytest.raises(ValueError, match="migrate_binding"):
        services.services(tmp_path)


def test_external_registries_need_confirmation_for_domain_only_jobs(tmp_path, monkeypatch):
    from dataelf.config import DataElfConfig
    from dataelf.discovery.contracts import ExplorerRunResult, JobSpec
    from dataelf.discovery.entry import run_job
    from dataelf.discovery.run_control import RunControl

    (tmp_path / "synthetic_entries.py").write_text("service_a='source A'\nservice_b='source B'\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    registries = []
    for name in ("service_a", "service_b"):
        folder = tmp_path / name / "synthetic"
        folder.mkdir(parents=True)
        (folder / "domain.yaml").write_text(
            "domain: synthetic\nversion: '1'\ndisplay_name: Synthetic\n"
            "plugin: tests.test_discovery_mvp:create_fake_plugin\n"
            f"agent_services: synthetic_entries:{name}\n"
            "workflows:\n  reviewed_analysis:\n    entry: dataelf.discovery.legacy.completion:execute\n"
        )
        registries.append(services.DomainRegistry(folder.parent))
    a, b = registries
    entry_a, entry_b = [reg.load_manifest("synthetic").agent_services for reg in registries]

    class Explorer:
        def run(self, job, context):
            workspace = Path(context.workspace_path)
            answer = services.services(workspace)
            (workspace / "fake/result.json").write_text(json.dumps({"items": [answer]}))
            return ExplorerRunResult(status="completed")

    config = DataElfConfig(runtime={"workspace_dir": tmp_path / "runtime", "enable_sqlite": False,
                                    "workspaces_dir": tmp_path / "jobs"})
    spec = JobSpec(domain="synthetic", objective="Read the selected source", workflow_policy="cli_skill_review_v1")
    def resume(work, registry):
        return run_job(spec, config, registry, explorer=Explorer(), control=RunControl(workspace_path=work))

    original = b'{"domain":"synthetic"}\n'
    for i, (registry, entry) in enumerate(zip(registries, (entry_a, entry_b))):
        work = tmp_path / f"old-{i}"
        work.mkdir()
        binding = work / "domain_services.json"
        binding.write_bytes(original)
        with pytest.raises(ValueError, match="boolean"):
            services.bind(work, "synthetic", agent_services=entry, registry=registry, confirm_migration="false")
        assert binding.read_bytes() == original
        with pytest.raises(ValueError, match="migrate_binding"):
            services.bind(work, "synthetic", agent_services=entry, registry=registry)
        assert binding.read_bytes() == original
        failed = resume(work, registry)
        assert failed.status == "failed" and "migrate_binding" in failed.error_message
        assert binding.read_bytes() == original and not (work / "fake/result.json").exists()

    work = tmp_path / "old-0"
    binding = work / "domain_services.json"
    with pytest.raises(ValueError, match="registry disagrees"):
        services.migrate_binding(work, "synthetic", agent_services=entry_b, registry=a)
    assert binding.read_bytes() == original
    services.migrate_binding(work, "synthetic", agent_services=entry_a, registry=a)
    migrated = binding.read_bytes()
    assert json.loads(migrated) == {"domain": "synthetic", "agent_services": entry_a}
    approved = resume(work, a)
    assert approved.status == "completed", approved.error_message
    assert json.loads((work / "fake/result.json").read_text()) == {"items": ["source A"]}
    failed = resume(work, b)
    assert failed.status == "failed" and "binding cannot change" in failed.error_message
    assert binding.read_bytes() == migrated


@pytest.mark.parametrize("historical", [False, True])
def test_invalid_binding_keeps_workspace_retryable(tmp_path, historical):
    workspace = tmp_path / "job"
    workspace.mkdir()
    path = workspace / "domain_services.json"
    original = b'{"domain":"synthetic"}\n'
    if historical:
        path.write_bytes(original)
    publish = services.migrate_binding if historical else services.bind
    for invalid, error in [
        ("missing_colon", "module:object"), (123, "module:object"), ("", "module:object"),
        ("missing_synthetic_module:entry", "Cannot resolve"), ("types:missing_attr", "Cannot resolve"),
    ]:
        with pytest.raises(ValueError, match=error):
            publish(workspace, "synthetic", agent_services=invalid)
        assert list(workspace.iterdir()) == ([path] if historical else [])
        if historical:
            assert path.read_bytes() == original

    folder = tmp_path / "registry" / "synthetic"
    folder.mkdir(parents=True)
    (folder / "domain.yaml").write_text(
        "domain: synthetic\nversion: '1'\ndisplay_name: Synthetic\n"
        "plugin: builtins:object\nagent_services: types:SimpleNamespace\n"
    )
    registry = services.DomainRegistry(folder.parent)
    with pytest.raises(ValueError, match="registry disagrees"):
        publish(workspace, "synthetic", agent_services="types:missing_attr", registry=registry)
    if historical:
        assert path.read_bytes() == original
    else:
        assert not path.exists()
    publish(workspace, "synthetic", agent_services="types:SimpleNamespace", registry=registry)
    assert services.services(workspace) is SimpleNamespace
    bound = path.read_bytes()
    with pytest.raises(ValueError, match="binding cannot change"):
        services.migrate_binding(workspace, "synthetic", agent_services="types:MappingProxyType", registry=registry)
    with pytest.raises(ValueError, match="identity cannot change"):
        services.migrate_binding(workspace, "other", agent_services="invalid", registry=registry)
    assert path.read_bytes() == bound


@pytest.mark.parametrize("historical", [False, True])
def test_competing_service_bindings_publish_exactly_one_choice(tmp_path, historical):
    path = tmp_path / "domain_services.json"
    if historical:
        path.write_bytes(b'{"domain":"synthetic"}\n')
    publish = services.migrate_binding if historical else services.bind
    start = Barrier(2)
    def attempt(entry):
        start.wait(timeout=10)
        try:
            publish(tmp_path, "synthetic", agent_services=entry)
        except ValueError as error:
            assert "binding cannot change" in str(error)
            return None
        return entry

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, ["types:SimpleNamespace", "types:MappingProxyType"]))
    winner, = (entry for entry in outcomes if entry is not None)
    assert json.loads(path.read_bytes()) == {"domain": "synthetic", "agent_services": winner}
    assert list(tmp_path.iterdir()) == [path]
