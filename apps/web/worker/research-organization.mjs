import {restoredReceipt,witnessDeletion} from "./recovery-records.mjs";
import {validateOwnerCommand} from "./contract.mjs";
import {ResearchError} from "./errors.mjs";
import {contentHash} from "./experiment-intent.mjs";
import {bootstrap} from "./reports.mjs";

function statements(db,owner,op,input) {
  const {request_id,id,name,folder_id,hypothesis}=input;
  const unusedKey="NOT EXISTS(SELECT 1 FROM organization_receipts WHERE researcher_id=? AND operation=? AND request_id=?)";
  const fresh=[owner,op,request_id];
  const existsFolder=id=>db.prepare("SELECT kind FROM research_folders WHERE researcher_id=? AND id=?").bind(owner,id);
  const existsRun=()=>db.prepare("SELECT state FROM experiments WHERE researcher_id=? AND experiment_id=? AND deleted_at IS NULL").bind(owner,id);
  const freeName="NOT EXISTS(SELECT 1 FROM research_folders WHERE researcher_id=? AND name=? COLLATE NOCASE AND id<>?) AND ?<>'默认'";
  const reply=value=>({sql:"SELECT ? AS receipt",args:[JSON.stringify(value)]});
  if(op==="folder_create" || op==="folder_rename"){
    const target=id ?? "folder_"+crypto.randomUUID();
    const write=op==="folder_create"
      ? db.prepare("INSERT INTO research_folders(researcher_id,id,name,kind) SELECT ?,?,?,'regular' WHERE "+freeName+" AND "+unusedKey)
        .bind(owner,target,name,owner,name,target,name,...fresh)
      : db.prepare("UPDATE research_folders SET name=? WHERE researcher_id=? AND id=? AND kind='regular' AND "+freeName+" AND "+unusedKey)
        .bind(name,owner,target,owner,name,target,name,...fresh);
    return {write,read:reply({folder_id:target,name,kind:"regular",request_id}),
      exists:op==="folder_create"?null:existsFolder(id),conflict:"Folder name is reserved, in use, or belongs to a system folder"};
  }
  if(op==="folder_delete"){
    const write=db.prepare(`DELETE FROM research_folders WHERE researcher_id=? AND id=? AND kind='regular' AND
      NOT EXISTS(SELECT 1 FROM experiments WHERE researcher_id=? AND folder_id=?) AND `+unusedKey).bind(owner,id,owner,id,...fresh);
    return {write,read:reply({}),exists:existsFolder(id),conflict:"Only an empty regular folder can be deleted"};
  }
  if(op==="experiment_delete"){
    const write=db.prepare(`UPDATE experiments SET deleted_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),folder_id='folder_default'
      WHERE researcher_id=? AND experiment_id=? AND deleted_at IS NULL AND state IN ('succeeded','failed','cancelled') AND `+unusedKey)
      .bind(owner,id,...fresh);
    return {write,read:reply({}),exists:existsRun(),conflict:"Only a finished experiment can be deleted"};
  }
  const write=db.prepare(`UPDATE experiments SET name=COALESCE(?,name),folder_id=COALESCE(?,folder_id),
    hypothesis=CASE WHEN ? THEN ? ELSE hypothesis END WHERE researcher_id=? AND experiment_id=? AND deleted_at IS NULL
    AND (? IS NULL OR EXISTS(SELECT 1 FROM research_folders WHERE researcher_id=? AND id=?)) AND `+unusedKey)
    .bind(name??null,folder_id??null,Number(Object.hasOwn(input,"hypothesis")),hypothesis??null,owner,id,
      folder_id??null,owner,folder_id??null,...fresh);
  const read={sql:`SELECT json_object('experiment_id',experiment_id,'name',name,'folder_id',folder_id,
    'hypothesis',hypothesis,'request_id',?) AS receipt FROM experiments WHERE researcher_id=? AND experiment_id=?`,
    args:[request_id,owner,id]};
  return {write,read,exists:existsRun(),folder:folder_id?existsFolder(folder_id):null};
}

async function organize(env,actor,op,input){
  if(!actor.owner)throw new ResearchError("FORBIDDEN","Only the owner can organize research records");
  validateOwnerCommand(op,input);
  if(typeof input.name==="string")input={...input,name:input.name.trim()};
  if(input.name?.includes("\0") || input.hypothesis?.includes("\0"))
    throw new ResearchError("INVALID_INPUT","Text cannot contain a null character");
  const {researcher_id:owner}=await bootstrap(env,actor.subject);
  const hash=await contentHash(input);
  const db=env.DB;
  const recovered=await restoredReceipt(db,actor,owner,op,input.request_id,hash);
  if(recovered)return recovered;
  const perform=async()=>{
    const {write,read,exists,folder,conflict}=statements(db,owner,op,input);
    // The affected resource, the original receipt, and the failure diagnosis share one transaction.
    const record=db.prepare(`INSERT INTO organization_receipts
      SELECT ?,?,?,?,receipt FROM (${read.sql}) WHERE changes()=1`);
    const identity=[owner,op,input.request_id];
    const lookup=db.prepare("SELECT request_hash,receipt_json FROM organization_receipts WHERE researcher_id=? AND operation=? AND request_id=?")
      .bind(...identity);
    const results=await db.batch([write,record.bind(...identity,hash,...read.args),lookup,...(exists?[exists]:[]),...(folder?[folder]:[])]);
    const saved=results[2].results[0];
    if(saved){
      if(saved.request_hash!==hash)throw new ResearchError("IDEMPOTENCY_CONFLICT","This key belongs to another command","/request_id");
      return {...JSON.parse(saved.receipt_json),replayed:!results[0].meta.changes};
    }
    if(exists && !results[3].results.length)throw new ResearchError("NOT_FOUND","Research record was not found");
    if(folder && !results.at(-1).results.length)throw new ResearchError("NOT_FOUND","Research folder was not found","/folder_id");
    throw new ResearchError("STATE_CONFLICT",conflict??"Research record could not be organized");
  };
  if(op==="experiment_delete" || op==="folder_delete")return witnessDeletion(env,owner,op==="folder_delete"?"folder":"experiment",input.id,perform);
  return perform();
}

export function mountOrganization(app){
  function handler(op,status){
    return async c=>{
      const id=c.req.param("id");
      let raw;
      if(status===204)raw={id,request_id:c.req.header("Idempotency-Key")??null};
      else{
        raw=await c.req.json().catch(()=>null);
        if(!raw || typeof raw!=="object" || Array.isArray(raw) || Object.hasOwn(raw,"id"))
          throw new ResearchError("INVALID_INPUT","Expected command fields in the request body");
        if(id)raw={...raw,id};
      }
      const receipt=await organize(c.env,c.get("actor"),op,raw);
      return status===204?c.body(null,204):c.json(receipt,status);
    };
  }
  app.post("/api/research-folders",handler("folder_create",201));
  app.patch("/api/research-folders/:id",handler("folder_rename",200));
  app.delete("/api/research-folders/:id",handler("folder_delete",204));
  app.patch("/api/experiments/:id",handler("organize",200));
  app.delete("/api/experiments/:id",handler("experiment_delete",204));
}
