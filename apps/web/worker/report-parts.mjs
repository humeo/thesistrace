import {ResearchError} from "./errors.mjs";
const unavailable=()=>new ResearchError("TEMPORARILY_UNAVAILABLE","Published table part is unavailable");

async function range(bucket,key,etag,part,rows=false){
  if(!Number.isSafeInteger(part.offset) || part.offset<0 || !Number.isSafeInteger(part.length) || part.length<=0)throw unavailable();
  const object=await bucket.get(key,{onlyIf:{etagMatches:etag},range:{offset:part.offset,length:part.length}});
  if(!object || object.etag!==etag || object.range?.offset!==part.offset || object.range?.length!==part.length)throw unavailable();
  const text=await object.text();
  try{return JSON.parse(rows?"["+text+"]":text);}catch{throw unavailable();}
}

// Every cursor describes an ordinal in an immutable, primary-key-ordered table. Index ranges
// are private R2 reads and an invocation only opens the groups and row blocks that can match.
export async function matchingRows(bucket,{key,file,ref,table},selection,after,limit){
  const pairs=[];
  function scan(rows,g,p,first){
    for(let i=first;i<rows.length && pairs.length<=limit;i++){
      if(selection.matches(rows[i].values))pairs.push({key:[g,p,i],item:selection.project(rows[i])});
    }
  }
  const [startGroup,startPart,startRow]=after??[0,0,-1];
  if(!file?.row_index){
    const object=await bucket.get(key,file?.etag?{onlyIf:{etagMatches:file.etag}}:undefined);
    if(!object || (file?.etag && object.etag!==file.etag))throw unavailable();
    const data=await object.json();
    if(data.result_ref!==ref || data.table!==table || !Array.isArray(data.rows) || data.next_cursor)throw unavailable();
    scan(data.rows,0,0,startRow+1);
    return pairs;
  }
  const index=file.row_index;
  for(let g=startGroup;g<index.groups.length && pairs.length<=limit;g++){
    if(!selection.overlaps(index.groups[g].bounds))continue;
    const parts=await range(bucket,index.key,index.etag,index.groups[g]);
    if(!Array.isArray(parts) || parts.length>128)throw unavailable();
    for(let p=(g===startGroup?startPart:0);p<parts.length && pairs.length<=limit;p++){
      if(!selection.overlaps(parts[p].bounds))continue;
      const rows=await range(bucket,key,file.etag,parts[p],true);
      scan(rows,g,p,g===startGroup && p===startPart?startRow+1:0);
    }
  }
  return pairs;
}

export async function verifyRowIndex(bucket,key,index){
  if(index.key!==key+".index.jsonl" || !Array.isArray(index.groups) || !index.groups.length)throw unavailable();
  const metadata=await bucket.head(index.key);
  if(!metadata || metadata.size!==index.bytes || metadata.etag!==index.etag)throw unavailable();
  let offset=0;
  for(const group of index.groups){
    if(group.offset!==offset || !Number.isSafeInteger(group.length) || group.length<=0)throw unavailable();
    offset+=group.length+1;
  }
  if(offset!==index.bytes)throw unavailable();
}
