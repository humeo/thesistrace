import {ResearchError} from "./errors.mjs";

// All callers alias the published_results row as r, including retained reports with no live owner row.
export const visibleOwner=`NOT EXISTS (SELECT 1 FROM recovery_deleted_resources d
  WHERE d.researcher_id=r.researcher_id AND d.kind=r.owner_kind AND d.id=r.owner_id)`;

export async function requireVerifiedReport(db,ref){
  const held=await db.prepare(`SELECT 1 FROM recovery_report_holds WHERE result_ref=?
    UNION ALL SELECT 1 FROM tracking_report_segments last JOIN tracking_report_segments p ON p.series=last.series AND p.seq<=last.seq
    JOIN recovery_report_holds h ON h.result_ref=p.result_ref WHERE last.result_ref=? LIMIT 1`).bind(ref,ref).first();
  if(held)throw new ResearchError("TEMPORARILY_UNAVAILABLE","This published report is awaiting storage reconciliation");
}

export async function requireVerifiedState(db,id){
  if(await db.prepare("SELECT 1 FROM recovery_compute_holds WHERE resource_id=?").bind(id).first())
    throw new ResearchError("TEMPORARILY_UNAVAILABLE","The saved research state is awaiting reconciliation");
}
