import {z} from "zod/v3";
import {collectionPage} from "./collection-page.mjs";
import {dataOverview} from "./catalog.mjs";
import {ResearchError} from "./errors.mjs";

const timestamp=z.string().datetime({offset:true}).transform(value=>new Date(value).toISOString());
export const datasetRequestKey=z.string().min(1).max(512).refine(value=>value.trim()===value);
const submit=z.object({as_of:timestamp,idempotency_key:datasetRequestKey}).strict();
const action=z.object({kind:z.literal("dataset"),target:timestamp,source_idempotency_key:datasetRequestKey}).strict();
const retry=action.extend({new_idempotency_key:datasetRequestKey}).refine(v=>v.new_idempotency_key!==v.source_idempotency_key);
const familyQuery=z.object({idempotency_key:datasetRequestKey,observation_through_session:z.string().date()}).strict();
const statusQuery=z.object({cursor:z.string().max(2048).optional()}).strict();
const modified="strftime('%Y-%m-%dT%H:%M:%fZ','now')";
const conflict=()=>new ResearchError("IDEMPOTENCY_CONFLICT","The key refers to a different update");
const missing=()=>new ResearchError("NOT_FOUND","Data refresh was not found");

function parse(schema, value) {
  const parsed=schema.safeParse(value);
  if(!parsed.success) throw new ResearchError("INVALID_INPUT","Invalid data maintenance request");
  return parsed.data;
}

function detail(row) {
  const stages=JSON.parse(row.stages_json);
  return {
    idempotency_key:row.idempotency_key,kind:"dataset",as_of:row.as_of,status:row.status,
    attempt_count:row.attempt_count,phase:row.phase,completed_stages:Object.keys(stages).filter(k=>stages[k].status==="succeeded"),
    stages,data_ref:row.published_ref,base_ref:row.base_ref,failure_code:row.failure_code,outcome:row.outcome,
    retry_of:row.retry_of,created_at:row.created_at,updated_at:row.updated_at,
  };
}

async function get(db,id,target) {
  const row=await db.prepare("SELECT * FROM dataset_refreshes WHERE idempotency_key=?").bind(id).first();
  if(!row) throw missing();
  if(target && row.as_of!==target) throw conflict();
  return row;
}

async function accept(db,actor,id,target,source=null) {
  const row=await db.prepare(`INSERT INTO dataset_refreshes(idempotency_key,as_of,requested_by,retry_of)
    VALUES(?,?,?,?) ON CONFLICT(idempotency_key) DO NOTHING RETURNING *`)
    .bind(id,target,actor.subject,source).first() ?? await get(db,id,target);
  if(row.retry_of!==source) throw conflict();
  return detail(row);
}

export function mountDataOperations(app) {
  const root="/api/operator/data";
  const base=root+"/refreshes";
  app.use(root+"/*",async(c,next)=>{
    if(!c.get("actor").dataOperator) throw new ResearchError("FORBIDDEN","Data maintenance permission is required");
    return next();
  });
  app.get(root+"/status",async c=>{
    const {cursor}=parse(statusQuery,c.req.query());
    const actor=c.get("actor");
    const head=await dataOverview(c.env,actor);
    const page=await collectionPage(c.env,actor.subject,"dataset_refreshes",{},cursor);
    const [at,id]=page.position?.after ?? [null,null];
    const rows=await c.env.DB.prepare(`SELECT * FROM dataset_refreshes WHERE (? IS NULL OR (created_at,idempotency_key)<(?,?))
      ORDER BY created_at DESC,idempotency_key DESC LIMIT 51`).bind(at,at,id).all();
    const pairs=rows.results.map(row=>({item:detail(row),key:[row.created_at,row.idempotency_key]}));
    return c.json(await page.render(pairs,50,"dataset_refreshes",(operations,next_cursor)=>({head,operations,next_cursor})));
  });
  app.post(base+"/dataset",async c=>{
    const command=parse(submit,await c.req.json().catch(()=>null));
    return c.json(await accept(c.env.DB,c.get("actor"),command.idempotency_key,command.as_of),202);
  });
  app.get(base+"/dataset",async c=>{
    const query=parse(submit,c.req.query());
    return c.json(detail(await get(c.env.DB,query.idempotency_key,query.as_of)));
  });
  for(const family of ["financial","industry"]) app.get(base+"/"+family,async c=>{
    const query=parse(familyQuery,c.req.query());
    const row=await get(c.env.DB,query.idempotency_key);
    const stage=JSON.parse(row.stages_json)[family];
    if(!stage) throw missing();
    if(stage.observation_through_session!==query.observation_through_session) throw conflict();
    return c.json({...stage,idempotency_key:row.idempotency_key,kind:family});
  });
  app.post(base+"/cancel",async c=>{
    const cmd=parse(action,await c.req.json().catch(()=>null));
    const row=await c.env.DB.prepare(`UPDATE dataset_refreshes SET status='cancelled',updated_at=${modified}
      WHERE idempotency_key=? AND as_of=? AND status IN ('accepted','running') RETURNING *`)
      .bind(cmd.source_idempotency_key,cmd.target).first() ?? await get(c.env.DB,cmd.source_idempotency_key,cmd.target);
    if(row.status!=="cancelled") throw new ResearchError("STATE_CONFLICT","Data refresh has already finished");
    return c.json(detail(row));
  });
  app.post(base+"/retry",async c=>{
    const cmd=parse(retry,await c.req.json().catch(()=>null));
    const source=await get(c.env.DB,cmd.source_idempotency_key,cmd.target);
    if(!["failed","cancelled"].includes(source.status)) throw new ResearchError("STATE_CONFLICT","Only a failed or cancelled update can be retried");
    return c.json(await accept(c.env.DB,c.get("actor"),cmd.new_idempotency_key,cmd.target,source.idempotency_key),202);
  });
}
