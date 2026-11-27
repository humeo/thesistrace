import {z} from "zod/v3";
import { ResearchError } from "./errors.mjs";
import { reportTableContracts,validateResponse } from "./contract.mjs";
import {contentHash} from "./experiment-intent.mjs";
import {verifyAttemptTable} from "./report-parts.mjs";

export const missingFile = (message="Attempt files are incomplete or inconsistent") => new ResearchError("TEMPORARILY_UNAVAILABLE",message);

const positionBasis=z.object({
  factor_family:z.string().regex(/^[a-f0-9]{64}$/),
  marks:z.record(z.object({
    session:z.string().date(),factor:z.string().regex(/^\d+(\.\d+)?(e[+-]?\d+)?$/i).refine(value=>Number(value)>0 && Number.isFinite(Number(value))),
  })),
});

export async function verifyOutput(bucket,row,ownerKind,id,ref,prefix){
  const key = prefix + "manifest.json";
  const file = await bucket.get(key);
  if (!file) throw missingFile();
  const { manifest, table_files, files, account_file, checkpoint } = await file.json().catch(()=>null)??{};
  if (!manifest || !table_files || !files || manifest.view !== "manifest" || manifest.result_ref !== ref ||
      manifest.owner?.kind !== ownerKind || manifest.owner[ownerKind==="experiment"?"experiment_id":"forward_test_id"] !== id || manifest.plan_ref !== row.plan_ref ||
      manifest.data_ref !== row.data_ref || manifest.kind !== row.kind || !validateResponse("read_result",manifest)) throw missingFile("The report manifest does not match the experiment");
  const needed=new Set(JSON.parse(row.required_tables).map(t=>t.table));
  const declared=new Set();
  for(const table of manifest.tables){
    const name=table.name;
    if(!needed.has(name) || table.availability!=="available" || declared.has(name) ||
      reportTableContracts[name]?.kind!==table.kind)throw missingFile("A declared table conflicts with the frozen evidence policy");
    declared.add(name);
  }
  if(declared.size!==needed.size ||
    [table_files,files].some(map=>Array.isArray(map) || Object.keys(map).length!==declared.size || Object.keys(map).some(name=>!declared.has(name))))
    throw missingFile("The report does not index exactly the required tables");
  let account=null;
  if(row.kind==="strategy_backtest"){
    if(account_file?.key!==prefix+"account.json" || manifest.account_snapshot?.account_ref!=="account."+ref)throw missingFile();
    const stored=await bucket.get(account_file.key,{onlyIf:{etagMatches:account_file.etag}});
    if(!stored || stored.etag!==account_file.etag || stored.size!==account_file.bytes || typeof stored.json!=="function")throw missingFile();
    const snapshot=await stored.json().catch(()=>null);
    account=snapshot;
    if(snapshot?.data_ref!==row.data_ref || !Array.isArray(snapshot.positions) || !snapshot.account ||
      !positionBasis.safeParse(snapshot.position_basis).success ||
      await contentHash(snapshot.account)!==await contentHash(manifest.account_snapshot))
      throw missingFile("The settled account does not match the published report");
  }else if(account_file || manifest.account_snapshot)throw missingFile("Unexpected account on a factor report");
  const summaryName = row.kind === "factor_evaluation" ? "factor_summary" : "portfolio_summary";
  for (const table of manifest.tables) {
    if(table.kind==="evidence" && (table.evidence_ref!==table.name+"."+ref || !["not_recorded","available"].includes(table.availability)))
      throw missingFile();
    if (table.availability !== "available") continue;
    const tableKey = table_files[table.name];
    if (tableKey !== prefix + table.name + ".json") throw missingFile();
    if(table.name!==summaryName)await verifyAttemptTable(bucket,tableKey,files[table.name],ref,table.name);
  }
  const page=await verifyAttemptTable(bucket,table_files[summaryName],files[summaryName],ref,summaryName,true);
  const metrics = page.rows.map(row => row.values).filter(v => v.reason !== "grouped_result").map(v => ({
    key: { id: v.metric_id, version: v.metric_version, period: { from: v.period_from, to: v.period_to },
      ...(v.horizon_sessions !== undefined && { horizon_sessions: v.horizon_sessions }) },
    unit: v.unit, value: v.value, reason: v.reason,
  }));
  return {key,manifest,metrics,table_files,checkpoint,account};
}
