import {validateInput} from "./contract.mjs";
import {collectionPage} from "./collection-page.mjs";
import {ResearchError} from "./errors.mjs";
import {requireScopes} from "./experiments.mjs";

const lifetime=3600;
export async function listSnapshot(env,actor,resource,query,cursor) {
  const page=await collectionPage(env,actor.subject,resource,query,cursor,lifetime);
  const owner=await env.DB.prepare("SELECT id FROM researchers WHERE workos_subject=?").bind(actor.subject).first("id");
  const version=page.position?.version ?? String(owner ? await env.DB.prepare(
    "SELECT COALESCE(MAX(seq),0) AS seq FROM research_list_revisions WHERE researcher_id=?"
  ).bind(owner).first("seq"):0);
  if(!cursor && owner)await env.DB.prepare("DELETE FROM research_list_revisions WHERE seq IN "+
    "(SELECT seq FROM research_list_revisions WHERE retired_at<unixepoch()-? ORDER BY retired_at LIMIT 128)").bind(lifetime).run();
  return {page,owner,version,after:page.position?.after};
}

const inRevision="h.researcher_id=? AND h.resource=? AND h.seq<=? AND (h.next_seq IS NULL OR h.next_seq>?) "+
  "AND COALESCE(json_extract(h.fields,'$.deleted'),0)=0";
const asPage=(items,next_cursor)=>({items,next_cursor});

export async function listResearchFolders(env,actor,input) {
  requireScopes(actor,["research:read"]);
  validateInput("list_research_folders",input);
  const {page,owner,version,after}=await listSnapshot(env,actor,"folder",{},input.cursor);
  const limit=input.limit??20;
  const sql=`WITH folders AS (
    SELECT h.id AS folder_id,CASE WHEN json_extract(h.fields,'$.kind')='default' THEN '默认' ELSE json_extract(h.fields,'$.name') END AS name,
      json_extract(h.fields,'$.kind') AS kind,
      CASE json_extract(h.fields,'$.kind') WHEN 'default' THEN 0 WHEN 'batch_system' THEN 2 ELSE 1 END AS priority
    FROM research_list_revisions h WHERE ${inRevision} AND (json_extract(h.fields,'$.kind')<>'batch_system' OR EXISTS (
      SELECT 1 FROM research_list_revisions e WHERE e.researcher_id=h.researcher_id AND e.resource='experiment'
      AND e.seq<=? AND (e.next_seq IS NULL OR e.next_seq>?) AND COALESCE(json_extract(e.fields,'$.deleted'),0)=0
      AND json_extract(e.fields,'$.folder_id')=h.id)))
    SELECT * FROM folders ${after?"WHERE (priority,folder_id)>(?,?)":""} ORDER BY priority,folder_id LIMIT ?`;
  const rev=Number(version);
  const {results}=await env.DB.prepare(sql).bind(owner,"folder",rev,rev,rev,rev,...(after??[]),limit+1).all();
  return page.render(results.map(({priority,...item})=>({key:[priority,item.folder_id],item})),limit,version,asPage);
}

function criteria(filters,metric) {
  const conditions=[];
  const args=[];
  function add(sql,...values){conditions.push(sql);args.push(...values);}
  for(const [filter,column] of [["ids","experiment_id"],["kinds","kind"],["states","state"]])
    if(filters[filter])add(column+" IN (SELECT value FROM json_each(?))",JSON.stringify(filters[filter]));
  for(const key of ["data_ref","folder_id"])if(filters[key])add(key+"=?",filters[key]);
  if(filters.q?.includes("\0"))throw new ResearchError("INVALID_INPUT","Invalid search text","/filters/q");
  if(filters.q)add(`(instr(lower(name),lower(?))>0 OR instr(lower(hypothesis),lower(?))>0 OR
    EXISTS(SELECT 1 FROM json_each(signals) s WHERE instr(lower(json_extract(s.value,'$.definition.expression')),lower(?))>0))`,
    filters.q,filters.q,filters.q);
  if(filters.universe_ref)add("EXISTS(SELECT 1 FROM json_each(signals) s WHERE json_extract(s.value,'$.definition.universe_ref')=?)",filters.universe_ref);
  for(const [range,path] of [[filters.decision_period,"/filters/decision_period"],[metric?.key.period,"/metric/key/period"]])
    if(range && range.from>range.to)throw new ResearchError("INVALID_INPUT","Date range is reversed",path);
  if(filters.decision_period)add("json_extract(period,'$.decision_from')<=? AND json_extract(period,'$.decision_to')>=?",
    filters.decision_period.to,filters.decision_period.from);
  return {sql:conditions.length?" WHERE "+conditions.join(" AND "):"",args};
}

function selectedMetric(metric) {
  if(!metric)return {sql:"NULL",args:[]};
  if(metric.min!==undefined && metric.max!==undefined && metric.min>metric.max)
    throw new ResearchError("INVALID_INPUT","Metric bounds are reversed","/metric");
  const key=metric.key;
  const tests=["json_extract(m.value,'$.key.id')=?","json_extract(m.value,'$.key.version')=?",
    "json_extract(m.value,'$.key.horizon_sessions') IS ?","json_type(m.value,'$.value') IN ('integer','real')"];
  const args=[key.id,key.version,key.horizon_sessions??null];
  if(key.period)for(const end of ["from","to"]){tests.push("json_extract(m.value,'$.key.period."+end+"')=?");args.push(key.period[end]);}
  if(metric.min!==undefined){tests.push("json_extract(m.value,'$.value')>=?");args.push(metric.min);}
  if(metric.max!==undefined){tests.push("json_extract(m.value,'$.value')<=?");args.push(metric.max);}
  return {sql:"(SELECT m.value FROM json_each(metrics) m WHERE "+tests.join(" AND ")+" LIMIT 1)",args};
}

export async function listExperiments(env,actor,input,pageNumber) {
  requireScopes(actor,["research:read"]);
  validateInput("list_experiments",input);
  const filters={...input.filters};
  for(const key of ["ids","kinds","states"])if(filters[key])filters[key]=[...filters[key]].sort();
  const metric=input.metric??null;
  const limits=criteria(filters,metric);
  const observation=selectedMetric(metric);
  const select=[...(input.select??["kind","name","created_at","result_ref",...(metric?["metrics"]:[])])].sort();
  const order=input.order_by??{field:metric?"metric":"created_at",direction:"desc"};
  const limit=input.limit??20;
  const {page,owner,version,after}=await listSnapshot(env,actor,pageNumber?"workspace-records":"experiment",{filters,metric,select,order},input.cursor);
  const direction=order.direction==="desc"?"DESC":"ASC";
  const sort=order.field==="metric"?"json_extract(observed,'$.value')":"creation_time";
  const condition=after?.length?"WHERE (sort_value "+(direction==="DESC"?"<":">")+" ? OR (sort_value=? AND experiment_id>?))":"";
  const projection=select.map(key=>{
    if(key!=="metrics")return key;
    return metric?"json_array(json(observed)) AS metrics":
      "(SELECT json_group_array(json(value)) FROM (SELECT value FROM json_each(metrics) ORDER BY key LIMIT 64)) AS metrics";
  });
  const sql=`WITH versions AS (
    SELECT h.id AS experiment_id,json_extract(h.fields,'$.state') AS state,json_extract(h.fields,'$.name') AS name,
      json_extract(h.fields,'$.folder_id') AS folder_id,json_extract(h.fields,'$.hypothesis') AS hypothesis,
      json_extract(h.fields,'$.result_ref') AS result_ref,e.kind,COALESCE(e.created_at,r.published_at) AS created_at,
      COALESCE(e.created_sort_time,r.published_sort_time) AS creation_time,
      json_extract(h.fields,'$.data_ref') AS data_ref,e.plan_ref,e.origin_json AS derived_from,json_extract(e.frozen_json,'$.run.period') AS period,
      json_extract(e.frozen_json,'$.resolved_signals') AS signals,
      CASE WHEN json_extract(h.fields,'$.state')='succeeded' THEN COALESCE(e.metrics_json,'[]') ELSE '[]' END AS metrics
    FROM research_list_revisions h LEFT JOIN experiments e ON e.experiment_id=h.id AND e.researcher_id=h.researcher_id
    LEFT JOIN published_results r ON r.result_ref=json_extract(h.fields,'$.result_ref') AND r.researcher_id=h.researcher_id
    WHERE ${inRevision} AND NOT EXISTS (SELECT 1 FROM recovery_compute_holds q WHERE q.resource_id=h.id)
      AND NOT EXISTS (SELECT 1 FROM recovery_deleted_resources d WHERE d.researcher_id=h.researcher_id AND d.kind='experiment' AND d.id=h.id)),
    observations AS (SELECT *,${observation.sql} AS observed FROM versions${limits.sql}),
    ordered AS (SELECT *,${sort} AS sort_value FROM observations ${metric?"WHERE observed IS NOT NULL":""})`;
  const args=[owner,"experiment",Number(version),Number(version),...observation.args,...limits.args];
  const query=sql+` SELECT experiment_id,state,${projection.join(",")},sort_value FROM ordered ${condition}
    ORDER BY sort_value ${direction},experiment_id ASC LIMIT ?`+(pageNumber?" OFFSET ?":"");
  const list=env.DB.prepare(query).bind(...args,...(after?.length?[after[0],after[0],after[1]]:[]),
    ...(pageNumber?[limit,(pageNumber-1)*limit]:[limit+1]));
  const [rows,count]=pageNumber?await env.DB.batch([list,env.DB.prepare(sql+" SELECT count(*) AS total FROM ordered").bind(...args)]):[await list.all()];
  const pairs=rows.results.map(({sort_value,...item})=>{
    for(const key of ["kind","data_ref","plan_ref","period"])if(item[key]===null)delete item[key];
    for(const key of ["derived_from","period","metrics"])if(typeof item[key]==="string")item[key]=JSON.parse(item[key]);
    return {key:[sort_value,item.experiment_id],item};
  });
  if(pageNumber)return {items:pairs.map(row=>row.item),total:count.results[0].total,snapshot:input.cursor??await page.sign(version,[])};
  return page.render(pairs,limit,version,asPage);
}
