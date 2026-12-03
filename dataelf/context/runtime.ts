/** Policy-gated role archive. No message/history hooks, model calls or alternate offload path. */
import {readFileSync,existsSync,writeSync,openSync,closeSync,realpathSync,constants,fstatSync} from 'node:fs';
import {spawnSync} from 'node:child_process';
import {randomUUID,createHash} from 'node:crypto';
import {dirname,join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {projectResult} from './adapter.ts';
import {safeBackendText} from '../ontology/runtime/backend.ts';
function sanitizeDiagnostic(value:any):any {
 if(typeof value==='string')return safeBackendText(value);
 if(Array.isArray(value))return value.map(sanitizeDiagnostic);
 if(value && typeof value==='object')return Object.fromEntries(Object.entries(value).map(([key,item])=>[key,sanitizeDiagnostic(item)]));
 return value;
}

/** Small sync boundary, exported for deterministic child-result fault injection. */
export function callContextBackend(path:string,op:string,args:any,log:(event:string,data:any)=>void,run:any=spawnSync,callId?:string):any {
 const call_id=callId || randomUUID();
 let child:any;
 try{child=run(process.env.DATAELF_PYTHON||'python',['-m','dataelf.context.bridge',path],
   {input:JSON.stringify({op,args,call_id}),maxBuffer:64*1024*1024});}
 catch(error:any){child={error,status:null,signal:null,stdout:null,stderr:null};}
 const bytes=(value:any)=>Buffer.isBuffer(value)?value.length:typeof value==='string'?Buffer.byteLength(value):0;
 const stdout=child.stdout?.toString('utf8') || '',stderr=child.stderr?.toString('utf8') || '';
 const diagnostic={operation:op,call_id,error_type:child.error ? safeBackendText(child.error.name,80):null,
  error_code:child.error ? safeBackendText(child.error.code,80):null,exit_code:child.status ?? null,signal:child.signal ?? null,
  stdout_bytes:bytes(child.stdout),stderr_bytes:bytes(child.stderr),stderr_summary:safeBackendText(stderr)};
 const fail=(code:string,business?:any):never=>{
  log('backend_failed',{code,...diagnostic});
  throw Error(JSON.stringify({code,...diagnostic,...(business?{backend_error_code:safeBackendText(business.code,100),backend_error_message:safeBackendText(business.message)}:{})}));
 };
 const rejectRequest=(business:any)=>{
  if(['context_read','context_find'].includes(op) && business?.classification==='request_rejected'){
   const rejected={code:safeBackendText(business.code,100),message:safeBackendText(business.message),classification:'request_rejected',operation:op,call_id};
   log('request_rejected',rejected);throw Error(JSON.stringify(rejected));
  }
 };
 if(child.error)fail(['ENOENT','EACCES','ENOEXEC'].includes(child.error.code)?'CONTEXT_BRIDGE_START_FAILED':child.error.code==='EPIPE'?'CONTEXT_BRIDGE_INPUT_FAILED':'CONTEXT_BRIDGE_PROCESS_FAILED');
 if(child.signal)fail('CONTEXT_BRIDGE_SIGNALLED');
 if(child.status!==0){let business:any;try{business=JSON.parse(stdout)?.error;}catch{}
  if(child.status===1)rejectRequest(business);
  fail('CONTEXT_BRIDGE_EXIT_FAILED',business);
 }
 if(!stdout.trim())fail('CONTEXT_BRIDGE_EMPTY_RESPONSE');
 let result:any;try{result=JSON.parse(stdout);}catch{fail('CONTEXT_BRIDGE_INVALID_RESPONSE');}
 if(!result || typeof result!=='object' || Array.isArray(result))fail('CONTEXT_BRIDGE_INVALID_RESPONSE');
 rejectRequest(result.error);
 if(result.error)fail('CONTEXT_BRIDGE_BACKEND_ERROR',result.error);
 if(op==='setup' && (!result.config || typeof result.config!=='object' || !result.tools || typeof result.tools!=='object'))fail('CONTEXT_BRIDGE_INVALID_RESPONSE');
 if(op==='offload' && (typeof result.ref!=='string' || !/^ctx_[0-9a-f]{32}$/.test(result.ref) ||
     !/^[0-9a-f]{64}$/.test(result.content_hash) || result.next_request?.tool!=='context_read' || result.next_request?.arguments?.ref!==result.ref))fail('CONTEXT_BRIDGE_INVALID_RESPONSE');
 const prefix='CONTEXT_DIAGNOSTIC ';
 for(const line of stderr.split('\n')){
  if(!line.startsWith(prefix))continue;
  let record:any;
  try{record=JSON.parse(line.slice(prefix.length));}catch{continue;}
  if(!record || typeof record!=='object' || Array.isArray(record) || typeof record.event!=='string' || !record.event.trim())continue;
  const {event,session,...fields}=record; // log() supplies the current Pi session.
  log(safeBackendText(event),sanitizeDiagnostic(fields));
 }
 return result;
}
const installed=new WeakSet<object>();
export default function(pi:any) {
 if(installed.has(pi))return;
 const path=process.env.DATAELF_ONTOLOGY_CONTEXT || process.env.DATAELF_ANALYSIS_CONTEXT;
 if(!path||!existsSync(path))return;
 const task=JSON.parse(readFileSync(path,'utf8'));
 if(process.env.DATAELF_CONTEXT_OFFLOAD!=='1')return;
 const requested=JSON.parse(process.env.DATAELF_CONTEXT_OPTIONS||'{}');
 if(requested.enabled===false)return;
 installed.add(pi);const session=randomUUID();
 // Only the Python setup bridge can authorize a workspace session log.
 let diagnosticPath:string|null=null;
 const log=(event:string,data:any={})=>{
  const line=JSON.stringify({event,time:Date.now()/1000,session,...data});
  let fd:number|undefined;
  try{
   const flags=constants.O_WRONLY | constants.O_APPEND | constants.O_CREAT | constants.O_NOFOLLOW | constants.O_NONBLOCK;
   if(!diagnosticPath || realpathSync(dirname(diagnosticPath))!==dirname(diagnosticPath))throw Error('no authorized session log');
   fd=openSync(diagnosticPath,flags,0o600);
   const info=fstatSync(fd);
   if(!info.isFile() || info.nlink!==1)throw Error('not a private regular diagnostic file');
   writeSync(fd,line+'\n');
  }catch{console.error('CONTEXT_DIAGNOSTIC '+line);}
  finally{if(fd!==undefined)try{closeSync(fd);}catch{}}

 };
 const backend=(op:string,args:any={},callId?:string)=>callContextBackend(path,op,args,log,spawnSync,callId);
 let setup:any;
 try{setup=backend('setup');}catch(error){log('initialization_failed',{reason:String(error)});console.error(String(error));return;}
 diagnosticPath=setup.diagnostic_path ?? null;
 const config=setup.config,registry=setup.tools;
 let piVersion='unknown';try{piVersion=JSON.parse(readFileSync(join(dirname(realpathSync(process.argv[1])),'../package.json'),'utf8')).version;}catch{}
 const extension=fileURLToPath(import.meta.url);
 log('extension_installed',{role:task.role,workflow_policy:task.workflow_policy||task.request?.workflow_policy,cwd:process.cwd(),extension,
  extension_hash:createHash('sha256').update(readFileSync(extension)).digest('hex'),pi_version:piVersion,config,storage:setup.storage});
 for(const [name,entry] of Object.entries(registry) as any)pi.registerTool({name,label:name,description:entry.description,parameters:entry.schema,
  async execute(_id:string,args:any){const result=backend(name,args,_id);return {content:[{type:'text',text:JSON.stringify(result)}],details:result};}});
 pi.on('session_start',()=>pi.setActiveTools([...new Set([...pi.getActiveTools(),...Object.keys(registry)])]));
 pi.on('tool_result',(event:any)=>{
  const started=Date.now();
  try{
   const patch=projectResult(event,config,(kind)=>backend('offload',{event:{toolName:event.toolName,toolCallId:event.toolCallId,
    content:event.content,details:event.details,isError:event.isError},session,kind}),setup);
   if(patch)log('projected',{tool:event.toolName,call_id:event.toolCallId,original_display_bytes:Buffer.byteLength(JSON.stringify(event.content)),
     preview_bytes:Buffer.byteLength(JSON.stringify(patch.content)),elapsed_ms:Date.now()-started});
   return patch; // content only: host details/isError/control bindings remain untouched.
  }catch(error){log('offload_failed',{tool:event.toolName,reason:String(error)});return;}
 });
 pi.on('before_provider_request',(event:any)=>{
  if(!Array.isArray(event.payload.tools))return;
  const tools=[...event.payload.tools];
  for(const [name,entry] of Object.entries(registry) as any)
   if(!tools.some((t:any)=>(t.function?.name||t.name)===name))tools.push({type:'function',function:{name,description:entry.description,parameters:entry.schema}});
  return {...event.payload,tools}; // No traversal/copy/measurement of message history.
 });
}
