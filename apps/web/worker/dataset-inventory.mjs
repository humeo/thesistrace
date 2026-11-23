import {ResearchError} from "./errors.mjs";

const hash=/^[0-9a-f]{64}$/;
const rawPrefix="data/.operator/market-source-receipts/";
const rawPath=/^[0-9a-f]{64}\/(?:evidence\/sha256|[0-9a-f]{64})\/([0-9a-f]{64})\.json$/;
const invalid=()=>new ResearchError("TEMPORARILY_UNAVAILABLE","Incomplete dataset inventory");

export function datasetKey(type,digest) {
  if(typeof digest!=="string" || !hash.test(digest)) throw invalid();
  return "data/"+type+"/sha256/"+digest.slice(0,2)+"/"+digest+(type==="objects" ? ".parquet":".json");
}

function receiptKey(ref) {
  if(typeof ref?.path!=="string" || rawPath.exec(ref.path)?.[1]!==ref.sha256 || !hash.test(ref.sha256)) throw invalid();
  return rawPrefix+ref.path;
}

export function permittedMember(member) {
  if(member.key.startsWith(rawPrefix)) return member.key===receiptKey({path:member.key.slice(rawPrefix.length),sha256:member.sha256});
  return ["manifests","financial/raw","industry/raw","objects"].some(type=>datasetKey(type,member.sha256)===member.key) ||
    member.key==="data/benchmarks/"+member.sha256+".json";
}

// These are the durable dependencies that readers open by content address. Provenance hashes
// such as data_identity are metadata and do not name files.
export function manifestChildren(document) {
  const required=new Set();
  const add=(type,digest)=>required.add(datasetKey(type,digest));
  for(const family of document.families ?? []) add("manifests",family.manifest_sha256);
  for(const table of document.tables ?? []) add("manifests",table.manifest_sha256);
  for(const file of [...(document.partitions ?? []), ...(document.objects ?? [])]) add("objects",file.sha256);
  for(const entry of document.chunks ?? []) add("manifests",entry.sha256);
  for(const entry of document.entries ?? []) if(entry.batch_sha256) add("financial/raw",entry.batch_sha256);
  for(const value of [document.raw_evidence?.manifest_sha256,document.current_raw_evidence?.manifest_sha256,
    document.source_generation_manifest_sha256,document.source_collection?.prior_candidate_manifest_sha256,document.partitioning?.base_manifest_sha256]) {
    if(value) add("manifests",value);
  }
  for(const field of ["observation_sha256s","collection_evidence_sha256s","discovery_evidence_sha256s"]) {
    for(const digest of document[field] ?? []) add("financial/raw",digest);
  }
  for(const evidence of document.source_evidence ?? []) required.add(receiptKey(evidence));
  return required;
}

export function dailyChildren(document) {
  return (document.pages ?? document.receipts ?? []).map(receiptKey);
}
