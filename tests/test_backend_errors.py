"""No models: controlled subprocess exit, input errors and adapter selection."""
import os,subprocess,sys,json
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]

def test_subprocess_failures_and_diagnostics(tmp_path):
    env={k:v for k,v in os.environ.items() if not k.lower().endswith('_proxy')}
    env.update(TEST_PYTHON=sys.executable,PYTHONPATH=str(ROOT))
    result=subprocess.run(['node','--experimental-strip-types',str(ROOT/'tests/fixtures/backend_errors.ts'),str(tmp_path)],cwd=tmp_path,env=env,text=True,capture_output=True,timeout=45)
    (tmp_path/'stdout.log').write_text(result.stdout);(tmp_path/'stderr.log').write_text(result.stderr)
    assert result.returncode==0,result.stderr
    assert json.loads((tmp_path/'results.json').read_text())['passed']


import pytest
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from threading import Thread

@pytest.mark.parametrize('mode',['empty','invalid','signal','offload','business','business_warning','stderr_warning'])
def test_actual_pi_backend_failure_is_a_tool_error_or_safe_offload_fallback(tmp_path,mode):
    """Run actual production extensions and inspect the localhost provider's next request."""
    work=tmp_path/'workspace';work.mkdir();task=tmp_path/'context.json'
    from dataelf.discovery.domain_services import bind
    bind(work,'ai_index')
    task.write_text(json.dumps({'domain':'ai_index','workspace':str(work),'role':'analyst','workflow_policy':'cli_skill_review_v1'}))
    (tmp_path/'system.md').write_text('Use the one synthetic tool, then report its result. Never retry.')
    (tmp_path/'tools.json').write_text(json.dumps({'analysis_submit':{'schema':{'type':'object','properties':{}},'description':'Synthetic transport acceptance.'}}))
    counter=tmp_path/'backend-calls.txt';backend=tmp_path/'fake-python'
    backend.write_text(f'#!{sys.executable}\n'+'''import sys,os,json,signal,subprocess
from pathlib import Path
payload=json.load(sys.stdin)
mode=os.environ['FAKE_MODE']
if mode=='offload' and payload.get('op')!='offload':
    result=subprocess.run([sys.executable,*sys.argv[1:]],input=json.dumps(payload).encode())
    raise SystemExit(result.returncode)
with open(os.environ['BACKEND_COUNTER'],'a') as handle:handle.write('executed\\n')
if mode=='signal':
    print(json.dumps({'submitted':True,'control_event':{'schema_version':'dataelf.tool-control.v1','kind':'delivery_submitted','binding':'must-not-handoff'}}),flush=True)
    os.kill(os.getpid(),signal.SIGTERM)
if mode in ('business','business_warning','stderr_warning'):
    if mode!='business':
        print('DeprecationWarning: synthetic notice',file=sys.stderr)
    print(json.dumps({'error_type':'ValueError','error':'missing required artifact'}),
          file=sys.stderr if mode=='stderr_warning' else sys.stdout)
    raise SystemExit(1)
if mode in ('invalid','offload'):
    sys.stderr.write('Bearer synthetic-test-secret https://u:p@example.invalid failure')
    print('private non-json output')
''');backend.chmod(0o700)
    extensions=[ROOT/'dataelf/discovery/runtime/analysis.ts']
    if mode=='offload':
        fixture=tmp_path/'large.ts'
        fixture.write_text("import {appendFileSync} from 'node:fs';export default function(pi:any){pi.registerTool({name:'large_result',label:'large',description:'One synthetic result',parameters:{type:'object',properties:{}},execute:async()=>{appendFileSync("+json.dumps(str(tmp_path/'tool-calls.txt'))+",'executed\\n');return {content:[{type:'text',text:'HEAD'+'x'.repeat(20000)+'TAIL'}],details:{binding:'exact-v1'}};}});}")
        extensions=[fixture,ROOT/'dataelf/context/runtime.ts']
    requests=[];errors=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            try:
                body=json.loads(self.rfile.read(int(self.headers['Content-Length'])));requests.append(body)
                assert len(requests)<=2,'no retry allowed in this fixture'
                delta={'role':'assistant','content':'Backend failure received; no submission or publication.'}
                if len(requests)==1:
                    delta={'role':'assistant','tool_calls':[{'index':0,'id':'only-call','type':'function','function':{'name':'large_result' if mode=='offload' else 'analysis_submit','arguments':'{}'}}]}
                chunks=[{'choices':[{'index':0,'delta':delta,'finish_reason':None}]},{'choices':[{'index':0,'delta':{},'finish_reason':'tool_calls' if len(requests)==1 else 'stop'}]}]
                raw=(''.join('data: '+json.dumps(c)+'\n\n' for c in chunks)+'data: [DONE]\n\n').encode()
                self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
            except BaseException as error:errors.append(repr(error));self.send_error(500)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    agent=tmp_path/'agent';agent.mkdir()
    (agent/'settings.json').write_text(json.dumps({'retry':{'enabled':False},'compaction':{'enabled':False}}))
    (agent/'models.json').write_text(json.dumps({'providers':{'fixture':{'baseUrl':f'http://127.0.0.1:{server.server_port}/v1','apiKey':'synthetic-test-secret','api':'openai-completions','models':[{'id':'local','name':'local','contextWindow':128000,'maxTokens':4096,'reasoning':False,'input':['text'],'cost':{'input':0,'output':0,'cacheRead':0,'cacheWrite':0}}]}}}))
    env={k:v for k,v in os.environ.items() if not k.lower().endswith('_proxy')}
    env.update(PI_CODING_AGENT_DIR=str(agent),DATAELF_ANALYSIS_CONTEXT=str(task),DATAELF_PYTHON=str(backend),PYTHONPATH=str(ROOT),
               DATAELF_CONTEXT_OFFLOAD='1',DATAELF_REVIEWED_WORKFLOW='1',DATAELF_WORKFLOW_PROFILE='research',DATAELF_DOMAIN='ai_index',DATAELF_CONTEXT_OPTIONS='{"enabled":true}',
               FAKE_MODE=mode,BACKEND_COUNTER=str(counter),TEST_API_KEY='synthetic-test-secret',TMPDIR=str(tmp_path))
    command=[str(ROOT/'node_modules/.bin/pi'),'--mode','json','--no-session','--approve','--no-extensions','--no-skills','--thinking','off',
             '--model','fixture/local','--tools','large_result,context_read,context_find' if mode=='offload' else 'analysis_submit']
    for extension in extensions:command+=['--extension',str(extension)]
    command+=['Run the synthetic tool exactly once.']
    try:
        result=subprocess.run(command,env=env,cwd=work,capture_output=True,text=True,timeout=45)
        (tmp_path/'stdout.log').write_text(result.stdout);(tmp_path/'stderr.log').write_text(result.stderr)
        (tmp_path/'requests.json').write_text(json.dumps(requests,ensure_ascii=False))
        assert result.returncode==0,result.stderr
        assert not errors,errors
        assert len(requests)==2,(result.stderr,result.stdout[-1000:])
        assert counter.read_text().splitlines()==['executed']
        tool=next(m for m in requests[1]['messages'] if m['role']=='tool')
        text=tool['content'] if isinstance(tool['content'],str) else '\n'.join(b.get('text','') for b in tool['content'])
        events=[json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
        ended=[event for event in events if event.get('type')=='tool_execution_end']
        assert len(ended)==1
        if mode=='offload':
            assert text=='HEAD'+'x'*20000+'TAIL'
            assert not ended[0]['isError'] and ended[0]['result']['details']['binding']=='exact-v1'
            assert (tmp_path/'tool-calls.txt').read_text().splitlines()==['executed']
            from dataelf.context.store import ArchiveStore
            store=ArchiveStore(work,'analysis_author')
            assert store.find()['items']==[];store.close()
            diagnostics=(tmp_path/'context_offload.jsonl').read_text()
            assert 'synthetic-test-secret' not in diagnostics and 'private non-json output' not in diagnostics
            rows=[json.loads(line) for line in diagnostics.splitlines()]
            failed=next(r for r in rows if r['event']=='backend_failed')
            assert failed['operation']=='offload' and failed['exit_code']==0
            assert failed['stdout_bytes']>0 and failed['stderr_bytes']>0
        elif mode in ('business','business_warning','stderr_warning'):
            assert ended[0]['isError']
            detail=json.loads(text)
            assert detail['error_type']=='ValueError' and detail['error']=='missing required artifact'
            assert detail['backend_transport']['exit_code']==1 and 'code' not in detail
        else:
            assert ended[0]['isError']
            assert {'empty':'BACKEND_EMPTY_RESPONSE','invalid':'BACKEND_INVALID_JSON','signal':'BACKEND_SIGNALLED'}[mode] in text
        for name in ('analysis_submission.json','analysis_review.json','handoff.json'):
            assert not (tmp_path/name).exists()
        assert not list(work.rglob('head.json'))
    finally:server.shutdown();server.server_close();thread.join(2)
