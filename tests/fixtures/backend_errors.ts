import assert from 'node:assert/strict';
import {EventEmitter,getEventListeners} from 'node:events';
import {PassThrough} from 'node:stream';
import {spawn} from 'node:child_process';
import {writeFileSync,readFileSync,mkdirSync} from 'node:fs';
import {join} from 'node:path';
import {runJsonBackend} from '../../dataelf/ontology/runtime/backend.ts';
import {installDelivery} from '../../dataelf/ontology/runtime/delivery.ts';
import {callContextBackend} from '../../dataelf/context/runtime.ts';
import graph from '../../dataelf/ontology/runtime/graph.ts';
import ontology from '../../dataelf/ontology/runtime/ontology.ts';
import analysis from '../../dataelf/discovery/runtime/analysis.ts';
const folder=process.argv[2];mkdirSync(folder,{recursive:true});const results:any[]=[];
const python=process.env.TEST_PYTHON!;
async function rejects(code:string,promise:Promise<any>){
 await assert.rejects(promise,(error:any)=>{assert.equal(JSON.parse(error.message).code,code);return true;});results.push(code);
}
const expected={zero:0,flag:false,control_event:{kind:'test',binding:'exact-v1'}};
assert.deepEqual(await runJsonBackend(python,['-c','import json;print('+JSON.stringify(JSON.stringify(expected))+')'],{}),expected);
await rejects('BACKEND_EMPTY_RESPONSE',runJsonBackend(python,['-c','pass'],{}));
await rejects('BACKEND_INVALID_JSON',runJsonBackend(python,['-c',"print('invalid')"],{}));
await rejects('BACKEND_INVALID_RESPONSE',runJsonBackend(python,['-c',"print('null')"],{}));
for(const [stream,business] of [
 ['stderr',{code:'GRAPH_ARGUMENT_INVALID',target:'graph',issues:[{path:'/graph',message:'invalid'}]}],
 ['stdout',{error_type:'ValueError',error:'missing file'}],
 ['stdout',{code:'ONTOLOGY_OUTPUT_TRUNCATED',target:'control',issues:[{recoverable:true}],backend_transport:{original:true}}],
] as const){
 const wire=JSON.stringify(business);
 const script='import sys; sys.'+stream+'.write(sys.argv[1]); sys.exit(7)';
 await assert.rejects(runJsonBackend(python,['-c',script,wire],{}),(error:any)=>{
  const detail={exit_code:7,signal:null,stdout_bytes:stream==='stdout'?Buffer.byteLength(wire):0,stderr_bytes:stream==='stderr'?Buffer.byteLength(wire):0};
  assert.deepEqual(JSON.parse(error.message),{backend_transport:detail,...business});return true;
 });
}
results.push('business_error_preserved');
// All asynchronous delivery timers must pass the control exception to the same
// failure handler as the main Pi hooks, including its recoverable issues.
for(const where of ['first_artifact_feedback','status','closing_interrupt']){
 const hooks=new Map();
 const failure=new Error(JSON.stringify({code:'TEST_CONTROL',target:'control',issues:[{recoverable:true}]}));
 let rejectTimeout:ReturnType<typeof setTimeout>;
 const stopped=new Promise<void>((resolve,reject)=>{
  rejectTimeout=setTimeout(()=>reject(Error('Delivery failed to stop at '+where)),2000);
  const modeler=where==='first_artifact_feedback';
  const backend=async(name:string,args:any)=>{
   if(args.event===where || (where==='status' && name==='ontology_inspect'))throw failure;
   if(name==='ontology_inspect')return {artifacts:{},budget:{phase:'closing'}};
   return {budget:{internal_interrupt_available:!modeler,effective_seconds_remaining:1}};
  };
  const delivery=installDelivery({on:(event:string,hook:any)=>hooks.set(event,hook),sendMessage:()=>{}},
   {role:modeler?'modeler':'reviewer',delivery:{enabled:true,first_artifact_notice_seconds:0,closing_reserve_seconds:1,stream_grace_seconds:0}},
   folder,backend,()=>false,(error)=>{delivery.clear();try{assert.equal(error,failure);resolve();}catch(e){reject(e);}});
  hooks.get('message_start')({message:{role:'assistant'}});
  hooks.get('session_start')({},{}).catch(reject);
 });
 try{await stopped;}finally{clearTimeout(rejectTimeout!);}
}
for(const text of ['ordinary failure','[{"code":"NOT_AN_ENVELOPE"}]','null','0','"text"']){
 await rejects('BACKEND_EXIT_FAILED',runJsonBackend(python,['-c','import sys; print(sys.argv[1]); sys.exit(7)',text],{}));
}
await rejects('BACKEND_SIGNALLED',runJsonBackend(python,['-c',"import os,signal;print('{\"submitted\":true}',flush=True);os.kill(os.getpid(),signal.SIGTERM)"],{}));
await rejects('BACKEND_START_FAILED',runJsonBackend(join(folder,'missing-python'),[],{}));
await rejects('BACKEND_START_FAILED',runJsonBackend(undefined as any,[],{}));
const pre=new AbortController();pre.abort();let starts=0;
await rejects('BACKEND_CANCELLED',runJsonBackend(python,[],{},pre.signal,(()=>{starts++;throw Error('must not spawn');}) as any));assert.equal(starts,0);
// Real EPIPE with an explicit stdout handshake after fd 0 closes; no sleep/race lottery.
let pid:number|undefined;
const gated:any=(...args:any[])=>{
 const child=(spawn as any)(...args);pid=child.pid;const end=child.stdin.end.bind(child.stdin);let pending:any[]|undefined;
 child.stdin.end=(...values:any[])=>{pending=values;return child.stdin;};
 child.stdout.once('data',()=>{assert(pending);end(...pending!);});return child;
};
await rejects('BACKEND_INPUT_FAILED',runJsonBackend(python,['-c',"import os,signal;os.close(0);print('closed',flush=True);signal.pause()"],{text:'x'.repeat(2*1024*1024)},undefined,gated));
assert.throws(()=>process.kill(pid!,0));
// Cancel after valid output, before close. It must never become a success receipt.
const controller=new AbortController();
const cancelling:any=(...args:any[])=>{const child=(spawn as any)(...args);pid=child.pid;child.stdout.once('data',()=>controller.abort());return child;};
await rejects('BACKEND_CANCELLED',runJsonBackend(python,['-c',"import signal;print('{\"submitted\":true}',flush=True);signal.pause()"],{},controller.signal,cancelling));assert.throws(()=>process.kill(pid!,0));assert.equal(getEventListeners(controller.signal,'abort').length,0);
// Deterministic ordering of multiple error events with a single close/settlement.
const child:any=new EventEmitter();child.stdin=new PassThrough();child.stdout=new PassThrough();child.stderr=new PassThrough();child.kill=()=>true;
let settlements=0;
const raced=runJsonBackend('fake',[],{},undefined,(()=>child) as any).then(()=>{settlements++;throw Error('unexpected success');},error=>{settlements++;return error;});
child.emit('error',Object.assign(Error('spawn failed'),{code:'EACCES'}));
child.stdin.emit('error',Object.assign(Error('broken pipe'),{code:'EPIPE'}));
child.stdout.write('{"submitted":true}');child.emit('close',null,'SIGTERM');child.emit('close',0,null);
assert.equal(JSON.parse((await raced).message).code,'BACKEND_START_FAILED');assert.equal(settlements,1);
assert.equal(child.listenerCount('error'),0);assert.equal(child.stdin.listenerCount('error'),0);results.push('races_cleaned');
await rejects('BACKEND_EXIT_FAILED',runJsonBackend('fake',[],{},undefined,(()=>{
 const c:any=new EventEmitter();c.stdin=new PassThrough();c.stdout=new PassThrough();c.stderr=new PassThrough();c.kill=()=>true;
 queueMicrotask(()=>{c.stdout.write('{}');c.emit('close',null,null);});return c;
}) as any));
// Cancel races with close: even a resolved JSON response must not be delivered afterward.
const lateCancel=new AbortController();
await rejects('BACKEND_CANCELLED',runJsonBackend('fake',[],{},lateCancel.signal,(()=>{
 const c:any=new EventEmitter();c.stdin=new PassThrough();c.stdout=new PassThrough();c.stderr=new PassThrough();c.kill=()=>true;
 queueMicrotask(()=>{c.stdout.write('{}');c.emit('close',0,null);lateCancel.abort();});return c;
}) as any));
assert.equal(getEventListeners(lateCancel.signal,'abort').length,0);
// Sync offload diagnostics: no raw stdout/arguments/credentials, lengths retained.
process.env.TEST_API_KEY='synthetic-private-credential';const records:any[]=[];
for(const [code,result] of [
 ['CONTEXT_BRIDGE_EMPTY_RESPONSE',{status:0,stdout:Buffer.alloc(0)}],
 ['CONTEXT_BRIDGE_INVALID_RESPONSE',{status:0,stdout:Buffer.from('DO_NOT_LOG_OUTPUT')}],
 ['CONTEXT_BRIDGE_EXIT_FAILED',{status:5,stdout:Buffer.from('{"error":{"code":"EXAMPLE","message":"safe"}}')}],
 ['CONTEXT_BRIDGE_SIGNALLED',{status:null,signal:'SIGTERM',stdout:Buffer.from('{"ref":"bad"}')}],
 ['CONTEXT_BRIDGE_START_FAILED',{status:null,error:{name:'Error',code:'ENOENT'}}],
 ['CONTEXT_BRIDGE_INPUT_FAILED',{status:null,error:{name:'Error',code:'EPIPE'}}],
 ['CONTEXT_BRIDGE_PROCESS_FAILED',{status:null,error:{name:'Error',code:'ENOBUFS'}}],
 ['CONTEXT_BRIDGE_EXIT_FAILED',{status:null,stdout:Buffer.from('{}')}],
] as any){
 assert.throws(()=>callContextBackend('context','offload',{secret:'DO_NOT_LOG_INPUT'},(event,data)=>records.push({event,...data}),()=>({...result,stderr:Buffer.from('Bearer synthetic-private-credential https://user:pass@example.invalid '+ 'x'.repeat(900))})),(error:any)=>{const d=JSON.parse(error.message);assert.equal(d.code,code);assert.equal(d.operation,'offload');return true;});
}
assert.equal(records.length,8);assert(!JSON.stringify(records).includes('DO_NOT_LOG'));assert(!JSON.stringify(records).includes('synthetic-private-credential'));assert(!JSON.stringify(records).includes('user:pass'));assert(records.every(r=>r.stderr_summary.length<=600 && r.stderr_bytes>900));
assert.deepEqual(callContextBackend('context','probe',{},()=>{},()=>({status:0,stdout:Buffer.from(JSON.stringify(expected))})),expected);
const forwarded:any[]=[];
const diagnostic={event:'context_read',call_id:'test-call',payload:[{note:'Bearer synthetic-private-credential',items:2}],
 ok:true,ref:'ref-value',returned_bytes:23,elapsed_ms:0,error:null};
callContextBackend('context','probe',{},(event,data)=>forwarded.push({event,...data}),()=>({
 status:0,stdout:'{}',stderr:['ordinary sensitive-warning','CONTEXT_DIAGNOSTIC {','CONTEXT_DIAGNOSTIC []',
 'CONTEXT_DIAGNOSTIC {"event":" "}','CONTEXT_DIAGNOSTIC '+JSON.stringify(diagnostic)].join('\n')}));
assert.deepEqual(forwarded,[{...diagnostic,payload:[{note:'Bearer [redacted]',items:2}]}]);
// Actual three adapters select the safe transport only for the new policy.
const task=join(folder,'context.json');process.env.DATAELF_PYTHON=join(folder,'fake-python');
writeFileSync(process.env.DATAELF_PYTHON,`#!${python}\nimport os,sys,json\nif os.environ['FAKE_MODE']=='empty': sys.exit(0)\nprint(json.dumps({'zero':0,'binding':'v1'}))\n`,{mode:0o700});
process.env.DATAELF_ONTOLOGY_CONTEXT=task;process.env.DATAELF_GRAPH_CONTEXT=task;process.env.DATAELF_ANALYSIS_CONTEXT=task;
process.env.DATAELF_DOMAIN='ai_index';process.env.DATAELF_WORKFLOW_PROFILE='research';
for(const policy of ['cli_skill_review_v1','legacy']){
 process.env.DATAELF_REVIEWED_WORKFLOW = policy === 'legacy' ? '0' : '1';
 writeFileSync(task,JSON.stringify({role:'modeler',workflow_policy:policy,request:{workflow_policy:policy},control_limits:{},delivery:{enabled:false}}));
 const schema={type:'object',properties:{}};
 for(const [name,value] of Object.entries({'tool_schema.json':schema,'tool_schemas.json':{ontology_execute:schema},'graph_tool_schemas.json':{graph_query:schema},'tool_descriptions.json':{},'tools.json':{analysis_inspect:{schema,description:'test'}}}))writeFileSync(join(folder,name),JSON.stringify(value));
 writeFileSync(join(folder,'authoring.md'),'synthetic');writeFileSync(join(folder,'system.md'),'synthetic');
 for(const [install,name] of [[graph,'graph_query'],[ontology,'ontology_execute'],[analysis,'analysis_inspect']] as any){
  const tools=new Map();install({registerTool:(t:any)=>tools.set(t.name,t),on:()=>{}});
  if(policy==='legacy' && install===analysis){assert(!tools.has(name));continue;}
  assert(tools.has(name),policy+' '+name);
  if(policy!=='legacy'){process.env.FAKE_MODE='empty';await rejects('BACKEND_EMPTY_RESPONSE',tools.get(name).execute('id',{},new AbortController().signal));}
  process.env.FAKE_MODE='valid';const result=await tools.get(name).execute('id',{},new AbortController().signal);assert.deepEqual(JSON.parse(result.content[0].text),{zero:0,binding:'v1'});assert.deepEqual(result.details,name==='ontology_execute'?{}:{zero:0,binding:'v1'});
 }
}
const rejected={code:'CONTEXT_INVALID_OFFSET',classification:'request_rejected',call_id:'bad-offset'};
const correlated:any[]=[];
const fallbackLine='CONTEXT_DIAGNOSTIC '+JSON.stringify({...diagnostic,call_id:'bad-offset'});
assert.throws(()=>callContextBackend(task,'context_read',{},(event,data)=>correlated.push({event,...data}),
 ()=>({status:1,stdout:JSON.stringify({error:rejected}),stderr:fallbackLine}),'bad-offset'),
 (error:any)=>JSON.parse(error.message).code===rejected.code);
assert.equal(correlated.length,1);assert.equal(correlated[0].event,'request_rejected');
assert.equal(correlated[0].call_id,'bad-offset');
const failedEvents:string[]=[];
assert.throws(()=>callContextBackend(task,'probe',{},event=>failedEvents.push(event),
 ()=>({status:0,stdout:'null',stderr:fallbackLine})));
assert.deepEqual(failedEvents,['backend_failed']);
writeFileSync(join(folder,'results.json'),JSON.stringify({passed:true,cases:results,diagnostics:records},null,2));
console.log(JSON.stringify({passed:true,cases:results.length}));

process.exit(0);
