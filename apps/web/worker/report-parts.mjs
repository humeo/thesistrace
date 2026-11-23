import {ResearchError} from "./errors.mjs";
const unavailable=()=>new ResearchError("TEMPORARILY_UNAVAILABLE","Published table part is unavailable");

async function range(bucket,key,etag,part,rows=false){
  if(!Number.isSafeInteger(part.offset) || part.offset<0 || !Number.isSafeInteger(part.length) || part.length<=0)throw unavailable();
  const object=await bucket.get(key,{onlyIf:{etagMatches:etag},range:{offset:part.offset,length:part.length}});
  if(!object || object.etag!==etag || object.range?.offset!==part.offset || object.range?.length!==part.length)throw unavailable();
  const text=await object.text();
  try{return JSON.parse(rows?"["+text+"]":text);}catch{throw unavailable();}
}

async function readParts(bucket,index,group){
  const parts=await range(bucket,index.key,index.etag,group);
  if(!Array.isArray(parts) || parts.length<1 || parts.length>128)throw unavailable();
  return parts;
}

// Every cursor describes an ordinal in an immutable, primary-key-ordered table. Index ranges
// are private R2 reads and an invocation only opens the groups and row blocks that can match.
export async function matchingRows(bucket,{key,file,ref,table},selection,after,limit){
  const pairs=[];
  const resume=(after?.[0]??-1)+1;
  function scan(rows,first){
    for(let i=Math.max(0,resume-first);i<rows.length && pairs.length<=limit;i++){
      if(selection.matches(rows[i].values))pairs.push({key:[first+i],item:selection.project(rows[i])});
    }
  }
  if(!file?.etag || !Number.isSafeInteger(file.bytes))throw unavailable();
  if(!file.row_index){
    const object=await bucket.get(key,{onlyIf:{etagMatches:file.etag}});
    if(!object || object.etag!==file.etag || object.size!==file.bytes)throw unavailable();
    const data=await object.json();
    if(data.result_ref!==ref || data.table!==table || !Array.isArray(data.rows) || data.next_cursor)throw unavailable();
    scan(data.rows,0);
    return pairs;
  }
  const index=file.row_index;
  for(const group of index.groups){
    if(pairs.length>limit)break;
    if(resume>=group.first+group.rows || !selection.overlaps(group.bounds))continue;
    const parts=await readParts(bucket,index,group);
    for(const part of parts){
      if(pairs.length>limit)break;
      if(resume>=part.first+part.rows || !selection.overlaps(part.bounds))continue;
      const rows=await range(bucket,key,file.etag,part,true);
      scan(rows,part.first);
    }
  }
  return pairs;
}

export async function verifyAttemptTable(bucket,key,file,ref,table,includeRows=false) {
  if(!file?.etag || !Number.isSafeInteger(file.bytes) || file.bytes<=0)throw unavailable();
  let page;
  if(file.row_index){
    const length=await verifyRowIndex(bucket,key,file);
    if(!Number.isSafeInteger(length) || length<1 || length>=file.bytes || length>65536)throw unavailable();
    // The first indexed row begins immediately after the canonical table header and opening array.
    const prefix=await bucket.get(key,{onlyIf:{etagMatches:file.etag},range:{offset:0,length}});
    if(!prefix || prefix.etag!==file.etag || prefix.size!==file.bytes || prefix.range?.length!==length)throw unavailable();
    const header=await prefix.text();
    if(!header.endsWith(',"rows":['))throw unavailable();
    try{page=JSON.parse(header+']}');}catch{throw unavailable();}
  }
  if(!file.row_index || includeRows){
    const object=await bucket.get(key,{onlyIf:{etagMatches:file.etag}});
    if(!object || object.etag!==file.etag || object.size!==file.bytes || typeof object.json!=="function")throw unavailable();
    page=await object.json().catch(()=>null);
  }
  if(!page || page.view!=="rows" || page.table!==table || page.result_ref!==ref || page.next_cursor || !Array.isArray(page.rows))throw unavailable();
  return page;
}

async function verifyRowIndex(bucket,key,file){
  const index=file.row_index;
  if(index.key!==key+".index.jsonl" || !Array.isArray(index.groups) || !index.groups.length)throw unavailable();
  const metadata=await bucket.head(index.key);
  if(!metadata || metadata.size!==index.bytes || metadata.etag!==index.etag)throw unavailable();
  let offset=0,first=0,nextByte,headerLength;
  for(const group of index.groups){
    if(group.offset!==offset || group.first!==first || !Number.isSafeInteger(group.rows) || group.rows<1 ||
      !Number.isSafeInteger(group.length) || group.length<=0)throw unavailable();
    const parts=await readParts(bucket,index,group);
    const end=first+group.rows;
    for(const part of parts){
      if(!part || part.first!==first || !Number.isSafeInteger(part.rows) || part.rows<1 ||
        !Number.isSafeInteger(part.offset) || part.offset<1 || !Number.isSafeInteger(part.length) || part.length<1 ||
        (nextByte!==undefined && part.offset!==nextByte) || part.offset+part.length>file.bytes-2)throw unavailable();
      headerLength??=part.offset;
      nextByte=part.offset+part.length+1;
      first+=part.rows;
    }
    if(first!==end)throw unavailable();
    offset+=group.length+1;
  }
  const remaining=index.bytes-offset;
  if(remaining<1 || remaining>2048 || nextByte!==file.bytes-1)throw unavailable();
  const footer=await range(bucket,index.key,index.etag,{offset,length:remaining});
  if(footer?.table_key!==key || footer.table_bytes!==file.bytes || footer.table_etag!==file.etag)throw unavailable();
  return headerLength;
}
