import {sha256} from "../sha256.mjs";

const releaseIndex="fixture-market/releases.json";
const compare=(a,b)=>a<b?-1:Number(a>b);
const byPublication=(a,b)=>compare(a.published_at,b.published_at)||compare(a.data_ref,b.data_ref);

async function fixtureReleases(bucket) {
  return await (await bucket.get(releaseIndex))?.json()??[];
}

export async function addFixtureReleases(bucket,rows) {
  const existing=await fixtureReleases(bucket);
  await bucket.put(releaseIndex,JSON.stringify([...existing,...rows]));
}

export async function registerFixtureRelease(bucket,manifestKey,publishedAt=new Date().toISOString()) {
  const bytes=await (await bucket.get(manifestKey)).arrayBuffer();
  const manifest=JSON.parse(new TextDecoder().decode(bytes));
  async function digest(key){return sha256(await (await bucket.get(key)).arrayBuffer());}
  const row={data_ref:manifest.data_ref,catalog_ref:manifest.catalog_ref,manifest_key:manifestKey,published_at:publishedAt,
    admission_sha256:await sha256(bytes),catalog_sha256:await digest("data/catalogs/"+manifest.catalog_ref+".json"),
    forward_coverage_sha256:await digest("data/forward-coverage/"+manifest.generation_sha256+".json")};
  await addFixtureReleases(bucket,[row]);
  return row;
}

export function fixtureDatasetBinding(bucket) {
  return {
    async fetch(url,options) {
      const key=new URL(url).pathname.slice(1);
      if(key==="releases/query" && options?.method==="POST"){
        const query=JSON.parse(options.body),releases=await fixtureReleases(bucket);
        if(query.mode==="resolve"){
          const rows=releases.filter(row=>query.data_ref?row.data_ref===query.data_ref:
            !query.catalog_ref || row.catalog_ref===query.catalog_ref).sort((a,b)=>byPublication(b,a));
          return Response.json({rows:rows.slice(0,1)});
        }
        if(query.mode==="history"){
          const rows=releases.filter(row=>row.catalog_ref===query.catalog_ref && byPublication(row,query.before)<0);
          return Response.json({rows:rows.sort((a,b)=>byPublication(b,a)).slice(0,query.limit)});
        }
        if(query.mode==="catalog"){
          const rows=releases.filter(row=>byPublication(row,query.through)<=0 && row.data_ref>query.after_ref &&
            (!query.ids || query.ids.includes(row.data_ref)) && (row.data_ref+" Published research snapshot.").toLowerCase().includes(query.term));
          return Response.json({rows:rows.sort((a,b)=>compare(a.data_ref,b.data_ref)).slice(0,query.limit)});
        }
        return new Response(null,{status:400});
      }
      if(key==="coverage" && options?.method==="POST"){
        const {refs,decision_from,decision_to,fields,coverage}=JSON.parse(options.body);
        const rows=await fixtureReleases(bucket);
        const matches=[];
        for(const ref of refs){
          const row=rows.find(item=>item.data_ref===ref);
          const manifest=row && await (await bucket.get(row.manifest_key))?.json();
          if(!manifest)return Response.json({refs:matches,incomplete:true});
          if(manifest.research_sessions.includes(decision_from) && manifest.research_sessions.includes(decision_to) &&
             fields.every(field=>Object.hasOwn(manifest.fields,field)) &&
             coverage.every(requirement=>covered(manifest,requirement,decision_from)))matches.push(ref);
        }
        return Response.json({refs:matches});
      }
      const file=await bucket.get(key);
      return file
        ? new Response(await file.arrayBuffer(),{headers:{"content-length":String(file.size)}})
        : new Response(null,{status:404});
    },
  };
}

function covered(manifest,{session,previous_session,warmup,family,history,end},start) {
  if(session)return manifest.research_sessions.includes(session);
  const first=manifest.research_sessions.indexOf(start);
  if(previous_session)return first>0 && manifest.research_sessions[first-1]===previous_session;
  if(warmup!==undefined)return first>=warmup;
  if(first<history)return false;
  const begin=manifest.research_sessions[first-history];
  const bounds=manifest.family_coverage[family],quality=manifest.field_coverage?.[family];
  return bounds && bounds.start<=begin && bounds.end>=end && (!quality ||
    (quality.published_through>=end && !quality.known_gaps.some(g=>g.from<=end && g.to>=begin)));
}
