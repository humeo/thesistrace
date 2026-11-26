import {maintenanceObject} from "./recovery-records.mjs";
import {sha256} from "./sha256.mjs";

async function matchesObject(bucket,key,file){
  if(!key || !file?.etag || !Number.isSafeInteger(file.bytes))return false;
  const obj=await bucket.head(key);
  return obj?.etag===file.etag && obj.size===file.bytes;
}

export async function auditReport(env,{index,digest,evidence}){
  const db=env.DB,bucket=env.REPORTS,ref=index.result_ref;
  const row=await db.prepare("SELECT * FROM published_results WHERE result_ref=?").bind(ref).first();
  if(!row || ["researcher_id","owner_kind","owner_id","manifest_key","published_at"].some(k=>row[k]!==index[k]))return false;
  const object=await bucket.get(row.manifest_key);
  if(!object || !digest)return false;
  const raw=await object.arrayBuffer();
  if(await sha256(raw)!==digest)return false;
  let envelope;
  try{envelope=JSON.parse(new TextDecoder().decode(raw));}catch{return false;}
  const {manifest,files,table_files,account_file,checkpoint}=envelope;
  if(manifest?.result_ref!==ref || manifest.owner?.kind!==row.owner_kind ||
    (manifest.owner.experiment_id??manifest.owner.forward_test_id)!==row.owner_id || !Array.isArray(manifest.tables))return false;
  if(row.owner_kind==="experiment"){
    evidence=evidence.map(entry=>entry.table_name==="execution_events" && entry.availability==="available"
      ?{...entry,expires_at:new Date(Date.parse(row.published_at)+7*86400000).toISOString()}:entry);
  }
  const entries=await db.prepare("SELECT evidence_ref,table_name,availability,expires_at,object_key FROM report_evidence WHERE result_ref=? ORDER BY evidence_ref").bind(ref).all();
  if(entries.results.length!==evidence.length)return false;
  for(let i=0;i<evidence.length;i++){
    const original=evidence[i],restored=entries.results[i];
    for(const k of ["evidence_ref","table_name","availability","object_key"])if(restored[k]!==original[k])return false;
  }
  const oldEvidence=new Map(evidence.map(e=>[e.table_name,e]));
  for(const table of manifest.tables){
    const record=oldEvidence.get(table.name);
    if(table.kind==="evidence" && (record?.evidence_ref!==table.evidence_ref || record.availability!==table.availability))return false;
    if(table.availability!=="available" || record?.expires_at && Date.parse(record.expires_at)<=Date.now())continue;
    const file=files?.[table.name],key=table_files?.[table.name];
    if(record && record.object_key!==key || !await matchesObject(bucket,key,file))return false;
    if(file.row_index && !await matchesObject(bucket,file.row_index.key,file.row_index))return false;
  }
  if(account_file && !await matchesObject(bucket,account_file.key,account_file))return false;
  if(checkpoint){
    const published=await db.prepare("SELECT checkpoint_key,checkpoint_etag FROM forward_publications WHERE track_id=? AND result_ref=?").bind(row.owner_id,ref).first();
    if(published?.checkpoint_key!==checkpoint.key || published.checkpoint_etag!==checkpoint.etag || !await matchesObject(bucket,checkpoint.key,checkpoint))return false;
  }
  const writes=evidence.map(e=>db.prepare("UPDATE report_evidence SET expires_at=? WHERE result_ref=? AND evidence_ref=?").bind(e.expires_at,ref,e.evidence_ref));
  writes.push(db.prepare("DELETE FROM recovery_report_holds WHERE result_ref=?").bind(ref));
  await db.batch(writes);
  return true;
}

export async function applyFact(env,fact,cycle){
  const db=env.DB;
  if(fact.type==="origin")await db.prepare("INSERT OR IGNORE INTO recovery_request_origins VALUES(?,?,?,?,?)").bind(fact.owner,String(fact.conversation),fact.input,fact.op,fact.request_id).run();
  if(fact.type==="folder")await db.prepare("INSERT OR IGNORE INTO recovery_folder_inventory VALUES(?,?,?)").bind(cycle,fact.owner,fact.id).run();
  if(fact.type==="report")return auditReport(env,fact);
  if(fact.type==="owner"){
    await db.prepare("INSERT INTO researchers(id,workos_subject) VALUES(?,?) ON CONFLICT DO NOTHING").bind(fact.id,fact.workos_subject).run();
    if(await db.prepare("SELECT workos_subject FROM researchers WHERE id=?").bind(fact.id).first("workos_subject")!==fact.workos_subject)throw Error("Researcher identity conflict");
  }
  if(fact.type==="request"){
    const saved=await db.prepare(`INSERT INTO restored_requests VALUES(?,?,?,?,?,?) ON CONFLICT(researcher_id,operation,request_id)
    DO UPDATE SET receipt=COALESCE(restored_requests.receipt,excluded.receipt) WHERE restored_requests.request_hash=excluded.request_hash AND restored_requests.scopes=excluded.scopes AND (restored_requests.receipt IS NULL OR excluded.receipt IS NULL OR json(restored_requests.receipt)=json(excluded.receipt))`)
    .bind(fact.owner,fact.op,fact.request_id,fact.hash,JSON.stringify(fact.scopes),fact.receipt?JSON.stringify(fact.receipt):null).run();
    if(!saved.meta.changes)throw Error("Conflicting research request proof");
  }
  if(fact.type==="hold")await db.prepare("INSERT OR REPLACE INTO recovery_compute_holds VALUES(?,?)").bind(fact.id,fact.reason).run();
  if(fact.type==="deleted"){
    if(fact.kind==="folder"){
      await db.batch([db.prepare("UPDATE experiments SET folder_id='folder_default' WHERE researcher_id=? AND folder_id=?").bind(fact.owner,fact.id),
        db.prepare("DELETE FROM research_folders WHERE researcher_id=? AND id=? AND kind='regular'").bind(fact.owner,fact.id)]);
    }else if(fact.kind==="forward_test"){
      await db.batch([db.prepare(`UPDATE forward_tests SET deleted_at=COALESCE(deleted_at,strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        state='stopped',revision=revision+1 WHERE researcher_id=? AND id=? AND deleted_at IS NULL`).bind(fact.owner,fact.id),
        db.prepare("UPDATE forward_advances SET state='cancelled' WHERE track_id=(SELECT id FROM forward_tests WHERE researcher_id=? AND id=?) AND state IN ('queued','running','blocked')").bind(fact.owner,fact.id)]);
    }else await db.prepare(`UPDATE experiments SET deleted_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE researcher_id=? AND experiment_id=? AND deleted_at IS NULL`).bind(fact.owner,fact.id).run();
    if(fact.kind==="forward_test")await db.prepare("DELETE FROM tracking_quota_members WHERE researcher_id=? AND forward_test_id=?").bind(fact.owner,fact.id).run();
    await db.prepare("INSERT OR IGNORE INTO recovery_deleted_resources VALUES(?,?,?)").bind(fact.owner,fact.kind,fact.id).run();
  }
  if(fact.type==="state"){
    const query=fact.kind==="experiment"?"SELECT state,result_ref FROM experiments WHERE researcher_id=? AND experiment_id=?":"SELECT state,result_ref FROM forward_tests WHERE researcher_id=? AND id=?";
    const row=await db.prepare(query).bind(fact.owner,fact.id).first();
    if(!row || row.state!==fact.state || row.result_ref!==fact.result_ref)
      await db.prepare("INSERT OR REPLACE INTO recovery_compute_holds VALUES(?,?)").bind(fact.id,"Resource differs from the pre-restore checkpoint").run();
  }
  if(fact.type==="uncertain_event")await db.prepare("INSERT OR IGNORE INTO recovery_event_holds VALUES(?,'Completion admission could not be confirmed')").bind(fact.id).run();
  if(fact.type==="event"){
    const known=await db.prepare("SELECT 1 FROM recovery_event_decisions WHERE event_id=? AND cycle=?").bind(fact.event.event_id,cycle).first();
    if(known)return true;
    const action=fact.record?await maintenanceObject(env,fact.owner,"complete",fact):"held";
    const statements=[db.prepare("INSERT OR REPLACE INTO recovery_event_decisions VALUES(?,?,?,?)").bind(fact.event.event_id,cycle,action,JSON.stringify(fact))];
    if(action==="held" || action==="hold_workspace"){
      statements.push(db.prepare("INSERT OR REPLACE INTO recovery_event_holds VALUES(?,'The original completion destination requires reconciliation')").bind(fact.event.event_id));
      if(action==="hold_workspace")statements.push(db.prepare("INSERT OR REPLACE INTO recovery_pi_holds VALUES(?,'Restored Pi run predates confirmed completion')").bind(fact.owner));
    }else{
      statements.push(db.prepare("DELETE FROM recovery_event_holds WHERE event_id=?").bind(fact.event.event_id));
      const delivery=action==="redeliver"?"delivered_at=NULL,next_delivery=0":"delivered_at=COALESCE(delivered_at,unixepoch())";
      statements.push(db.prepare("UPDATE research_events SET "+delivery+" WHERE event_id=? AND researcher_id=? AND request_id=?").bind(fact.event.event_id,fact.owner,fact.event.request_id));
    }
    await db.batch(statements);
  }
  if(fact.type==="chat"){
    if(fact.request_id.startsWith("unconfirmed-")){
      const prior=await db.prepare("SELECT request_id FROM restored_chat_inputs WHERE researcher_id=? AND conversation_id=? AND input_id=? AND call_id=? AND operation=? AND arguments_hash=? AND response IS NOT NULL")
        .bind(fact.owner,String(fact.conversation),fact.input,fact.call,fact.op,fact.hash).first("request_id");
      if(prior && prior!==fact.request_id)return true;
    }
    const aliases={start_forward_test:"forward.start",refresh_forward_test:"forward.refresh",stop_forward_test:"forward.stop"};
    let result=fact.response;
    if(!result){
      const receipt=await db.prepare("SELECT receipt FROM restored_requests WHERE researcher_id=? AND operation=? AND request_id=?")
        .bind(fact.owner,aliases[fact.op]??fact.op,fact.request_id).first("receipt");
      if(receipt){
        const body=JSON.parse(receipt);result={isError:false,structuredContent:body,content:[{type:"text",text:receipt}]};
        if(fact.op==="cancel_experiment")result._meta={current:await db.prepare("SELECT experiment_id,state,result_ref FROM experiments WHERE researcher_id=? AND experiment_id=? AND deleted_at IS NULL").bind(fact.owner,body.experiment_id).first()};
      }
    }
    const response=result?JSON.stringify(result):null;
    const saved=await db.prepare(`INSERT INTO restored_chat_inputs VALUES(?,?,?,?,?,?,?,?)
      ON CONFLICT(researcher_id,conversation_id,input_id,call_id) DO UPDATE SET response=COALESCE(excluded.response,restored_chat_inputs.response)
      WHERE restored_chat_inputs.arguments_hash=excluded.arguments_hash AND restored_chat_inputs.operation=excluded.operation AND restored_chat_inputs.request_id=excluded.request_id`)
      .bind(fact.owner,String(fact.conversation),fact.input,fact.call,fact.op,fact.hash,fact.request_id,response).run();
    if(!saved.meta.changes)throw Error("Conflicting chat tool proof");
  }
  return true;
}
