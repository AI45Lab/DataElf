"""Real Pi wire checks for formal and local review and for legacy isolation."""

import hashlib
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread, Timer

import pytest

from dataelf.config import DataElfConfig
from dataelf.context.bridge import identity
from dataelf.context.store import ArchiveStore
from dataelf.discovery import workflow
from dataelf.discovery.analysis_review.collaboration_runtime import run_local_analysis
from dataelf.discovery.analysis_review.coordinator import run_analysis
from dataelf.discovery.contracts import DiscoveryContext, DiscoveryJob, JobSpec
from dataelf.discovery.domain_registry import DomainRegistry
from dataelf.discovery.domain_services import bind
from dataelf.discovery.legacy.pi_explorer import LegacyPiExplorer
from dataelf.discovery.policies import CLI_SKILL_REVIEW
from dataelf.discovery.run_control import RunControl, activate_run
from dataelf.ontology.collaboration import ReviewLedger
from dataelf_server.workflows.explorer import ServerExplorer
from tests.server.helpers import settings
from tests.test_ai_index_analysis_review import approve, setup
from tests.test_context_pi import assert_archive_prompt, message_text

ROOT = Path(__file__).resolve().parents[1]
KEY = 'DATAELF_CONTEXT_OPTIONS'
ARCHIVE_TEXT = 'Previously saved research output: retained zero and false.'


@pytest.mark.parametrize("scenario", [
    "read_only", "private_file", "private_symlink", "write_failure", "temp_file", "objects_file",
])
def test_analysis_review_wire_reads_history(tmp_path, monkeypatch, scenario):
    """Check actual prompts, manifests, requests, and submissions for all role launches."""
    for key in list(os.environ):
        if key.lower().endswith('_proxy'):
            monkeypatch.delenv(key,raising=False)
    monkeypatch.setenv(KEY, '{"enabled":false}')
    config_layer = {KEY: '{"enabled":true}'}
    task_layer = {KEY: json.dumps({"result_offload_enabled": scenario != "read_only",
                                   "result_threshold_bytes": 4000, "preview_bytes": 384})}

    workspace=tmp_path/'workspace'
    bind(workspace,'ai_index')
    archive = workspace / ".dataelf-context"
    occupied = scenario in ("private_file", "private_symlink", "temp_file", "objects_file")
    original = b"Owned by caller"
    if scenario in ("temp_file", "objects_file"):
        conflict = workspace / ".pi-tmp" if scenario == "temp_file" else archive / "objects"
        conflict.parent.mkdir(exist_ok=True)
        conflict.write_bytes(original)
    if scenario == "private_file":
        archive.write_bytes(original)
    if scenario == "private_symlink":
        target = tmp_path / "elsewhere"
        target.mkdir()
        (target / "untouched").write_bytes(original)
        archive.symlink_to(target, target_is_directory=True)
    # A regular business file named context must not disable the archive.
    (workspace / "context").write_bytes(original)
    state = "disabled" if occupied else "read_only" if scenario == "read_only" else "full"
    fallback_text = "value012" * 1800
    control=RunControl(workspace_path=workspace)
    stage = 'formal'
    requests=[]
    errors=[]
    steps={}

    def action(body):
        pattern = ('reviews/analysis/sessions/*/context.json' if stage == 'formal'
                   else 'reviews/analysis/collaboration/requests/*/sessions/*/context.json')
        path = sorted(workspace.glob(pattern))[-1]
        task = json.loads(path.read_text())
        directory = path.parent
        label = stage + '-' + task['role']
        count = steps[label] = steps.get(label, 0) + 1
        assert_archive_prompt(body, directory, 'analysis', state)
        if occupied:
            records = [json.loads(line) for line in (directory / "context_offload.jsonl").read_text().splitlines()]
            failures = [record for record in records if record["event"] == "initialization_failed"]
            assert len(failures) == 1
            assert failures[0]["operation"] == "activate_role" and failures[0]["reason"]
            registry = json.loads((directory / "tools.json").read_text())
            actual_names = {tool["function"]["name"] for tool in body["tools"]}
            assert registry.keys() <= actual_names
            native = {"read", "bash", "write", "edit", "dataelf_submit_output"} if task["role"] == "analyst" else set()
            assert actual_names == registry.keys() | native
        logs = workspace / "logs"
        if stage == "local":
            command_path = next(logs.glob("local_review_*_command.json"))
        elif task["role"] == "analyst":
            command_path = logs / "pi_command.json"
        else:
            command_path = next(logs.glob("analysis_reviewer_*_command.json"))
        command = json.loads(command_path.read_text())["command"]
        assert (str(ROOT / "dataelf/context/runtime.ts") in command) is (not occupied)
        if "--tools" in command:
            declared = set(command[command.index("--tools") + 1].split(","))
            assert declared.intersection({"context_read", "context_find"}) == (
                set() if occupied else {"context_read", "context_find"})
        requests.append({'label': label, 'body': body})
        if scenario == "read_only" and count == 1:
            _, scope = identity(path)
            store = ArchiveStore(workspace, scope)
            try:
                ref = store.save(ARCHIVE_TEXT.encode(), raw=True, tool='previous_session')['ref']
            finally:
                store.close()
            return 'context_read', {'ref': ref, 'offset_bytes': 0, 'max_bytes': 4096}
        if scenario == "read_only":
            text = message_text(next(m for m in reversed(body['messages']) if m['role'] == 'tool'))
            assert json.loads(text)['text'] == ARCHIVE_TEXT
            records = [json.loads(line) for line in (directory/'context_offload.jsonl').read_text().splitlines()]
            assert any(record['event'] == 'context_read' for record in records)
            assert count == 2
        elif scenario == "write_failure" and task["role"] == "analyst":
            # Trigger a storage fault only after Pi has installed the extension.
            objects = archive / "objects"
            backup = archive / "objects-before-fault"
            if count == 1:
                objects.rename(backup)
                objects.write_text("simulated storage failure")
                return "bash", {"command": "printf 'value012%.0s' {1..1800}"}
            assert count == 2
            message = next(m for m in reversed(body["messages"]) if m["role"] == "tool")
            assert message_text(message) == fallback_text
            records = [json.loads(line) for line in (directory/'context_offload.jsonl').read_text().splitlines()]
            assert any("failed" in record["event"] for record in records)
            objects.unlink()
            backup.rename(objects)
        else:
            assert count == 1
        if task['role']=='analyst':
            return 'analysis_submit',{'idempotency_key':'synthetic-report'}
        if stage=='formal':
            return 'analysis_review_submit',approve(task['submission'])
        return 'review_feedback_submit',{'request_id':task['review_request_id'],'answer':'The checked sample is bounded.',
                                         'checks':[],'issues':[]}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass
        def do_POST(self):
            try:
                body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                tool,args=action(body)
                delta={'role':'assistant','tool_calls':[{'index':0,'id':f'c{len(requests)}','type':'function',
                       'function':{'name':tool,'arguments':json.dumps(args)}}]}
                frames=[{'choices':[{'index':0,'delta':delta,'finish_reason':None}]},
                        {'choices':[{'index':0,'delta':{},'finish_reason':'tool_calls'}]}]
                raw=(''.join('data: '+json.dumps(f)+'\n\n' for f in frames)+'data: [DONE]\n\n').encode()
                self.send_response(200);self.send_header('Content-Type','text/event-stream')
                self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
            except Exception as error:
                errors.append(repr(error));self.send_error(500);control.cancel()
    http=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    worker=Thread(target=http.serve_forever,daemon=True);worker.start()
    timer=Timer(360,control.cancel);timer.start()
    try:
        agent=tmp_path/'agent';agent.mkdir();(tmp_path/'npm').symlink_to(ROOT/'.pi/npm',target_is_directory=True)
        model={'baseUrl':f'http://127.0.0.1:{http.server_port}/v1','api':'openai-completions','apiKey':'synthetic',
               'models':[{'name':'Fixture','id':'fixture','reasoning':False,'input':['text'],'contextWindow':128000,
               'maxTokens':4096,'cost':{'input':0,'output':0,'cacheRead':0,'cacheWrite':0}}]}
        (agent/'models.json').write_text(json.dumps({'providers':{'fixture':model}}))
        (agent/'settings.json').write_text(json.dumps({'retry':{'enabled':False},'compaction':{'enabled':False}}))
        runtime_env={'PI_CODING_AGENT_DIR':str(agent),**task_layer}
        cfg=DataElfConfig(explorer={'pi':{'binary':str(ROOT/'node_modules/.bin/pi'),'model':'fixture/fixture','cwd':str(ROOT),
                              'extra_args':'--offline --thinking off','log_mode':'quiet'}},env=config_layer)
        with activate_run(control):
            _,spec,report_contract=setup(workspace)
            spec=spec.model_copy(update={'workflow_policy':CLI_SKILL_REVIEW,'parameters':{}})
            (workspace/'prompts/original.md').write_text(spec.objective)
            from dataelf.discovery.output_submission import submission_schema
            from dataelf.ontology.wire_schema import provider_schema
            (workspace/'prompts/output_contract.json').write_text(json.dumps(
                {'contract':report_contract.model_dump(mode='json'),'protected_paths':[]}))
            (workspace/'prompts/output_tool_schema.json').write_text(json.dumps(
                provider_schema(submission_schema(report_contract))))
            job=DiscoveryJob(job_id='fixture',spec=spec,workspace_path=str(workspace))
            context=DiscoveryContext(workspace_path=str(workspace),spec=spec,manifest=DomainRegistry().load_manifest('ai_index'),
                                     prompt_path=str(workspace/'prompts/original.md'),env=runtime_env)
            result,review=run_analysis(job,context,report_contract,cfg)
            assert result.status=='completed' and review.status=='pass'
            assert review.metrics["independent"]
            assert any(item.path == "insights/final_brief.md" for item in result.artifacts)
            approved = json.loads((workspace / "reviews/analysis/approved.json").read_text())
            report = "insights/final_brief.md"
            if scenario in ("temp_file", "objects_file"):
                job.artifacts = result.artifacts
                completed = workflow.finalize_job(job, workflow.NullStore(), workspace, None, review)
                assert completed.status == "completed"
                index = json.loads((workspace / "workspace_index.json").read_text())
                assert index["status"] == "completed"
                manifest = json.loads((workspace / "artifact_manifest.json").read_text())["artifacts"]
                delivered = next(item for item in manifest if item["path"] == report)
                expected = hashlib.sha256((workspace / report).read_bytes()).hexdigest()
                assert delivered["role"] == "output"
                assert approved["files"][report] == expected
                assert delivered["checksum"] == "sha256:" + expected
            stage='local'
            ledger=ReviewLedger(workspace,'analysis')
            request=ledger.request({'role':'analyst','workspace':str(workspace),'domain':'ai_index'},object_kind='report',
                                   question='Is the stated scope supported?',paths=['insights/final_brief.md'],
                                   evidence=[],idempotency_key='local-probe')
            run_local_analysis(job,context,report_contract,cfg,request)
            assert ledger.load(request['request_id'])['feedback']
            assert set(steps)=={'formal-analyst','formal-reviewer','local-reviewer'}
            session_logs = [path.relative_to(workspace).as_posix()
                            for path in (workspace / "reviews").rglob("context_offload.jsonl")]
            registered = json.loads((workspace / ".dataelf-context-logs.json").read_text())["logs"]
            assert len(session_logs) == 3 and sorted(registered) == sorted(session_logs)
            assert (workspace / "context").read_bytes() == original
            if scenario in ("temp_file", "objects_file"):
                assert conflict.read_bytes() == original
                if scenario == "objects_file":
                    assert not (archive / ".initialize.lock").exists()
            if scenario == "private_file":
                assert archive.read_bytes() == original
            elif scenario == "private_symlink":
                assert archive.is_symlink() and list(target.iterdir()) == [target / "untouched"]
                assert (target / "untouched").read_bytes() == original
    finally:
        timer.cancel();http.shutdown();http.server_close();worker.join(2)
        (tmp_path/'provider-audit.json').write_text(json.dumps({'state':state,'scenario':scenario,'errors':errors,'calls':requests},ensure_ascii=False))
        assert not errors,errors


@pytest.mark.parametrize('domain,profile',[('ai_index','research'),('finance','research'),
                                         ('trajectory_analysis','research'),('ai_index','server')])
def test_legacy_provider_has_no_archive_tools(tmp_path,domain,profile):
    bodies=[]
    class Provider(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_POST(self):
            bodies.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            chunk={'choices':[{'index':0,'delta':{'role':'assistant','content':'done'},'finish_reason':None}]}
            end={'choices':[{'index':0,'delta':{},'finish_reason':'stop'}]}
            body=('data: '+json.dumps(chunk)+'\n\ndata: '+json.dumps(end)+'\n\ndata: [DONE]\n\n').encode()
            self.send_response(200); self.send_header('Content-Type','text/event-stream')
            self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
    http=ThreadingHTTPServer(('127.0.0.1',0),Provider);worker=Thread(target=http.serve_forever,daemon=True);worker.start()
    try:
        workspace=tmp_path/'workspace';workspace.mkdir()
        agent=tmp_path/'agent';agent.mkdir();(tmp_path/'npm').symlink_to(ROOT/'.pi/npm',target_is_directory=True)
        (agent/'settings.json').write_text(json.dumps({'retry':{'enabled':False}}))
        model={'baseUrl':f'http://127.0.0.1:{http.server_port}/v1','api':'openai-completions','apiKey':'synthetic',
               'models':[{'name':'Fixture','id':'fixture','reasoning':False,'input':['text'],'contextWindow':128000,
                          'maxTokens':4096,'cost':{'input':0,'output':0,'cacheRead':0,'cacheWrite':0}}]}
        (agent/'models.json').write_text(json.dumps({'providers':{'fixture':model}}))
        (workspace/'prompt.md').write_text('Return a short result.')
        spec=JobSpec(domain=domain,objective='fixture',workflow_policy='legacy',workflow_profile=profile)
        context=DiscoveryContext(spec=spec,manifest=DomainRegistry().load_manifest(domain),workspace_path=str(workspace),
                                 prompt_path=str(workspace/'prompt.md'),env={'PI_CODING_AGENT_DIR':str(agent),
                                 'DATAELF_CONTEXT_OPTIONS':'{"enabled":true}','PATH':os.environ['PATH']})
        job=DiscoveryJob(job_id='fixture',spec=spec,workspace_path=str(workspace))
        binary=str(ROOT/'node_modules/.bin/pi')
        if profile=='server':
            cfg=settings(project_root=tmp_path,state_dir=tmp_path/'state')
            cfg.core.explorer.pi.binary=binary;cfg.core.explorer.pi.model='fixture/fixture'
            cfg.core.explorer.pi.extra_args='--offline --thinking off'
            runner=ServerExplorer(cfg)._runner('scope_v2')
        else:
            runner=LegacyPiExplorer(pi_binary=binary,model='fixture/fixture',cwd=tmp_path,log_mode='quiet',
                                    extra_args='--offline --thinking off')
        result=runner.run(job,context)
        assert result.status=='completed',result.error_message
        assert len(bodies)==1
        assert not {'context_read','context_find'} & {t['function']['name'] for t in bodies[0].get('tools',[])}
        system='\n'.join(m['content'] for m in bodies[0]['messages'] if m['role']=='system')
        for name in ('context_read','context_find','original_tool_next_request','preview_complete=false'):
            assert name not in system
        logs=workspace/'logs'
        command=next(logs.glob('*_command.json')).read_text()
        assert '/context/runtime.ts' not in command
        assert not (workspace/'.dataelf-context').exists() and not list(workspace.rglob('context_offload.jsonl'))
        assert not (workspace / '.dataelf-context-logs.json').exists()
        (tmp_path/'provider-request.json').write_text(json.dumps(bodies[0],ensure_ascii=False))
    finally:
        http.shutdown();http.server_close();worker.join(2)
