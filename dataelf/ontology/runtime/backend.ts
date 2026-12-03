/** Role tool subprocess transport. No retry and no business/control translation. */
import {spawn} from 'node:child_process';

export function safeBackendText(value:unknown,limit=600):string {
 let text=String(value ?? '');
 for(const [key,secret] of Object.entries(process.env))
  if(/key|token|secret|password|authorization/i.test(key) && secret && secret.length>=4)text=text.split(secret).join('[redacted]');
 text=text.replace(/https?:\/\/[^\s"'<>]+/gi,'[redacted-url]')
  .replace(/\bBearer\s+[^\s"',;]+/gi,'Bearer [redacted]')
  .replace(/((?:api[_-]?key|password|secret|authorization|token)["']?\s*[:=]\s*["']?)[^\s,"'}]+/gi,'$1[redacted]');
 return text.slice(0,limit);
}

function failure(code:string,detail:any={}):Error {
 return Object.assign(new Error(JSON.stringify({code,...detail})),{code});
}

export function assertBackendActive(signal?:AbortSignal):void {
 if(signal?.aborted)throw failure('BACKEND_CANCELLED');
}

export function runJsonBackend(command:string,argv:string[],input:any,signal?:AbortSignal,launch:typeof spawn=spawn):Promise<any> {
 return new Promise<any>((resolve,reject)=>{
  if(signal?.aborted){reject(failure('BACKEND_CANCELLED'));return;}
  let wire:string;
  try{wire=JSON.stringify(input);}catch{reject(failure('BACKEND_INPUT_FAILED',{reason:'Input cannot be serialized'}));return;}
  let child:ReturnType<typeof spawn>;
  try{child=launch(command,argv,{stdio:['pipe','pipe','pipe']});}
  catch(error:any){reject(failure('BACKEND_START_FAILED',{error_type:error?.name,error_code:error?.code}));return;}
  let out='',err='',pending:Error|undefined,done=false,terminating=false,timer:ReturnType<typeof setTimeout>|undefined;
  const stop=()=>{
   if(terminating || done)return;terminating=true;
   try{child.kill('SIGTERM');}catch{}
   if(!done && !timer)timer=setTimeout(()=>{try{child.kill('SIGKILL');}catch{}},1000);
  };
  // Keep error listeners until close: a failed write can report EPIPE after abort/error.
  // Never globally swallow errors; these handlers own only this child and its streams.
  const fail=(error:Error)=>{if(done)return;if(!pending)pending=error;signal?.removeEventListener('abort',abort);stop();};
  const abort=()=>{if(done)return;pending=failure('BACKEND_CANCELLED');fail(pending);};
  const startError=(error:any)=>{
   if(!done && (pending as any)?.code!=='BACKEND_CANCELLED')pending=failure('BACKEND_START_FAILED',{error_type:error?.name,error_code:error?.code});
   if(pending)fail(pending);
  };
  const inputError=(error:any)=>fail(failure('BACKEND_INPUT_FAILED',{error_type:error?.name,error_code:error?.code}));
  const outputError=(error:any)=>fail(failure('BACKEND_EXIT_FAILED',{error_type:error?.name,error_code:error?.code,reason:'Output stream failed'}));
  const stdout=(data:any)=>{out+=data;};const stderr=(data:any)=>{err+=data;};
  const close=(code:number|null,killedBy:NodeJS.Signals|null)=>{
   if(done)return;done=true;
   if(timer)clearTimeout(timer);
   signal?.removeEventListener('abort',abort);
   child.removeListener('error',startError);child.removeListener('close',close);
   child.stdin?.removeListener('error',inputError);
   child.stdout?.removeListener('data',stdout);child.stderr?.removeListener('data',stderr);
   child.stdout?.removeListener('error',outputError);child.stderr?.removeListener('error',outputError);
   if(pending){reject(pending);return;}
   const detail={exit_code:code,signal:killedBy,stdout_bytes:Buffer.byteLength(out),stderr_bytes:Buffer.byteLength(err)};
   if(killedBy){reject(failure('BACKEND_SIGNALLED',detail));return;}
   if(code!==0){
    const stderr=err.trim();
    if(code!==null){
     for(const candidate of [out.trim(),stderr,stderr.slice(stderr.lastIndexOf('\n')+1).trim()]){
      if(!candidate.startsWith('{'))continue;
      let business;
      try{business=JSON.parse(candidate);}catch{continue;}
      const payload={backend_transport:detail,...business};
      reject(Object.assign(new Error(JSON.stringify(payload)),{code:business.code}));return;
     }
    }
    reject(failure('BACKEND_EXIT_FAILED',{...detail,backend_error:safeBackendText(stderr || out.trim())}));return;
   }
   if(!out.trim()){reject(failure('BACKEND_EMPTY_RESPONSE',detail));return;}
   let value:any;try{value=JSON.parse(out);}catch{reject(failure('BACKEND_INVALID_JSON',detail));return;}
   if(value===null || typeof value!=='object'){reject(failure('BACKEND_INVALID_RESPONSE',{...detail,reason:'Expected a JSON response object or array'}));return;}
   resolve(value);
  };
  child.on('error',startError);child.on('close',close);
  child.stdin!.on('error',inputError);
  child.stdout!.setEncoding('utf8');child.stderr!.setEncoding('utf8');
  child.stdout!.on('data',stdout);child.stderr!.on('data',stderr);
  child.stdout!.on('error',outputError);child.stderr!.on('error',outputError);
  signal?.addEventListener('abort',abort,{once:true});
  if(signal?.aborted){abort();return;}
  try{child.stdin!.end(wire,(error?:Error|null)=>{if(error)inputError(error);});}catch(error){inputError(error);}
 }).then(value=>{assertBackendActive(signal);return value;});
}
