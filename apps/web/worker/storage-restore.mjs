import {restoreControl,saveOnce} from "./recovery-records.mjs";
import {sources,capturePage} from "./recovery-capture.mjs";
import {applyFact} from "./recovery-audit.mjs";

const cycle=id=>"cycles/"+id+"/";
const pageKey=(id,n)=>cycle(id)+"capture/"+String(n).padStart(12,"0")+".json";
const summary=(current,patch)=>({...current,...patch});
async function load(bucket,key){
  const object=await bucket.get(key);
  if(!object)throw Error("Missing recovery checkpoint");
  return object.json();
}

// The control object is changed with its original ETag. An overlapping tick may repeat
// an immutable page or idempotent SQL action, but cannot advance a different restore.
export async function recoveryTick(env){
  const bucket=env.RECOVERY,control=await bucket.get(restoreControl);
  if(!control)return false;
  const state=await control.json(),{id,phase}=state;
  if(typeof id!=="string" || !/^[a-z0-9-]{1,80}$/.test(id))throw Error("Invalid restore identifier");
  if(phase==="open")return false;
  let next;
  if(phase==="capture"){
    const index=state.source??0,offset=state.offset??0,n=state.page??0;
    if(index<sources.length){
      const {facts,count}=await capturePage(env,index,offset);
      await saveOnce(bucket,pageKey(id,n),{id,facts});
      next=summary(state,{source:count===8?index:index+1,offset:count===8?offset+count:0,page:n+1});
    }else{
      await saveOnce(bucket,cycle(id)+"sealed.json",{id,pages:n});
      next={id,phase:"paused"};
    }
  }else if(phase==="verify"){
    const seal=await load(bucket,cycle(id)+"sealed.json");
    if(seal.id!==id || !Number.isSafeInteger(seal.pages) || seal.pages<1)throw Error("Restore capture has not been sealed");
    await env.DB.prepare("INSERT OR REPLACE INTO recovery_report_holds SELECT result_ref,'Unverified restored report' FROM published_results").run();
    next={id,phase:"verify_pages",page:0,total:seal.pages,held:0};
  }else if(phase==="verify_pages"){
    const {facts}=await load(bucket,pageKey(id,state.page));
    let held=state.held;
    for(const fact of facts)if(!await applyFact(env,fact))held++;
    next=state.page+1<state.total?summary(state,{page:state.page+1,held}):{id,phase:"verify_facts",held};
  }else if(phase==="verify_facts"){
    const list=await bucket.list({prefix:"facts/",limit:16,...(state.cursor&&{cursor:state.cursor})});
    for(const obj of list.objects)await applyFact(env,await load(bucket,obj.key));
    if(list.truncated)next=summary(state,{cursor:list.cursor});
    else{
      const holds=await env.DB.prepare("SELECT count(*) AS n FROM recovery_report_holds").first("n");
      const unknown=await env.DB.prepare("SELECT count(*) AS n FROM restored_chat_inputs WHERE response IS NULL").first("n");
      const done={id,phase:"verified",held_reports:holds,unconfirmed_calls:unknown};await saveOnce(bucket,cycle(id)+"verified.json",done);next=done;
    }
  }else if(!["draining","paused","verified"].includes(phase))throw Error("Unknown storage recovery phase");
  if(next)await bucket.put(restoreControl,JSON.stringify(next),{onlyIf:{etagMatches:control.etag}});
  return true;
}
