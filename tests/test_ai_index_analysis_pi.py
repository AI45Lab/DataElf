import os
"""Actual installed Pi + native calls + strict submission + isolated reviewer."""
import json
import hashlib
import pytest
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from dataelf.config import DataElfConfig
from dataelf.discovery.contracts import DiscoveryJob,DiscoveryContext,DomainManifest
from dataelf.discovery.analysis_review.coordinator import run_analysis
from test_ai_index_analysis_review import setup,approve

ROOT=Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('workflow_policy,with_graph',[('ai_index_cli_skill_review_v1',False),('cli_skill_review_v1',True)])
def test_actual_pi_repairs_format_then_semantics_and_reviews_exact_snapshot(tmp_path,workflow_policy,monkeypatch,with_graph):
    for key in list(os.environ):
        if key.lower().endswith('_proxy'):monkeypatch.delenv(key,raising=False)
    workspace=tmp_path/'workspace';base,spec,contract=setup(workspace)
    spec=spec.model_copy(update={'workflow_policy':workflow_policy})
    (workspace/'prompts/start.md').write_text('Compute the change from the frozen original source. Preserve complete Insight and evidence.')
    original=json.loads((workspace/'insights/candidate_signals.json').read_text())
    item=json.loads((workspace/'insights/insight_candidates.json').read_text())['insight_candidates'][0]
    (workspace/'insights/insight_candidates.json').write_text(json.dumps({'insight_candidates':[{**item,'thesis':'100 to 120 means an increase of 25%.'}]}))
    graph_context={}
    if with_graph:
        from dataelf.ontology.graph import GraphService
        from tests.test_ai_index_dynamic_sources import register,query_contract
        from dataelf.domains.ai_index.evidence import EvidenceCatalog
        service=GraphService(workspace/'ontology/graphs',workspace)
        candidate=service.workspace('create',graph_id='native-analysis',review_policy='required')
        row=register(workspace)
        service.materialize(candidate,query_contract(row),EvidenceCatalog(workspace).sources())
        service.review(candidate,service.binding(service.state(candidate)),{'verdict':'approve','summary':'Checked source value','issues':[]})
        graph=service.commit(candidate,expected_base=None,idempotency_key='published')
        assert graph.status=='completed'
        graph_context={'graph_ref':graph.graph_ref.model_dump(mode='json',exclude_none=True),'graph_root':str(workspace/'ontology/graphs')}
    requests=[];role_steps={};actors=[];probes={};hidden='PRIVATE-MID-931a'
    def probe(role,request):
        p=probes.setdefault(role,{'started':False,'pages':[],'done':False})
        if p['done']:
            return None
        hidden_upstream = 'FULL-VERIFY-SECOND-77fe'
        code="print('x'*6500 + 'PRIVATE-'+'MID-931a' + 'y'*6500)"
        if not p['started']:
            p['started']=True
            if role=='reviewer':
                code = "print('x'*10000 + 'PRIVATE-'+'MID-931a' + 'y'*10000 + 'FULL-VERIFY-'+'SECOND-77fe' + 'z'*3000)"
                return 'analysis_verify', {'code':code}
            return 'bash', {'command':"python -c \""+code+"\""}
        value=next(m for m in reversed(request['messages']) if m['role']=='tool')['content']
        text=value if isinstance(value,str) else '\n'.join(b['text'] for b in value if b.get('type')=='text')
        if 'envelope' not in p:
            assert hidden not in text
            envelope=p['envelope']=json.loads(text.splitlines()[0])
            assert envelope['context_offload']=='text-v2' and envelope['saved_return_complete'] is True
            if role == 'reviewer':
                assert hidden_upstream not in text
                assert envelope['original_complete'] is False
                summary = envelope['summary']
                assert summary['truncated'] is True and summary['exit_code'] == 0
                assert summary['full_result'] == 'execution.json' and summary['evidence_path']
                assert summary['read_path'].startswith('scratch/') and summary['read_path'].endswith('/execution.json')
                assert envelope['original_tool_next_request'] == {
                    'tool': 'analysis_read', 'arguments': {'path': summary['read_path'], 'offset': 0}}
            else:
                assert 'original_complete' not in envelope  # plain Bash text
            return 'context_read', envelope['next_request']['arguments']
        page=json.loads(text)
        if 'execution_pages' in p:
            assert page['path'] == p['envelope']['summary']['read_path']
            assert page['pagination_unit'] == 'unicode_characters'
            p['execution_pages'].append(page['text'])
            if page['truncated']:
                follow = page['next_request']
                assert follow['tool'] == 'analysis_read'
                return follow['tool'], follow['arguments']
            assert page['next_request'] is None and len(p['execution_pages']) > 1
            execution = json.loads(''.join(p['execution_pages']))
            assert execution['stdout'][10000:].startswith(hidden)
            assert execution['stdout'][20000 + len(hidden):].startswith(hidden_upstream)
            assert execution['exit_code'] == 0
            p['done'] = True
            return None
        assert page['ref']==p['envelope']['ref']
        p['pages'].append(page['text'])
        if page['next_request']:
            return 'context_read',page['next_request']['arguments']
        restored=''.join(p['pages'])
        assert hidden in restored and hashlib.sha256(restored.encode()).hexdigest()==p['envelope']['content_hash']
        assert page['eof'] is True
        if role == 'reviewer':
            initial = json.loads(restored)
            assert len(initial['stdout']) == 16000 and hidden_upstream not in restored
            assert page['original_complete'] is False
            follow = page['original_tool_next_request']
            assert follow == initial['next_request'] == p['envelope']['original_tool_next_request']
            p['execution_pages'] = []
            return follow['tool'], follow['arguments']
        p['done']=True
        return None
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_):pass
        def do_POST(self):
            request=json.loads(self.rfile.read(int(self.headers['Content-Length'])));requests.append(request)
            dirs=sorted((workspace/'reviews/analysis/sessions').glob('*'))
            directory=dirs[-1];task=json.loads((directory/'context.json').read_text());role=task['role'];sid=directory.name
            action=probe(role,request)
            initial_inspection=False
            if action:
                tool,args=action
            else:
                role_steps[sid]=role_steps.get(sid,0)+1;step=role_steps[sid];actors.append(role)
                assert request.get('tool_choice')=='auto'
                initial_inspection=with_graph and role=='analyst' and not task.get('previous_review') and step==1
                if with_graph and role=='analyst' and not task.get('previous_review') and step>1:step-=1
                if initial_inspection:tool='analysis_inspect';args={'resource':'contract'}
                elif role=='analyst' and not task.get('previous_review'):
                    if step==1:tool='write';args={'path':'analysis/cwd_probe.md','content':'first'}
                    elif step==2:tool='read';args={'path':'analysis/cwd_probe.md'}
                    elif step==3:tool='edit';args={'path':'analysis/cwd_probe.md','oldText':'first','newText':'second'}
                    elif step==4:tool='bash';args={'command':"python -c \"from pathlib import Path; assert str(Path.cwd()) == " + repr(str(workspace)) + "; assert Path('analysis/cwd_probe.md').read_text() == 'second'; print('cwd-probe-ok')\""}
                    elif step==5:tool='write';args={'path':'insights/candidate_signals.json','content':'{"signals":[]}'}
                    elif step==6:tool='analysis_submit';args={'idempotency_key':'wrong-root'}
                    elif step==7:tool='write';args={'path':'insights/candidate_signals.json','content':json.dumps(original)}
                    else:tool='analysis_submit';args={'idempotency_key':'first'}
                elif role=='analyst':
                    if step==1:tool='dataelf_submit_output';args={'artifact_id':'insight_candidates','data':{'insight_candidates':[item]}}
                    else:tool='analysis_submit';args={'idempotency_key':'repaired'}
                elif step==1:
                    if workflow_policy=='legacy':assert all(t['function']['name'].startswith('analysis_') for t in request['tools'])
                    else:
                        assert all(t['function']['name'].startswith(('analysis_','ai_index_','review_')) or t['function']['name'] in {'context_read','context_find'} or (with_graph and t['function']['name'] in {'graph_query','graph_explore'}) for t in request['tools'])
                        assert '数据源 Skill' in request['messages'][0]['content']
                        assert 'ai-index-search' in request['messages'][0]['content']
                    tool='analysis_verify';args={'code':"import json\nx=json.loads((SNAPSHOT/'raw/values.json').read_text());print((x['after']-x['before'])/x['before'])"}
                else:
                    submission=task['submission'];tool='analysis_review_submit';args=approve(submission)
                    if not task.get('previous_review'):
                        args.update(verdict='revise',issues=[{'issue_id':'denominator','blocking':True,'severity':'high','category':'computation',
                            **({'nature':'confirmed_error'} if workflow_policy!='legacy' else {}),
                            'location':'insights/insight_candidates.json#/insight_candidates/0/thesis','message':'25% uses the wrong denominator',
                            'evidence':['raw/values.json','analysis_verify stdout=0.2'],'impact':'The principal numerical claim is wrong',
                            'required_change':'Recompute the increase with the stated baseline and correct the thesis',
                            'acceptance_criteria':'(120-100)/100=0.2, and the report consistently states 20%'}])
                        args['issues'].append({'issue_id':'optional-wording','blocking':False,'severity':'low','category':'clarity',
                            'nature':'suggestion','location':'insights/final_brief.md','message':'Optional clarification of sample scope',
                            'evidence':['insights/final_brief.md'],'impact':'Readability only',
                            'required_change':'Clarify the sample if useful','acceptance_criteria':'Sample scope remains explicit'})
                    else:
                        args['issue_updates']=[{'issue_id':'denominator','status':'resolved','evidence':['analysis_verify stdout=0.2','insights/insight_candidates.json'],'explanation':'Thesis now agrees with independent computation'},
                            {'issue_id':'optional-wording','status':'withdrawn','evidence':['insights/final_brief.md'],'explanation':'Existing sample wording already makes the scope explicit'}]
            call={'index':0,'id':f'c{len(requests)}','type':'function','function':{'name':tool,'arguments':json.dumps(args)}}
            calls=[call]
            if initial_inspection:
                calls += [{'index':1,'id':call['id']+'status','type':'function','function':{'name':'analysis_inspect','arguments':'{"resource":"status"}'}},
                          {'index':2,'id':call['id']+'sources','type':'function','function':{'name':'ai_index_sources','arguments':'{"limit":100}'}}]
            chunks=[{'choices':[{'index':0,'delta':{'role':'assistant','reasoning_content':'Check evidence before acting.'},'finish_reason':None}]},
                    {'choices':[{'index':0,'delta':{'content':'Proceed with the recorded operation.'},'finish_reason':None}]},
                    {'choices':[{'index':0,'delta':{'tool_calls':calls},'finish_reason':None}]},
                    {'choices':[{'index':0,'delta':{},'finish_reason':'stop'}],'usage':{'prompt_tokens':1,'completion_tokens':1,'total_tokens':2}}]
            body=(''.join('data: '+json.dumps(c)+'\n\n' for c in chunks)+'data: [DONE]\n\n').encode()
            self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    agent=tmp_path/'agent';agent.mkdir();(tmp_path/'npm').symlink_to(ROOT/'.pi/npm',target_is_directory=True)
    (agent/'settings.json').write_text(json.dumps({'retry':{'enabled':False},'compaction':{'enabled':False}}))
    (agent/'models.json').write_text(json.dumps({'providers':{'controlled':{'baseUrl':f'http://127.0.0.1:{server.server_port}/v1','apiKey':'test-key','api':'openai-completions',
        'models':[{'id':'fixture','name':'Fixture','reasoning':False,'input':['text'],'cost':{'input':0,'output':0,'cacheRead':0,'cacheWrite':0},'contextWindow':128000,'maxTokens':16384}]}}}))
    runtime=tmp_path/'runtime';runtime.mkdir()
    cfg=DataElfConfig(explorer={'pi':{'binary':str(ROOT/'node_modules/.bin/pi'),'cwd':str(runtime),'model':'controlled/fixture','extra_args':'--offline --thinking off','log_mode':'quiet'}})
    ctx=DiscoveryContext(workspace_path=str(workspace),spec=spec,manifest=DomainManifest(domain='ai_index',version='1',display_name='AI',plugin='test'),
        domain_context=graph_context,prompt_path=str(workspace/'prompts/start.md'),env={'PI_CODING_AGENT_DIR':str(agent)})
    # Single-file submission tool uses the exact declared contract too.
    (workspace/'prompts/output_contract.json').write_text(json.dumps({'contract':contract.model_dump(mode='json'),'protected_paths':[]}))
    from dataelf.discovery.output_submission import submission_schema
    from dataelf.ontology.wire_schema import provider_schema
    (workspace/'prompts/output_tool_schema.json').write_text(json.dumps(provider_schema(submission_schema(contract))))
    try:
        result,review=run_analysis(DiscoveryJob(job_id='native',spec=spec,workspace_path=str(workspace)),ctx,contract,cfg)
        assert result.status=='completed',result
        assert review.status=='pass'
        assert (workspace/'analysis/cwd_probe.md').read_text()=='second'
        assert not (runtime/'analysis').exists()
        commands=list((workspace/'logs').glob('*_command.json'))
        assert commands
        assert all(json.loads(p.read_text())['cwd']==str(workspace) for p in commands)
        assert all(json.loads(p.read_text())['runtime_cwd']==str(runtime) for p in commands)
        assert any('cwd-probe-ok' in p.read_text() for p in (workspace/'logs').glob('*_events.jsonl'))
        assert len(json.loads((workspace/'reviews/analysis/history.json').read_text()))==2
        assert json.loads((workspace/'insights/insight_candidates.json').read_text())['insight_candidates'][0]==item
        assert actors==['analyst']*(9 if with_graph else 8)+['reviewer']*2+['analyst']*2+['reviewer']*2
        assert any(t['function']['name']=='graph_query' for r in requests for t in r['tools'])==with_graph
        assert not list((workspace/'reviews/analysis/sessions').glob('*/analysis_transport.json'))
        scratch=workspace/'reviews/analysis/collaboration/scratch' if workflow_policy!='legacy' else workspace/'reviews/analysis/sessions'
        paths=list(scratch.glob('*/*/execution.json')) if workflow_policy!='legacy' else list(scratch.glob('*/scratch/*/execution.json'))
        checks=[json.loads(p.read_text()) for p in paths]
        assert len(checks)==3 and all(row['exit_code']==0 for row in checks)
        assert sum(row['stdout'].strip()=='0.2' for row in checks)==2
        assert all(probes[r]['done'] for r in ('analyst','reviewer'))
        (tmp_path/'provider-requests.json').write_text(json.dumps(requests,ensure_ascii=False))
        if workflow_policy!='legacy':
            captures=list((workspace/'reviews/analysis/sessions').glob('*/effective_requests/*.json'))
            assert captures
            assert all(json.loads(p.read_text())['policy']==workflow_policy for p in captures)
    finally:server.shutdown();server.server_close();thread.join(2)
