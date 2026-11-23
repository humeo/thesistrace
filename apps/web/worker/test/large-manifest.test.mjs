import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {test} from "node:test";
import {streamManifest,MiB} from "../large-manifest.mjs";
import {manifestChildren} from "../dataset-inventory.mjs";

test("a wide indicator manifest verifies references in bounded batches, including partition objects",async()=>{
  const digest=value=>createHash("sha256").update(value).digest("hex");
  const observations=Array.from({length:20000},(_,i)=>digest(String(i)));
  const document={family_id:"equity.financial_indicator",schema_contract:"financial-indicator-wide",
    observation_sha256s:observations,collection_evidence_sha256s:[digest("collection")],
    partitions:[{sha256:digest("partition"),instrument_id:"股票一"}],instrument_ids:{"000001.SZ":"股票一"}};
  const bytes=Buffer.from(JSON.stringify(document));
  assert.ok(bytes.length>MiB);
  const source=()=>({body:new Blob([bytes]).stream(),size:bytes.length});
  const members=new Set();
  let batches=0;
  const header=await streamManifest(source(),digest(bytes),async keys=>{
    batches++;
    assert.ok(keys.length<10000);
    for(const key of keys)members.add(key);
  });
  assert.ok(batches>1);
  assert.deepEqual(members,manifestChildren(document));
  assert.deepEqual(header,{family_id:document.family_id,schema_contract:document.schema_contract,collection_evidence_sha256s:1,partitions:1});
  await assert.rejects(streamManifest(source(),"0".repeat(64)),/checksum/);
  await assert.rejects(streamManifest({...source(),size:64*MiB+1},digest(bytes)),/size/);
});
