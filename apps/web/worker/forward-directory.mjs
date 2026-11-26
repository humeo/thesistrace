import {ResearchError} from "./errors.mjs";
import {requireVerifiedReport,requireVerifiedState,visibleOwner} from "./recovery-visibility.mjs";
import {readResult} from "./reports.mjs";

const notFound=()=>new ResearchError("NOT_FOUND","Tracking report was not found");
const metricsColumns="daily_return,cumulative_return,max_drawdown";

async function directory(c){
  const user=c.get("actor");
  const after=c.req.query("after")??"";
  const result=await c.env.DB.prepare(`SELECT f.id,f.state,n.name,f.first_session,f.decision_through,f.result_ref,
    json_extract(f.last_advance,'$.state') AS advance_state,f.blocked_reason,
    m.result_ref AS indexed_ref,m.daily_return,m.cumulative_return,m.max_drawdown
    FROM forward_tests f JOIN researchers u ON f.researcher_id=u.id JOIN forward_names n ON n.track_id=f.id
    LEFT JOIN forward_report_metrics m ON m.result_ref=f.result_ref AND NOT EXISTS(
      SELECT 1 FROM tracking_report_segments last JOIN tracking_report_segments p ON last.series=p.series AND p.seq<=last.seq
      JOIN recovery_report_holds held ON held.result_ref=p.result_ref WHERE last.result_ref=f.result_ref)
    WHERE u.workos_subject=? AND f.id>? AND f.deleted_at IS NULL
    AND NOT EXISTS(SELECT 1 FROM recovery_compute_holds h WHERE h.resource_id=f.id)
    ORDER BY f.id LIMIT 101`).bind(user.subject,after).all();
  const rows=result.results.slice(0,100);
  const page={items:rows.map(({blocked_reason,...item})=>({...item,blocked_reason:JSON.parse(blocked_reason)})),
    after:result.results.length>100?rows.at(-1).id:null};
  return c.json(page);
}

async function metrics(c){
  const {id,ref}=c.req.param(),actor=c.get("actor"),db=c.env.DB;
  const row=await db.prepare(`SELECT p.decision_through FROM published_results r JOIN researchers u ON u.id=r.researcher_id
    LEFT JOIN forward_tests f ON f.id=r.owner_id LEFT JOIN forward_publications p ON p.result_ref=r.result_ref
    WHERE r.owner_kind='forward_test' AND r.owner_id=? AND u.workos_subject=? AND f.deleted_at IS NULL
    AND r.result_ref=? AND `+visibleOwner).bind(id,actor.subject,ref).first();
  if(!row)throw notFound();
  await requireVerifiedState(db,id);
  await requireVerifiedReport(db,ref);
  const saved=await db.prepare("SELECT "+metricsColumns+" FROM forward_report_metrics WHERE result_ref=?").bind(ref).first();
  if(saved)return c.json(saved);
  const through=row.decision_through??(await readResult(c.env,actor,{result_ref:ref})).last_valued_at?.slice(0,10);
  const [day,summary]=await Promise.all([
    readResult(c.env,actor,{result_ref:ref,table:"portfolio_daily_account",where:{session:through},select:["daily_return"],limit:1}),
    readResult(c.env,actor,{result_ref:ref,table:"portfolio_summary",where:{metric_id:{in:["total_return","max_drawdown"]}},select:["metric_id","value"],limit:2}),
  ]);
  const totals=new Map(summary.rows.map(({values})=>[values.metric_id,values.value]));
  if(day.rows.length!==1 || !totals.has("total_return") || !totals.has("max_drawdown")){
    throw new ResearchError("TEMPORARILY_UNAVAILABLE","Tracking metrics are missing from the published report");
  }
  const values={daily_return:day.rows[0].values.daily_return,cumulative_return:totals.get("total_return"),max_drawdown:totals.get("max_drawdown")};
  await db.prepare("INSERT INTO forward_report_metrics(result_ref,"+metricsColumns+") VALUES(?,?,?,?) ON CONFLICT(result_ref) DO NOTHING")
    .bind(ref,values.daily_return,values.cumulative_return,values.max_drawdown).run();
  return c.json(values);
}

export function mountForwardDirectory(app){
  app.get("/api/workspace/tracks",directory);
  app.get("/api/workspace/tracks/:id/reports/:ref/metrics",metrics);
}
