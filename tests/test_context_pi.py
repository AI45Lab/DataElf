"""Real Pi HTTP round trips for archive writes, paging, and dynamic graph tools."""
from collections import Counter
import errno
import hashlib
import json
import os
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path
from threading import Thread,Timer
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import pytest
from dataelf.config import DataElfConfig
from dataelf.context.tools import schemas as archive_schemas
from dataelf.discovery.domain_services import bind
from dataelf.discovery.policies import CLI_SKILL_REVIEW
from dataelf.ontology.config import OntologyConfig,RoleConfig
from dataelf.ontology.runtime import PiOntologyAgent
from dataelf.ontology.pipeline import run_ontology
from dataelf.ontology.sources import digest
from dataelf.discovery.run_control import RunControl,activate_run
from tests.test_common_ontology import retail_request,retail_contract
ROOT=Path(__file__).resolve().parents[1]

TOOLS = {'context_read', 'context_find'}


def assert_archive_prompt(body, directory, family, state):
    file = directory / ('authoring.md' if family == 'graph' else 'system.md')
    system = file.read_text()
    model_system = '\n'.join(m['content'] for m in body['messages'] if m['role'] == 'system')
    assert system.strip() in model_system
    enabled = state != 'disabled'
    protocols = system.split('## 本次工具协议', 1)[1].split('## 数据源 Skill', 1)[0]
    for name in TOOLS:
        assert (f'- {name}：' in protocols) is enabled
        assert (name in model_system) is enabled
    named = {t['function']['name']:t['function'] for t in body['tools']}
    assert (set(named) & TOOLS) == (TOOLS if enabled else set())
    if enabled:
        for name in TOOLS:
            wire = named[name]['parameters']
            assert set(wire['properties']) == set(archive_schemas()[name]['schema']['properties'])
        for phrase in ('next_request','UTF-8','offset_bytes','eof=true','original_tool_next_request'):
            assert phrase in protocols, phrase
    else:
        assert 'original_tool_next_request' not in model_system
    full = state == 'full'
    for phrase in ('text-v2','native-file-v1','preview_complete=false'):
        assert (phrase in protocols) is full
    assert ('仅可读回历史档案' in protocols) is (state == 'read_only')
    registry = json.loads((directory / ('tool_schemas.json' if family=='graph' else 'tools.json')).read_text())
    assert not TOOLS.intersection(registry)
    manifest=json.loads((directory/'composed_input.json').read_text())
    assert manifest['system_hash'] == digest(system)
    if family=='graph':
        # Graph roles compose only their advertised business subset; schemas may also
        # contain tools reserved for a different role or phase.
        names=[line[2:].split('：',1)[0] for line in protocols.splitlines() if line.startswith('- ')]
        expected={name:registry.get(name) for name in names if name not in TOOLS}
    else:
        expected=dict(registry)
    if enabled:
        expected.update(archive_schemas())
    assert manifest['tools_hash']==digest(expected)


def message_text(message):
    body=message.get('content','')
    return body if isinstance(body,str) else '\n'.join(b.get('text','') for b in body if b.get('type')=='text')

@pytest.mark.parametrize(("interface", "context_first", "conflict", "registration_eio"), [
    ("split", False, None, False), ("union", True, None, False),
    ("split", False, ".pi-tmp", False), ("split", False, ".dataelf-context/objects", False),
    ("split", False, None, True),
], ids=["split", "union", "occupied-temp", "occupied-objects", "registration-eio"])
def test_ontology_roles_offload_and_publish(tmp_path,monkeypatch,capsys,interface,context_first,conflict,registration_eio):
    for key in list(os.environ):
        if key.lower().endswith('_proxy'):monkeypatch.delenv(key,raising=False)
    monkeypatch.delenv('DATAELF_CONTEXT_OPTIONS',raising=False)
    from dataelf.context import launch
    workspace=tmp_path/'workspace';workspace.mkdir()
    bind(workspace,'ai_index')
    attempts = []
    original_authorize = launch.authorize_diagnostic_log

    def counted_authorize(root, log_path):
        assert Path(root) == workspace
        attempts.append(Path(log_path).relative_to(workspace).as_posix())
        if registration_eio:
            raise OSError(errno.EIO, "simulated registry I/O error")
        return original_authorize(root, log_path)

    monkeypatch.setattr(launch, "authorize_diagnostic_log", counted_authorize)
    if conflict:
        occupied = workspace / conflict
        occupied.parent.mkdir(exist_ok=True)
        occupied.write_bytes(b"caller-owned: preserved")
    request=retail_request(workspace).model_copy(update={'domain':'ai_index','workflow_policy':'cli_skill_review_v1'})
    rows=json.loads((workspace/'orders.json').read_text());rows[0]['note']='HEAD '+('x'*6000)+' HIDDEN-SYNTHETIC-MIDDLE '+('y'*7000)+' TAIL'
    (workspace/'orders.json').write_text(json.dumps(rows,ensure_ascii=False))
    contract=retail_contract().model_dump(mode='json');contract['domain']='ai_index'
    directories=[];requests=[];steps={};failures=[];offloaded={};readback={}
    control=RunControl(workspace_path=workspace)
    from dataelf.ontology import runtime
    run_pi = runtime._run_pi_process
    archive_tools = TOOLS
    writes = {'ontology_execute', 'ontology_author', 'ontology_draft', 'ontology_upsert_mapping',
              'graph_workspace', 'graph_update', 'graph_commit'}
    warning = "ordinary fixture bridge warning"
    token = "private-fixture-bridge-token"
    if registration_eio:
        # Emit mixed stderr from the actual child invoking the bridge. Keep stdout and its exit status intact.
        wrapper = tmp_path / "bridge-with-warning"
        probe = json.dumps({"event":"fixture_warning", "detail":"Bearer " + token})
        wrapper.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-m" ] && [ "$2" = "dataelf.context.bridge" ]; then\n'
            f"  echo {shlex.quote(warning)} >&2\n"
            f"  echo {shlex.quote('CONTEXT_DIAGNOSTIC ' + probe)} >&2\n"
            "fi\n"
            f'exec {shlex.quote(sys.executable)} "$@"\n'
        )
        wrapper.chmod(0o700)

    def launch_in_order(command, **kwargs):
        command = list(command)
        if registration_eio:
            kwargs["env"] = {**kwargs["env"], "DATAELF_PYTHON":str(wrapper)}
        ontology = command.index(str(ROOT / 'dataelf/ontology/runtime/ontology.ts'))
        extension = str(ROOT / 'dataelf/context/runtime.ts')
        if conflict:
            assert extension not in command
            return run_pi(command, **kwargs)
        archive = command.index(extension)
        assert command[archive-1] == command[ontology-1] == '--extension'
        if (archive < ontology) != context_first:
            command[archive], command[ontology] = command[ontology], command[archive]
        return run_pi(command, **kwargs)
    monkeypatch.setattr(runtime, '_run_pi_process', launch_in_order)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*a):pass
        def do_POST(self):
            try:
                body=json.loads(self.rfile.read(int(self.headers['Content-Length'])));requests.append(body)
                context=json.loads((directories[-1]/'context.json').read_text());role=context['role']
                steps[role]=steps.get(role,0)+1;step=steps[role]
                names={t['function']['name'] for t in body['tools']}
                assert names.intersection(archive_tools) == (set() if conflict else archive_tools)
                assert_archive_prompt(body, directories[-1], 'graph', 'disabled' if conflict else 'full')
                advertised = json.loads((directories[-1] / 'tool_registry.json').read_text())['advertised']
                assert set(advertised) == names
                if role == 'reviewer':
                    assert not (names & writes)
                assert ('ontology_upsert_class' in names)==(role=='modeler' and context['control_limits']['author_interface']=='split')
                if step==1:name,args='ontology_evidence',{'operation':'replay','file':'orders.json','pointer':'/0','max_bytes':16000}
                elif conflict:
                    assert step == 2
                    text = message_text(next(m for m in reversed(body['messages']) if m['role']=='tool'))
                    assert 'HIDDEN-SYNTHETIC-MIDDLE' in text
                    name, args = 'ontology_submit', contract if role == 'modeler' else {
                        'verdict': 'approve', 'summary': 'Reviewed the original source evidence', 'issues': []}
                elif step==2:
                    text=message_text([m for m in body['messages'] if m['role']=='tool'][-1])
                    meta=json.loads(text.split('\n')[0]);assert meta['context_offload']=='text-v2',text[:400]
                    assert len(text.encode())<6000 and 'HIDDEN-SYNTHETIC-MIDDLE' not in text;offloaded[role]=meta
                    name,args='context_find',{'tool':'ontology_evidence'}
                elif step==3:
                    found=json.loads(message_text([m for m in body['messages'] if m['role']=='tool'][-1]))
                    assert offloaded[role]['ref'] in {entry['ref'] for entry in found['items']}
                    name,args='context_read',offloaded[role]['next_request']['arguments']
                else:
                    page=json.loads(message_text([m for m in body['messages'] if m['role']=='tool'][-1]))
                    assert page['ref']==offloaded[role]['ref']
                    readback.setdefault(role,[]).append(page['text'])
                    if page['next_request']:
                        assert page['next_request']['tool'] == 'context_read'
                        assert page['next_request']['arguments']['offset_bytes'] == sum(
                            len(part.encode()) for part in readback[role]
                        )
                        name,args='context_read',page['next_request']['arguments']
                    else:
                        assert page['eof']
                        restored=''.join(readback[role])
                        assert 'HIDDEN-SYNTHETIC-MIDDLE' in restored
                        assert hashlib.sha256(restored.encode()).hexdigest()==offloaded[role]['content_hash']
                        business_result=json.loads(restored)
                        assert 'ontology_inspect' in business_result['available_tools']
                        assert not (archive_tools & set(business_result['available_tools']))
                        name,args='ontology_submit',contract if role=='modeler' else {'verdict':'approve','summary':'Synthetic evidence and exact candidate checked','issues':[]}
                chunks=[{'choices':[{'index':0,'delta':{'role':'assistant','tool_calls':[{'index':0,'id':f'{role}-{step}','type':'function','function':{'name':name,'arguments':json.dumps(args)}}]},'finish_reason':None}]},
                        {'choices':[{'index':0,'delta':{},'finish_reason':'tool_calls'}],'usage':{'prompt_tokens':100,'completion_tokens':50,'total_tokens':150}}]
                raw=(''.join('data: '+json.dumps(c)+'\n\n' for c in chunks)+'data: [DONE]\n\n').encode()
                self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
            except BaseException as error:
                failures.append(repr(error));self.send_error(500);control.cancel()
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    agent=tmp_path/'agent';agent.mkdir()
    (agent/'settings.json').write_text(json.dumps({'retry':{'enabled':False},'compaction':{'enabled':False}}))
    (agent/'models.json').write_text(json.dumps({'providers':{'fixture':{'baseUrl':f'http://127.0.0.1:{server.server_port}/v1','api':'openai-completions','apiKey':'synthetic','models':[{'id':'fixture','name':'Fixture','reasoning':False,'input':['text'],'contextWindow':128000,'maxTokens':8192,'cost':{'input':0,'output':0,'cacheRead':0,'cacheWrite':0}}]}}}))
    cfg=DataElfConfig(explorer={'pi':{'binary':str(ROOT/'node_modules/.bin/pi'),'cwd':str(ROOT),'model':'fixture/fixture','log_mode':'quiet'}},env={'PI_CODING_AGENT_DIR':str(agent),'PATH':os.environ['PATH']})
    actual=PiOntologyAgent(cfg)
    def traced(role,context,directory,role_config):
        directories.append(directory);return actual(role,context,directory,role_config)
    role=RoleConfig(author_interface=interface,timeout_seconds=240)
    timer=Timer(480,control.cancel);timer.start()
    try:
        output_subdir = "graphs/research" if context_first else OntologyConfig().output_subdir
        config = OntologyConfig(output_subdir=output_subdir, modeler=role, reviewer=role,
                                max_repairs=0, delivery={"enabled":False})
        with activate_run(control):
            result = run_ontology(request, config=config, agent=traced)
        assert not failures,failures
        assert result.status=='completed',result.error_message
        expected_logs = [(directory / "context_offload.jsonl").relative_to(workspace).as_posix()
                         for directory in directories]
        assert result.graph_ref and len(directories) == 2
        assert attempts == expected_logs
        assert all(path.startswith(output_subdir + "/runs/") for path in expected_logs)
        for directory in directories:
            assert "_diagnostic_log_attempted" not in json.loads((directory / "context.json").read_text())
        parent_diagnostics = [
            json.loads(line.removeprefix("CONTEXT_DIAGNOSTIC "))
            for line in capsys.readouterr().err.splitlines() if line.startswith("CONTEXT_DIAGNOSTIC ")]
        registration_failures = [row for row in parent_diagnostics if row["event"] == "diagnostic_registration_failed"]
        assert len(registration_failures) == (2 if registration_eio else 0)
        registry_path = workspace / ".dataelf-context-logs.json"
        if registration_eio:
            assert not registry_path.exists()
            assert all(not (workspace / name).exists() for name in expected_logs)
        else:
            assert sorted(json.loads(registry_path.read_text())["logs"]) == sorted(expected_logs)
        (tmp_path / "registration-audit.json").write_text(json.dumps({
            "attempts": attempts, "failures": registration_failures, "published": result.graph_ref}))
        (tmp_path/'requests.json').write_text(json.dumps(requests,ensure_ascii=False))
        if conflict:
            assert result.graph_ref and steps == {'modeler': 2, 'reviewer': 2}
            assert occupied.read_bytes() == b"caller-owned: preserved"
            for directory in directories:
                records = [json.loads(line) for line in (directory / 'context_offload.jsonl').read_text().splitlines()]
                failed = [r for r in records if r['event'] == 'initialization_failed']
                assert len(failed) == 1 and failed[0]['operation'] == 'activate_role' and failed[0]['reason']
            return
        assert set(offloaded)=={'modeler','reviewer'}==set(readback)
        assert len(requests)==6+sum(len(items) for items in readback.values())
        for directory in directories:
            if registration_eio:
                stderr = (directory / "stderr.log").read_text()
                assert token not in stderr and warning not in stderr
                records = [json.loads(line.removeprefix("CONTEXT_DIAGNOSTIC ")) for line in stderr.splitlines()
                           if line.startswith("CONTEXT_DIAGNOSTIC ")]
                assert any(row["event"] == "fixture_warning" and "[redacted]" in row["detail"] for row in records)
                events = [json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines()]
                executed = [(e["toolName"], e["toolCallId"]) for e in events
                            if e["type"] == "tool_execution_start" and e["toolName"] in TOOLS]
                assert {name for name, _ in executed} == TOOLS
                ids = {call_id for _, call_id in executed}
                assert len(ids) == len(executed)
                returned = [request["messages"][-1].get("tool_call_id") for request in requests]
                assert Counter(call_id for call_id in returned if call_id in ids) == Counter(ids)
                actual = [(row["event"], row["call_id"]) for row in records if row["event"] in TOOLS]
                assert Counter(actual) == Counter(executed)
                assert {"extension_installed", "projected"} <= {item["event"] for item in records}
            else:
                records = [json.loads(line) for line in (directory/'context_offload.jsonl').read_text().splitlines()]
                assert archive_tools <= {item['event'] for item in records}
            registry=json.loads((directory/'tool_registry.json').read_text())
            for key in ('advertised','executable'):
                assert archive_tools <= set(registry[key])
                if directory.name.endswith('reviewer'):
                    assert not (set(registry[key]) & writes)
            assert not (archive_tools & json.loads((directory/'tool_schemas.json').read_text()).keys())
            saved_system=(directory/'authoring.md').read_text()
            assert all(tool in saved_system.split('## 本次工具协议', 1)[1] for tool in archive_tools)
            activation=next(r for r in records if r['event']=='extension_installed')
            assert activation['cwd']==str(ROOT)
            assert (workspace/'.pi-tmp').stat().st_mode & 0o777 == 0o700
            assert activation['pi_version']
            assert activation['storage']['effective_journal_mode']=='delete'
    finally:
        (tmp_path/'first-failure.json').write_text(json.dumps(failures))
        timer.cancel();server.shutdown();server.server_close();thread.join(2)


@pytest.mark.parametrize("foreign", [False, True], ids=["write-failure", "foreign-database"])
def test_analysis_archive_preserves_receipts_and_falls_back_on_write_failure(tmp_path, foreign):
    """One real Pi process tests both successful storage and exact failure passthrough."""
    workspace = tmp_path/'workspace'
    bind(workspace, 'ai_index')
    if foreign:
        from tests.test_context_identity import business_database, business_snapshot
        business = business_database(workspace).rename(workspace / ".dataelf-context")
        initial = business_snapshot(business)
    task = tmp_path/'context.json'
    task.write_text(json.dumps({'workspace': str(workspace), 'domain': 'ai_index',
                                'workflow_policy': CLI_SKILL_REVIEW, 'role': 'analyst'}))
    sentinel = 'OFFLOAD-MIDDLE-561e'
    text = '头abc😀' * 900 + sentinel + '尾abc😀' * 900
    digest_bytes = hashlib.sha256(text.encode()).hexdigest()
    details = {'control_event': {'kind': 'synthetic_receipt', 'candidate_hash': 'd' * 64,
                                 'submission_hash': 'a' * 64}}
    source = tmp_path/'tool-result.txt'
    source.write_text(text)
    fixture = tmp_path/'large.ts'
    fixture.write_text(r"""
import {appendFileSync, readFileSync, renameSync, writeFileSync} from 'node:fs';

export default function(pi: any) {
    pi.registerTool({
        name: 'large_result',
        label: 'Large',
        description: 'Return local test text',
        parameters: {type: 'object', properties: {fail: {type: 'boolean'}}, required: ['fail']},
        async execute(_id: string, args: {fail: boolean}) {
            appendFileSync(process.env.TEST_COUNTER!, String(args.fail) + '\n');
            if (args.fail) {
                const dir = process.env.TEST_OBJECTS!;
                renameSync(dir, dir + '-before-failure');
                writeFileSync(dir, 'fixture');
            }
            return {
                content: [{type: 'text', text: readFileSync(process.env.TEST_TEXT!, 'utf8')}],
                details: JSON.parse(process.env.TEST_DETAILS!),
            };
        },
    });
}
""")
    requests = []
    errors = []
    pages = []
    reference = None
    checking_fallback = False

    def next_action(body):
        nonlocal reference, checking_fallback
        tools = {item['function']['name'] for item in body['tools']}
        if foreign:
            assert not TOOLS.intersection(tools)
            if len(requests) == 1:
                return 'large_result', {'fail': False}
            assert len(requests) == 2
            result = next(m for m in reversed(body['messages']) if m['role'] == 'tool')
            assert message_text(result) == text
            return None
        assert TOOLS <= tools
        if len(requests) == 1:
            return 'large_result', {'fail': False}

        output = message_text(next(m for m in reversed(body['messages']) if m['role'] == 'tool'))
        if reference is None:
            assert sentinel not in output and len(output.encode()) < 4000
            envelope = json.loads(output.splitlines()[0])
            assert envelope['context_offload'] == 'text-v2'
            assert envelope['content_hash'] == digest_bytes and not envelope['is_error']
            reference = envelope['ref']
            return 'context_read', envelope['next_request']['arguments']

        if checking_fallback:
            assert output == text
            return None

        page = json.loads(output)
        assert page['ref'] == reference and page['text']
        pages.append(page['text'])
        if request := page['next_request']:
            assert request['tool'] == 'context_read'
            assert request['arguments']['offset_bytes'] == sum(len(part.encode()) for part in pages)
            return 'context_read', request['arguments']
        assert page['eof']
        restored = ''.join(pages)
        assert restored == text and hashlib.sha256(restored.encode()).hexdigest() == digest_bytes
        checking_fallback = True
        return 'large_result', {'fail': True}

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(body)
            try:
                assert len(requests) < 16
                action = next_action(body)
            except Exception as error:
                errors.append(repr(error))
                action = None
            delta = {'role': 'assistant', 'content': 'done'}
            if action:
                tool, args = action
                delta = {'role': 'assistant', 'tool_calls': [
                    {'index': 0, 'id': f'probe-{len(requests)}', 'type': 'function',
                     'function': {'name': tool, 'arguments': json.dumps(args)}}
                ]}
            frames = [
                {'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls' if action else 'stop'}]},
            ]
            raw = (''.join('data: ' + json.dumps(frame) + '\n\n' for frame in frames) + 'data: [DONE]\n\n').encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Provider)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        agent = tmp_path/'agent'
        agent.mkdir()
        model = {'id': 'local', 'name': 'Fixture', 'contextWindow': 128000, 'maxTokens': 4096,
                 'reasoning': False, 'input': ['text'],
                 'cost': {'input': 0, 'output': 0, 'cacheRead': 0, 'cacheWrite': 0}}
        provider = {'baseUrl': f'http://127.0.0.1:{server.server_port}/v1', 'apiKey': 'synthetic',
                    'api': 'openai-completions', 'models': [model]}
        (agent/'models.json').write_text(json.dumps({'providers': {'fixture': provider}}))
        (agent/'settings.json').write_text(json.dumps({'retry': {'enabled': False}, 'compaction': {'enabled': False}}))
        counter = tmp_path/'calls'
        env = {key: os.environ[key] for key in ('PATH', 'HOME', 'LANG', 'TMPDIR') if key in os.environ}
        env.update(
            PI_CODING_AGENT_DIR=str(agent), DATAELF_PYTHON=sys.executable, PYTHONPATH=str(ROOT),
            DATAELF_ANALYSIS_CONTEXT=str(task), DATAELF_CONTEXT_OFFLOAD='1',
            DATAELF_CONTEXT_OPTIONS=json.dumps({'enabled': True, 'result_offload_enabled': True,
                                               'result_threshold_bytes': 4000, 'preview_bytes': 384}),
            TEST_TEXT=str(source), TEST_COUNTER=str(counter), TEST_OBJECTS=str(workspace/'.dataelf-context/objects'),
            TEST_DETAILS=json.dumps(details),
        )
        command = [str(ROOT/'node_modules/.bin/pi'), '--mode', 'json', '--offline', '--no-session', '--approve',
                   '--no-extensions', '--no-skills', '--tools', 'large_result,context_read,context_find',
                   '--extension', str(fixture), '--extension', str(ROOT/'dataelf/context/runtime.ts'),
                   '--model', 'fixture/local', '--thinking', 'off', 'Read the synthetic tool result.']
        result = subprocess.run(command, env=env, cwd=workspace, capture_output=True, text=True, timeout=120)
        (tmp_path/'provider-requests.json').write_text(json.dumps(requests, ensure_ascii=False))
        assert result.returncode == 0, result.stderr
        assert not errors, errors
        if foreign:
            assert counter.read_text().splitlines() == ['false']
            assert business_snapshot(business) == initial
            records = [json.loads(line) for line in (tmp_path/'context_offload.jsonl').read_text().splitlines()]
            assert any(row['event']=='initialization_failed' and 'CONTEXT_PATH_CONFLICT' in str(row)
                       for row in records)
            return
        assert checking_fallback and counter.read_text().splitlines() == ['false', 'true']
        events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
        ended = [event for event in events if event['type'] == 'tool_execution_end' and event['toolName'] == 'large_result']
        assert len(ended) == 2
        assert all(not event['isError'] and event['result']['details'] == details for event in ended)

        diagnostics = [json.loads(line) for line in (tmp_path/'context_offload.jsonl').read_text().splitlines()]
        assert any(event.get('code') or event.get('error_type') for event in diagnostics if 'failed' in event['event'])
        with sqlite3.connect((workspace/'.dataelf-context/index.sqlite').as_uri() + '?mode=ro', uri=True) as db:
            assert db.execute('SELECT count(*) FROM events').fetchone()[0] == 1
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
