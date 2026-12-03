"""Task-scoped native files, published evidence, registry selection and private review references."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from dataelf.context import diagnostics
from dataelf.context.config import KEY, ContextConfig
from dataelf.context.launch import FLAG, TOOLS, configure, prompt_registry, role_options, task_environment
from dataelf.context.store import ArchiveError, ArchiveStore
from dataelf.discovery import domain_services
from dataelf.discovery.artifacts import authorize_diagnostic_log
from dataelf.discovery.domain_registry import DomainRegistry
from dataelf.discovery.policies import CLI_SKILL_REVIEW
from dataelf.domains.ai_index.role_prompts import compose, input_manifest
from dataelf.ontology.sources import digest

ROOT = Path(__file__).resolve().parents[1]


def test_replaced_config_and_safe_diagnostics(tmp_path, monkeypatch):
    assert ContextConfig.model_validate({'pressure_threshold_bytes':100000,'recent_messages':8,
        'artifact_tracking_enabled':False,'pressure_projection_enabled':False}) == ContextConfig()
    for field, value in [('new_option_typo',True),('artifact_tracking_enabled',True),('pressure_projection_enabled',True)]:
        with pytest.raises(ValueError,match=field):
            ContextConfig.model_validate({field:value})
    fields = {key:'test' for key in ('api_key','api_token','secret','password','passwd','authorization','token',
                                      'keyword','idempotency_key','progress_key')}
    clean = diagnostics.clean(fields)
    assert {key for key in clean if clean[key]=='test'} == {'keyword','idempotency_key','progress_key'}
    def uninstalled(name):
        raise diagnostics.importlib.metadata.PackageNotFoundError(name)
    monkeypatch.setattr(diagnostics.importlib.metadata,'version',uninstalled)
    assert diagnostics.identity()['package_version'] is None


@pytest.mark.parametrize('args', [[],['missing/task.json']])
def test_bridge_cli_failure_has_one_json_object_and_no_spurious_log(tmp_path,args):
    env = {**os.environ,'PYTHONPATH':str(ROOT)}
    result = subprocess.run([sys.executable,'-m','dataelf.context.bridge',*args],cwd=tmp_path,
                            input='{"op":"setup"}',text=True,capture_output=True,env=env,timeout=25)
    assert result.returncode == 1 and len(result.stdout.splitlines()) == 1
    assert json.loads(result.stdout)['error']['code'] and 'Traceback' not in result.stderr
    assert not list(tmp_path.rglob('context_offload.jsonl'))


def test_only_workspace_owned_native_outputs(tmp_path):
    first,second=(tmp_path/n for n in ('one','two'))
    for w in (first,second):w.mkdir()
    a,b={},{}
    task_environment(a,first);task_environment(b,second)
    target=Path(a['TMPDIR'])
    assert target.stat().st_mode & 0o777 == 0o700
    filename='pi-bash-0123456789abcdef.log'
    own=target/filename;own.write_text('full')
    foreign=Path(b['TMPDIR'])/filename;foreign.write_text('private')
    alias=target/'pi-bash-aaaaaaaaaaaaaaaa.log';alias.symlink_to(foreign)
    wrong_name=target/'user.log';wrong_name.write_text('ordinary')
    public=tmp_path/filename;public.write_text('unbound')
    store=ArchiveStore(first,'analysis_author')
    try:
        for rejected in (foreign,alias,wrong_name,public):
            with pytest.raises((ArchiveError,ValueError,OSError)):
                store.import_native(rejected,session='s',call_id='bad')
        hardlink=target/'pi-bash-bbbbbbbbbbbbbbbb.log'
        os.link(own,hardlink)
        with pytest.raises((ArchiveError,OSError)):
            store.import_native(own,session='s',call_id='hardlink')
        hardlink.unlink()
        receipt=store.import_native(own,session='s',call_id='yes')
        assert store.bytes(receipt['ref'])[1] == b'full'
    finally:
        store.close()
    third=tmp_path/'three';third.mkdir();(third/'.pi-tmp').symlink_to(target,target_is_directory=True)
    with pytest.raises((ValueError,OSError)):
        task_environment({},third)


def test_private_reviewer_bindings_and_cross_task_reads(tmp_path):
    stores=[]
    try:
        for task,role in [('first','analysis:formal:rev1:reviewer'),('first','analysis_author'),
                          ('first','analysis:formal:rev2:reviewer'),('other','analysis:formal:rev1:reviewer')]:
            (tmp_path/task).mkdir(exist_ok=True)
            stores.append(ArchiveStore(tmp_path/task,role))
        original = stores[0].save('review-private-value',tool='sensitive_review')
        assert stores[0].read(original['ref'])['text']
        for store in stores[1:]:
            with pytest.raises(ArchiveError,match='CONTEXT_PERMISSION_DENIED|CONTEXT_REF_NOT_FOUND'):
                store.read(original['ref'])
            assert not store.find(keyword='review-private-value')['items']
    finally:
        for store in stores:store.close()


def test_registered_source_and_reachable_revision_only(tmp_path):
    from dataelf.ontology.graph.service import GraphService
    from tests.test_common_ontology import retail_contract,retail_request
    from dataelf.domains.ai_index.evidence import EvidenceCatalog
    catalog=EvidenceCatalog(tmp_path)
    raw=tmp_path/'input.json';raw.write_text('{"value":0}')
    row=catalog.import_file(raw,role='analysis_author')
    store=ArchiveStore(tmp_path,'analysis_author')
    digest=lambda path:hashlib.sha256(path.read_bytes()).hexdigest()
    try:
        store.register_existing(row['response_file'],row['response_hash'])
        spoof=tmp_path/'raw/ai_index/queries/fake/response.json'
        spoof.parent.mkdir(parents=True);spoof.write_bytes(raw.read_bytes())
        with pytest.raises(ArchiveError):
            store.register_existing(spoof.relative_to(tmp_path),digest(spoof))
        graph=GraphService(tmp_path/'ontology/graphs',tmp_path)
        candidate=graph.workspace('create',graph_id='case',review_policy='required')
        request=retail_request(tmp_path)
        graph.materialize(candidate,retail_contract(),request.sources)
        state=graph.state(candidate)
        graph.review(candidate,graph.binding(state),{'verdict':'approve','summary':'verified','issues':[]})
        result=graph.commit(candidate,expected_base=None,idempotency_key='v1')
        assert result.status=='completed'
        artifact=graph.store.path(result.graph_ref)/'graph.nt'
        ref=store.register_existing(artifact.relative_to(tmp_path),digest(artifact))
        assert store.bytes(ref['ref'])[1]==artifact.read_bytes()
        counterfeit=artifact.parent.with_name('r-unpublished')/artifact.name
        counterfeit.parent.mkdir();counterfeit.write_bytes(artifact.read_bytes())
        with pytest.raises(ArchiveError):
            store.register_existing(counterfeit.relative_to(tmp_path),digest(counterfeit))
        artifact.write_text('changed')
        with pytest.raises((ArchiveError,ValueError)):
            store.register_existing(artifact.relative_to(tmp_path),digest(artifact))
    finally:
        store.close()


def test_selected_custom_registry_bound_in_child_a_b_a(tmp_path,monkeypatch):
    from dataelf.config import DataElfConfig
    from dataelf.discovery import workflow
    from dataelf.discovery.contracts import JobSpec
    from dataelf.discovery.entry import run_job
    from dataelf.discovery.run_control import RunControl
    fixture = tmp_path/'bench_service.py'
    fixture.write_text("""
from types import SimpleNamespace
class Plugin:
    def __init__(self,config,manifest): self.manifest=manifest
    def normalize_spec(self,spec): return spec
a = SimpleNamespace(source_readers=('read_a',),source_writers=('write_a',))
b = SimpleNamespace(source_readers=('read_b',),source_writers=('write_b',))
""")
    monkeypatch.syspath_prepend(str(tmp_path))
    spec=JobSpec(domain='same',objective='fixture',workflow_policy=CLI_SKILL_REVIEW)
    observed=[]
    def inspect(job,config,store,workspace,plugin,context,explorer,execute):
        task=workspace/'task.json'
        task.write_text(json.dumps({'workspace':str(workspace),'domain':'same','role':'analyst','workflow_policy':CLI_SKILL_REVIEW}))
        env={**os.environ,'PYTHONPATH':os.pathsep.join((str(tmp_path),str(ROOT)))}
        result=subprocess.run([sys.executable,'-m','dataelf.context.bridge',str(task)],input='{"op":"setup"}',
                              capture_output=True,text=True,cwd=workspace,env=env,timeout=25,check=True)
        data=json.loads(result.stdout)
        observed.append((data['source_readers'],data['source_writers']))
        return job
    monkeypatch.setattr(workflow,'_run_stages',inspect)
    config=DataElfConfig(runtime={'workspace_dir':tmp_path/'runtime','workspaces_dir':tmp_path/'jobs','enable_sqlite':False})
    for i,letter in enumerate('aba'):
        directory=tmp_path/letter/'same'
        directory.mkdir(parents=True,exist_ok=True)
        (directory/'domain.yaml').write_text(
            "domain: same\nversion: '1'\ndisplay_name: Synthetic\nplugin: bench_service:Plugin\n"
            f"agent_services: bench_service:{letter}\nworkflows:\n  reviewed_analysis:\n    entry: builtins:tuple\n")
        work=tmp_path/f'job-{i}';work.mkdir()
        registry=DomainRegistry(directory.parent)
        job=run_job(spec,config,registry,control=RunControl(workspace_path=work))
        assert not job.error_message, job.error_message
        assert json.loads((work/'domain_services.json').read_text())['agent_services']==f'bench_service:{letter}'
        with pytest.raises(ValueError,match='change'):
            domain_services.bind(work,'same',agent_services='bench_service:c')
    assert observed==[([f'read_{c}'],[f'write_{c}']) for c in 'aba']
    old = tmp_path / 'old'
    old.mkdir()
    binding = old / 'domain_services.json'
    original = b'{"domain":"same"}\n'
    binding.write_bytes(original)
    job = run_job(spec, config, registry, control=RunControl(workspace_path=old))
    assert job.status == 'failed' and 'migrate_binding' in job.error_message
    assert binding.read_bytes() == original
    domain_services.migrate_binding(old, 'same', agent_services='bench_service:a', registry=registry)
    resumed = run_job(spec, config, registry, control=RunControl(workspace_path=old))
    assert not resumed.error_message, resumed.error_message
    assert observed[-1] == (['read_a'], ['write_a']) and len(observed) == 4


@pytest.mark.parametrize('enabled,offload',[(False,False),(False,True),(True,False),(True,True)])
def test_reviewed_host_mounts_and_filters_tools_before_start(tmp_path,enabled,offload):
    from dataelf.discovery.contracts import DiscoveryJob,DiscoveryContext,JobSpec
    from dataelf.discovery.analysis_review.launch import prepare_actor
    domain_services.bind(tmp_path,'ai_index')
    spec=JobSpec(domain='ai_index',objective='synthetic',workflow_policy=CLI_SKILL_REVIEW)
    job=DiscoveryJob(job_id='trial',spec=spec,workspace_path=str(tmp_path))
    session = tmp_path / 'reviews/analysis/sessions/0001_reviewer'
    session.mkdir(parents=True)
    context_path = session / 'context.json'
    context_path.write_text(json.dumps({'role':'reviewer', 'workspace':str(tmp_path), 'spec':spec.model_dump(mode='json')}))
    context=DiscoveryContext(spec=spec,manifest=DomainRegistry().load_manifest('ai_index'),workspace_path=str(tmp_path),
          prompt_path=str(tmp_path/'prompt.md'),env={'DATAELF_ANALYSIS_CONTEXT':str(context_path),
          'DATAELF_ANALYSIS_ROLE':'reviewer','DATAELF_ANALYSIS_TOOLS':'analysis_inspect',
          'DATAELF_CONTEXT_OPTIONS':json.dumps({'enabled':enabled,'result_offload_enabled':offload})})
    actual=prepare_actor(job,context)
    extensions={str(ext) for ext in actual.agent_resources.extensions}
    assert (str(ROOT/'dataelf/context/runtime.ts') in extensions)==enabled
    assert (actual.env.get('DATAELF_CONTEXT_OFFLOAD')=='1')==enabled
    assert (tmp_path/'.pi-tmp').exists()==enabled
    tools=set(actual.execution['tools'].split(','))
    assert ('context_read' in tools)==('context_find' in tools)==enabled


@pytest.mark.parametrize("process, config, task_options, mode", [
    (None, None, None, "enabled"),
    ('{"enabled":false}', None, None, "disabled"),
    ('{"enabled":false}', '{"enabled":true,"result_offload_enabled":false}', None, "read_only"),
    ('{"enabled":false}', '{"enabled":true}', '{"result_offload_enabled":false}', "read_only"),
    ('{"result_offload_enabled":false}', '{"enabled":false}', None, "disabled"),
    ('{"enabled":false}', '{"enabled":false}', '{"enabled":true}', "enabled"),
    ('{"enabled":false}', '{"enabled":true}', '{"enabled":false}', "disabled"),
], ids=["default", "process-disabled", "config-read-only", "task-read-only",
        "config-disabled", "task-enabled", "task-disabled"])
def test_role_configuration_is_shared_with_launch_and_protocol(tmp_path, monkeypatch, process, config, task_options, mode):
    if process is None:
        monkeypatch.delenv(KEY, raising=False)
    else:
        monkeypatch.setenv(KEY, process)
    config_env = {KEY: config} if config is not None else {}
    task_env = {KEY: task_options} if task_options is not None else {}
    task = {"workflow_policy": "cli_skill_review_v1", "spec": {"objective": "核对来源"}}
    options = role_options(task, config_env, task_env)
    # Composition and launch must use this resolved value even if ambient settings change.
    monkeypatch.setenv(KEY, '{"enabled":false}' if mode != "disabled" else '{"enabled":true}')
    env = {}
    enabled = mode != "disabled"
    assert configure(env, task, tmp_path, options) is enabled
    assert (env.get(FLAG) == "1") is enabled
    assert (tmp_path / ".pi-tmp").is_dir() is enabled
    assert json.loads(env[KEY]) == options.model_dump()

    business = {"inspect_example": {"schema": {"type": "object"}}}
    visible = prompt_registry(business, options)
    assert business.keys() == {"inspect_example"}
    assert (set(TOOLS) <= visible.keys()) is enabled
    for role in ("ontology_author", "ontology_reviewer", "analysis_author", "analysis_reviewer"):
        composed = {**task, "result_offload_enabled": options.result_offload_enabled}
        system, prompt = compose(role, composed, visible)
        section = system.split("## 本次工具协议", 1)[1].split("## 数据源 Skill", 1)[0]
        for name in TOOLS:
            assert (f"- {name}：" in section) is enabled
        assert ("original_tool_next_request" in section) is enabled
        for phrase in ("next_request", "UTF-8", "offset_bytes", "eof=true"):
            assert (phrase in section) is enabled
        assert ("仅可读回历史档案" in section) is (mode == "read_only")
        for phrase in ("text-v2", "native-file-v1", "preview_complete=false"):
            assert (phrase in section) is (mode == "enabled")
        assert input_manifest(role, system, prompt, visible, composed)["tools_hash"] == digest(visible)


def test_legacy_does_not_parse_unrelated_archive_settings(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY, 'unrelated-invalid-option')
    task = {"workflow_policy": "legacy"}
    options = role_options(task)
    env = {FLAG: "1"}
    assert not configure(env, task, tmp_path, options)
    assert FLAG not in env
    assert not list(tmp_path.iterdir())


def test_private_nonarchive_database_disables_role_tools_and_direct_bridge_setup(tmp_path):
    import sqlite3

    directory = tmp_path / ".dataelf-context"
    directory.mkdir()
    database = directory / "index.sqlite"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE metrics(k TEXT, v INTEGER)")
        db.execute("INSERT INTO metrics VALUES('tested', 1)")
    db.close()
    (directory / "report.md").write_text("Report")
    original = database.read_bytes()
    mtime = database.stat().st_mtime_ns
    task = {"role": "analyst", "workspace": str(tmp_path), "domain": "ai_index",
            "workflow_policy": CLI_SKILL_REVIEW}
    options = role_options(task)
    assert not options.enabled
    assert not role_options({"request": task}).enabled
    assert prompt_registry({}, options) == {}
    env = {FLAG: "1"}
    assert not configure(env, task, tmp_path, ContextConfig(enabled=True))
    assert FLAG not in env and not json.loads(env[KEY])["enabled"]
    assert "TMPDIR" not in env

    session = tmp_path / "reviews/analysis/sessions/0001_analyst"
    session.mkdir(parents=True)
    authorize_diagnostic_log(tmp_path, session / "context_offload.jsonl")
    path = session / "task.json"
    path.write_text(json.dumps(task))
    result = subprocess.run([sys.executable, "-m", "dataelf.context.bridge", str(path)],
                            env={**os.environ, "PYTHONPATH": str(ROOT), KEY: "{}", FLAG: "1"},
                            input='{"op":"setup"}', text=True, capture_output=True, check=False)
    assert result.returncode == 1
    assert json.loads(result.stdout)["error"]["code"] == "CONTEXT_PATH_CONFLICT"
    entries = [json.loads(line) for line in (session / "context_offload.jsonl").read_text().splitlines()]
    assert any(e["event"] == "initialization_failed" and e["code"] == "CONTEXT_PATH_CONFLICT"
               for e in entries)
    assert database.read_bytes() == original and database.stat().st_mtime_ns == mtime
    assert {f.name for f in directory.iterdir()} == {"index.sqlite", "report.md"}


def test_local_feedback_cannot_freeze_archive_as_evidence(tmp_path):
    from dataelf.discovery.artifacts import ArtifactContractError
    from dataelf.ontology.collaboration import ReviewLedger

    root = tmp_path / ".dataelf-context"
    root.mkdir()
    (root / "index.sqlite").write_bytes(b"private")
    (tmp_path / "business-link").symlink_to(root / "index.sqlite")
    report = tmp_path / "context" / "report.md"
    report.parent.mkdir()
    report.write_text("Business evidence")
    ledger = ReviewLedger(tmp_path, "analysis")
    # A local handoff accepts source evidence even when it is outside the report directory.
    domain_services.bind(tmp_path, "ai_index")
    (tmp_path / "insights").mkdir()
    (tmp_path / "insights" / "report.md").write_text("Local report")
    args = dict(object_kind="report", question="Check the source", paths=["insights/report.md"])
    context = {"role": "author", "workspace": str(tmp_path), "domain": "ai_index"}
    for path in (".dataelf-context/index.sqlite", "business-link"):
        with pytest.raises(ArtifactContractError):
            ledger.request(context, evidence=[path + "#"], idempotency_key=path, **args)
        with pytest.raises(ArtifactContractError):
            ledger.dependency(context, path)
    result = ledger.request(context, evidence=["context/report.md#"], idempotency_key="business", **args)
    assert (Path(result["snapshot_path"]) / "context/report.md").read_bytes() == report.read_bytes()
