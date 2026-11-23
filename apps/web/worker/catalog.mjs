import {collectionPage} from "./collection-page.mjs";
import {validateInput} from "./contract.mjs";
import {catalogVersion,readPublishedData} from "./data-versions.mjs";
import {ResearchError} from "./errors.mjs";
import {requireScopes} from "./experiments.mjs";

const source="cn_a_daily";
const compare=(a,b)=>a<b ? -1 : Number(a>b);
const order=(a,b)=>compare(a.kind,b.kind) || compare(a.id,b.id);
const definition=(kind,id,name,summary,coverage)=>({kind,id,name,summary,detail:{definition_ref:id,coverage}});

export async function dataOverview(env,actor) {
  requireScopes(actor,["research:read"]);
  const latest=await env.DB.prepare("SELECT * FROM data_versions ORDER BY published_at DESC,data_ref DESC LIMIT 1").first();
  if (!latest) return {data_ref:null,catalog_ref:null,data_source_ref:source,coverage:null};
  const manifest=await readPublishedData(env,latest);
  return {data_ref:latest.data_ref,catalog_ref:latest.catalog_ref,data_source_ref:source,coverage:manifest.data_coverage};
}

export async function lookupCatalog(env,actor,raw) {
  requireScopes(actor,["research:read"]);
  const {cursor,limit=20,data_ref,catalog_ref,q,ids,kinds,market,frequency}=validateInput("lookup_catalog",raw);
  const term=q?.trim().toLowerCase();
  const page=await collectionPage(env,actor.subject,"catalog",{q:term,ids:ids?.toSorted(),kinds:kinds?.toSorted(),market,frequency},cursor);
  if (data_ref && page.position && data_ref!==page.position.version) throw new ResearchError("INVALID_INPUT","Cursor selects another snapshot","/cursor");
  let selection;
  try { selection=await catalogVersion(env,data_ref ?? page.position?.version,catalog_ref); }
  catch(error) {
    if (page.position && error.body?.error.code==="DATA_REF_UNAVAILABLE") {
      throw new ResearchError("CURSOR_EXPIRED","The pinned data version is no longer available","/cursor");
    }
    throw error;
  }
  const {row,manifest}=selection;
  const file=await env.REPORTS.get("data/catalogs/"+row.catalog_ref+".json");
  const catalog=file && await file.json();
  if (catalog?.catalog_ref!==row.catalog_ref || !Array.isArray(catalog.entries)) {
    throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published field catalog is unavailable");
  }
  const after=page.position?.after;
  const staticEntries=[...catalog.entries,definition("data_source",source,"A股日频数据","Daily research data source.",manifest.data_coverage)];
  if ((!kinds || kinds.includes("dataset")) && (!after || after[0]<="dataset")) {
    // Fetch only the versions that can contribute to this page. The upper bound fixes the catalog in time.
    const filters=["(published_at,data_ref)<=(?,?)","data_ref>?", "instr(lower(data_ref || ' Published research snapshot.'),?)>0"];
    const values=[row.published_at,row.data_ref,after?.[0]==="dataset"?after[1]:"",term ?? ""];
    if (ids) {filters.push("data_ref IN ("+ids.map(()=>"?").join(",")+")");values.push(...ids);}
    const versions=await env.DB.prepare("SELECT * FROM data_versions WHERE "+filters.join(" AND ")+" ORDER BY data_ref LIMIT ?")
      .bind(...values,limit+1).all();
    for (const version of versions.results) {
      const coverage=ids ? (version.data_ref===manifest.data_ref ? manifest : await readPublishedData(env,version)).data_coverage : null;
      staticEntries.push(definition("dataset",version.data_ref,version.data_ref,"Published research snapshot.",coverage));
    }
  }
  const matches=staticEntries.filter(entry=>(!market || market==="CN_A") && (!after || order(entry,{kind:after[0],id:after[1]})>0)
    && (!ids || ids.includes(entry.id)) && (!kinds || kinds.includes(entry.kind))
    && (!term || [entry.id,entry.name,entry.summary].join(" ").toLowerCase().includes(term))).sort(order);
  const pairs=matches.slice(0,limit+1).map(entry=>{
    const {detail,...summary}=entry;
    let item=summary;
    if (ids) item={...summary,detail:entry.kind==="field" ?
      {...detail,coverage:manifest.field_coverage[manifest.fields[entry.id]] ?? null} : detail};
    return {item,key:[entry.kind,entry.id]};
  });
  return page.render(pairs,limit,row.data_ref,(items,next_cursor)=>({view:ids?"detail":"summary",language_version:1,
    market:"CN_A",frequency:"1d",timezone:"Asia/Shanghai",catalog_ref:row.catalog_ref,data_ref:row.data_ref,data_source_ref:source,items,next_cursor}));
}
