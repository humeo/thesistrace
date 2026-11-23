import {createHash} from "node:crypto";
import clarinet from "clarinet";
import {manifestChildren} from "./dataset-inventory.mjs";

export const MiB=1024*1024;
const arrays=new Set(["families","tables","partitions","objects","chunks","entries","observation_sha256s",
  "collection_evidence_sha256s","discovery_evidence_sha256s","source_evidence"]);
const mappings=new Set(["raw_evidence","current_raw_evidence","source_collection","partitioning"]);
const fields=new Set(["sha256","manifest_sha256","batch_sha256","path","prior_candidate_manifest_sha256","base_manifest_sha256"]);
const integerKeys=new Set(["version"]);
const stringKeys=new Set(["family_id","schema_contract","format","source_generation_manifest_sha256"]);

// Project only the manifest header and the references opened by the compute reader.
// Instrument dictionaries and historical observations can be tens of MiB.
export async function streamManifest(object,expectedHash,onReferences) {
  if(!object?.body || object.size>64*MiB)throw new Error("Manifest size exceeds the compute contract");
  const parser=clarinet.parser();
  const hash=createHash("sha256");
  const decoder=new TextDecoder("utf-8",{fatal:true});
  const stack=[];
  const header={};
  let refs=new Set();
  function links(key,value){
    if(onReferences)for(const child of manifestChildren({[key]:value}))refs.add(child);
  }
  function open(type,firstKey){
    const parent=stack.at(-1);
    const field=parent?.key;
    const frame={type,key:firstKey};
    if(stack.length===0 && type!=="object")throw new Error("Expected a manifest object");
    if(stack.length===1){
      frame.rootField=field;
      if(type==="array"){
        if(arrays.has(field))frame.items=field;
        if(["tables","partitions","collection_evidence_sha256s"].includes(field))header[field]=0;
      }else if(mappings.has(field))frame.entry={};
    }else if(parent?.items && type==="object"){
      frame.memberOf=parent.items;
      frame.entry={};
    }
    stack.push(frame);
  }
  function close(){
    const frame=stack.pop();
    if(frame.entry){
      if(frame.memberOf)links(frame.memberOf,[frame.entry]);
      else links(frame.rootField,frame.entry);
    }
    const parent=stack.at(-1);
    if(parent?.items && Object.hasOwn(header,parent.items))header[parent.items]++;
  }
  parser.onopenobject=key=>open("object",key);
  parser.onopenarray=()=>open("array");
  parser.onkey=key=>{stack.at(-1).key=key;};
  parser.oncloseobject=close;
  parser.onclosearray=close;
  parser.onvalue=value=>{
    const frame=stack.at(-1);
    if(!frame)throw new Error("Expected a manifest object");
    if(stack.length===1){
      if(stringKeys.has(frame.key) || integerKeys.has(frame.key))header[frame.key]=value;
      if(frame.key==="source_generation_manifest_sha256")links(frame.key,value);
    }else if(frame.items){
      links(frame.items,[value]);
      if(Object.hasOwn(header,frame.items))header[frame.items]++;
    }else if(frame.entry && fields.has(frame.key))frame.entry[frame.key]=value;
  };
  parser.onerror=error=>{throw error;};
  for await(const chunk of object.body){
    hash.update(chunk);
    // R2 may deliver a large chunk. Bound pending SQL parameter sizes independently.
    for(let start=0;start<chunk.byteLength;start+=64*1024){
      parser.write(decoder.decode(chunk.subarray(start,start+64*1024),{stream:true}));
      if(refs.size>=8192){await onReferences([...refs]);refs=new Set();}
    }
  }
  parser.write(decoder.decode()).close();
  if(hash.digest("hex")!==expectedHash)throw new Error("Manifest checksum mismatch");
  if(refs.size)await onReferences([...refs]);
  return header;
}
