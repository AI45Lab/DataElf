import assert from 'node:assert/strict';
import {projectResult} from '../../dataelf/context/adapter.ts';
import {createBashTool,createReadTool} from '@earendil-works/pi-coding-agent';
import {writeFileSync,readFileSync,mkdirSync} from 'node:fs';
const root=process.argv[2];mkdirSync(root,{recursive:true});
const config={result_offload_enabled:true,result_threshold_bytes:12000,preview_bytes:3000};
let persisted=0;const receipt={ref:'ctx_test',persistent_path:root+'/saved.log',next_request:{tool:'context_read',arguments:{ref:'ctx_test'}}};
const callback=()=>{persisted++;return receipt;};
const event=(text:string,name='query')=>({toolName:name,toolCallId:'call',content:[{type:'text',text}],details:{control_event:{kind:'receipt',binding:'v1'}},isError:true});
assert.equal(projectResult(event('small'),config,callback),undefined);
const source={status:'failed',issues:['identity invalid'],graph_ref:{graph_id:'g',revision_id:'r'},next_request:{tool:'graph_query',arguments:{sparql:'ASK {}'}},v:'中😀'.repeat(10000),zero:0,flag:false};
const input=event(JSON.stringify(source));const before=JSON.stringify(input);const patch=projectResult(input,config,(kind)=>({...callback(),original_tool_next_request:source.next_request}));
assert.equal(JSON.stringify(input),before);assert.equal(patch.details,undefined);assert.equal(patch.isError,undefined);
const meta=JSON.parse(patch.content[0].text);assert.equal(meta.is_error,true);assert.deepEqual(meta.original_tool_next_request,source.next_request);
assert.deepEqual(meta.summary.issues,['identity invalid']);assert(Buffer.byteLength(patch.content[1].text)<=3000);
for(const name of ['read','context_read','context_find','ai_index_read','analysis_read'])assert.equal(projectResult(event(input.content[0].text,name),config,callback,{source_readers:['ai_index_read'],source_writers:[]}),undefined);
assert.equal(projectResult({...input,content:[...input.content,{type:'image',data:'abc',mimeType:'image/png'}]},config,callback),undefined);
assert.equal(projectResult({...input,content:[...input.content,...input.content]},config,callback),undefined);
assert.equal(projectResult(event(JSON.stringify({schema:{text:'x'.repeat(16000)}})),config,callback),undefined);
assert.equal(projectResult(input,{...config,result_offload_enabled:false},callback),undefined);
assert.equal(persisted,1);
assert.throws(()=>projectResult(input,config,()=>{throw Error('storage failed');}));
assert.equal(JSON.stringify(input),before);
const bash=createBashTool(root);
const native=await bash.execute('bash-one',{command:"python -c \"print('HEAD'); print('甲' * 20000); print('MIDDLE'); print('z' * 60000); print('TAIL')\""});
assert(native.details?.fullOutputPath);const full=readFileSync(native.details.fullOutputPath,'utf8');
assert(full.includes('HEAD')&&full.includes('MIDDLE')&&full.includes('TAIL'));assert(!JSON.stringify(native.content).includes('HEAD'));
assert(native.details.fullOutputPath.startsWith(process.env.TMPDIR!));
writeFileSync(root+'/native-result.json',JSON.stringify(native));
const nativePatch=projectResult({...native,toolName:'bash',toolCallId:'bash-one'},config,(kind)=>{assert.equal(kind,'native_file');writeFileSync(receipt.persistent_path,full);return receipt;});
assert(!JSON.stringify(nativePatch).includes(native.details.fullOutputPath));
assert.equal(readFileSync(receipt.persistent_path,'utf8'),full);
writeFileSync(root+'/lines.txt',Array.from({length:3000},(_,i)=>'line '+i).join('\n'));
const read=createReadTool(root);const page=await read.execute('read-one',{path:'lines.txt',offset:2,limit:3});
assert(JSON.stringify(page.content).includes('line 1'));assert.equal(projectResult({...page,toolName:'read'},config,callback),undefined);
// Constant-cost classification, no retained message list. Same fixture each segment.
const timings=[];for(let segment=0;segment<3;segment++){
 const start=performance.now();for(let i=0;i<400;i++)projectResult(i%10===0?input:event('small'),config,callback);
 timings.push(performance.now()-start);
}
writeFileSync(root+'/adapter-results.json',JSON.stringify({events:1200,segment_ms:timings,preview_bytes:Buffer.byteLength(JSON.stringify(patch.content)),original_bytes:Buffer.byteLength(JSON.stringify(input.content)),native_file:native.details.fullOutputPath,public_apis:['truncateHead','truncateTail','createBashTool','createReadTool']}));
console.log(JSON.stringify({ok:true,events:1200,timings}));

process.exit(0);
