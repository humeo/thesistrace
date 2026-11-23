import {maintenanceObject,restoreControl,saveOnce} from "./recovery-records.mjs";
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
// One private coordinator orders scheduled steps so an earlier D1 write cannot outlive reopening.
export class RestoreCoordinator {
  constructor(state,env){this.state=state;this.env=env;}
  fetch(){return this.state.blockConcurrencyWhile(async()=>Response.json(await step(this.env)));}
}
export async function recoveryTick(env){
  const control=await env.RECOVERY.get(restoreControl);
  if(!control || (await control.json()).phase==="open")return false;
  const namespace=env.RESTORE_COORDINATOR;
  const res=await namespace.get(namespace.idFromName("storage-restore")).fetch("https://restore.internal/step");
  if(!res.ok)throw Error("Storage verification step failed");
  return res.json();
}
async function step(env){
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
      const owner=state.owner??await env.DB.prepare("SELECT id FROM researchers WHERE id>? ORDER BY id LIMIT 1").bind(state.after_owner??"").first("id");
      if(owner){
        const page=await maintenanceObject(env,owner,"calls",{cursor:state.pi_cursor??null});
        await saveOnce(bucket,pageKey(id,n),{id,facts:page.facts});
        next=summary(state,{page:n+1,owner:page.cursor?owner:null,after_owner:owner,pi_cursor:page.cursor});
      }else{
      await saveOnce(bucket,cycle(id)+"sealed.json",{id,pages:n});
      next={id,phase:"paused"};
      }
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
