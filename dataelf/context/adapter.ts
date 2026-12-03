/** A single post-execution projection. Pi owns truncation; Python owns durable refs. */
import {truncateHead,truncateTail} from '@earendil-works/pi-coding-agent';
const readers=new Set(['read','context_read','context_find','analysis_read']);
export function projectResult(event:any,config:any,persist:(kind:string)=>any, sources:{source_readers?:string[],source_writers?:string[]}={}):any {
 if(!config.result_offload_enabled || readers.has(event.toolName) || sources.source_readers?.includes(event.toolName))return;
 const blocks=event.content;
 // Images and mixed/multiple blocks retain their original representation.
 if(!Array.isArray(blocks)||blocks.length!==1||blocks[0].type!=='text'||typeof blocks[0].text!=='string')return;
 const text=blocks[0].text;let value:any;try{value=JSON.parse(text);}catch{}
 if(sources.source_writers?.includes(event.toolName)&&value?.query?.response_file&&value?.query?.response_hash){persist('existing_source');return;}
 if(event.toolName==='bash'&&event.details?.fullOutputPath){
  const receipt=persist('native_file');
  return {content:[{type:'text',text:text.split(event.details.fullOutputPath).join(receipt.persistent_path)+'\n'+JSON.stringify({context_offload:'native-file-v1',...receipt,preview_complete:false})}]};
 }
 if(Buffer.byteLength(text)<=config.result_threshold_bytes)return;
 // A schema is an executable definition, not arbitrary preview text.
 if(event.toolName.includes('schema') || value?.schema || value?.schemas || value?.tool_schemas)return;
 const summary:any={};
 for(const key of ['status','saved','valid','submitted','error','errors','issues','draft_hash','candidate_hash','revision_id','graph_ref','variables','count','total','truncated','next_request','source_id','query_id','scope','coverage','pagination_layer','type','snapshot_candidate_hash','snapshot_is_current','read_graphs','validation','missing_conditions','component_id','workspace_id','control_event','exit_code','full_result','read_path','evidence_path'])
  if(value && Object.hasOwn(value,key))summary[key]=value[key];
 if(summary.issues instanceof Array){summary.issues_count=summary.issues.length;summary.issues=summary.issues.slice(0,3);}
 if(summary.errors instanceof Array){summary.errors_count=summary.errors.length;summary.errors=summary.errors.slice(0,3);}
 // If the envelope itself is huge, keep the original rather than hide actionable/control data.
 if(Buffer.byteLength(JSON.stringify(summary))>config.preview_bytes)return;
 const receipt=persist('custom_text');
 const options={maxBytes:config.preview_bytes,maxLines:200};
 let preview=truncateHead(text,options);let view='head';
 if(preview.firstLineExceedsLimit){preview=truncateTail(text,options);view='tail (first line exceeds preview size)';}
 return {content:[{type:'text',text:JSON.stringify({context_offload:'text-v2',...receipt,preview_complete:false,preview_view:view,
  is_error:!!event.isError,source_collection_complete:'not inferred',representation:'original tool text; following fragment is not a complete JSON value',summary})},
  {type:'text',text:preview.content}]};
}
