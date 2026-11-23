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
  constructor(_state,env){this.env=env;this.tail=Promise.resolve();}
  async fetch(){
    const run=this.tail.then(()=>step(this.env));
    this.tail=run.catch(()=>{});
    return Response.json(await run);
  }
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
    await env.DB.batch([env.DB.prepare("DELETE FROM recovery_pi_holds"),env.DB.prepare("INSERT OR REPLACE INTO recovery_report_holds SELECT result_ref,'Unverified restored report' FROM published_results")]);
    next={id,phase:"verify_pages",page:0,total:seal.pages,held:0};
  }else if(phase==="verify_pages"){
    const {facts}=await load(bucket,pageKey(id,state.page));
    let held=state.held;
    for(const fact of facts)if(!await applyFact(env,fact,id))held++;
    next=state.page+1<state.total?summary(state,{page:state.page+1,held}):{id,phase:"verify_facts",held};
  }else if(phase==="verify_facts"){
    const list=await bucket.list({prefix:"facts/",limit:16,...(state.cursor&&{cursor:state.cursor})});
    for(const obj of list.objects)await applyFact(env,await load(bucket,obj.key),id);
    if(list.truncated)next=summary(state,{cursor:list.cursor});
    else{
      const absent="kind='regular' AND NOT EXISTS (SELECT 1 FROM recovery_folder_inventory i WHERE i.cycle=? AND i.researcher_id=research_folders.researcher_id AND i.id=research_folders.id)";
      await env.DB.batch([env.DB.prepare("UPDATE experiments SET folder_id='folder_default' WHERE (researcher_id,folder_id) IN (SELECT researcher_id,id FROM research_folders WHERE "+absent+")").bind(id),
        env.DB.prepare("DELETE FROM research_folders WHERE "+absent).bind(id)]);
      // Only a one-to-one match between an old tool slot and its independently captured business origin can resolve an unknown key.
      await env.DB.prepare(`WITH candidates AS (
        SELECT c.rowid AS slot,MIN(o.request_id) AS id,MIN(r.receipt) AS receipt FROM restored_chat_inputs c
        JOIN recovery_request_origins o USING(researcher_id,conversation_id,input_id,operation)
        JOIN restored_requests r ON r.researcher_id=o.researcher_id AND r.operation=o.operation AND r.request_id=o.request_id
        WHERE c.request_id LIKE 'unconfirmed-%' AND c.response IS NULL AND r.receipt IS NOT NULL AND
        (SELECT count(*) FROM restored_chat_inputs other WHERE other.researcher_id=c.researcher_id AND other.conversation_id=c.conversation_id AND other.input_id=c.input_id AND other.operation=c.operation)=1
        GROUP BY c.rowid HAVING count(*)=1)
        UPDATE restored_chat_inputs SET request_id=x.id,response=json_object('isError',json('false'),'structuredContent',json(x.receipt),
          'content',json_array(json_object('type','text','text',x.receipt)),'_meta',json_object('current',null))
        FROM candidates x WHERE restored_chat_inputs.rowid=x.slot`).run();
      const heldEvents=await env.DB.prepare("SELECT count(*) AS n FROM recovery_event_holds").first("n");
      const holds=await env.DB.prepare("SELECT count(*) AS n FROM recovery_report_holds").first("n");
      const unknown=await env.DB.prepare("SELECT count(*) AS n FROM restored_chat_inputs WHERE response IS NULL").first("n");
      const done={id,phase:"verified",held_reports:holds,held_events:heldEvents,unconfirmed_calls:unknown};await saveOnce(bucket,cycle(id)+"verified.json",done);next=done;
    }
  }else if(!["draining","paused","verified"].includes(phase))throw Error("Unknown storage recovery phase");
  if(next)await bucket.put(restoreControl,JSON.stringify(next),{onlyIf:{etagMatches:control.etag}});
  return true;
}
