import {sha256} from "../sha256.mjs";

const currentKey="fixture-market/current.json";

export async function registerFixtureRelease(bucket,manifestKey,publishedAt=new Date().toISOString()) {
  const bytes=await (await bucket.get(manifestKey)).arrayBuffer();
  const manifest=JSON.parse(new TextDecoder().decode(bytes));
  async function digest(key){return sha256(await (await bucket.get(key)).arrayBuffer());}
  const row={data_ref:manifest.data_ref,catalog_ref:manifest.catalog_ref,generation_sha256:manifest.generation_sha256,
    manifest_key:manifestKey,published_at:publishedAt,admission_sha256:await sha256(bytes),
    catalog_sha256:await digest("data/catalogs/"+manifest.catalog_ref+".json"),
    forward_coverage_sha256:await digest("data/forward-coverage/"+manifest.generation_sha256+".json")};
  await bucket.put(currentKey,JSON.stringify(row));
  return row;
}

export function fixtureDatasetBinding(bucket) {
  return {
    async fetch(url) {
      const key=new URL(url).pathname.slice(1);
      const row=await (await bucket.get(currentKey))?.json();
      if(key==="current")return Response.json(row??null);
      if(key==="current/overview"){
        if(!row)return Response.json(null);
        const bytes=await (await bucket.get(row.manifest_key))?.arrayBuffer();
        if(!bytes || await sha256(bytes)!==row.admission_sha256)return new Response(null,{status:503});
        const manifest=JSON.parse(new TextDecoder().decode(bytes));
        return Response.json({data_ref:row.data_ref,catalog_ref:row.catalog_ref,coverage:manifest.data_coverage,
          fields:manifest.fields,family_coverage:manifest.field_coverage});
      }
      if(!row)return new Response(null,{status:404});
      const keys=[row.manifest_key,"data/catalogs/"+row.catalog_ref+".json",
        ...["forward-coverage","settlement","membership"].map(kind=>"data/"+kind+"/"+row.generation_sha256+".json")];
      if(!keys.includes(key) && !/^data\/(settlement\/marks|membership\/pages)\//.test(key))return new Response(null,{status:404});
      const file=await bucket.get(key);
      return file ? new Response(await file.arrayBuffer(),{headers:{"content-length":String(file.size)}}) : new Response(null,{status:404});
    },
  };
}
