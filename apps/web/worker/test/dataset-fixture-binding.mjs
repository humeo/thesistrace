export function fixtureDatasetBinding(bucket,db) {
  return {
    async fetch(url,options) {
      const key=new URL(url).pathname.slice(1);
      if(key==="coverage" && options?.method==="POST"){
        const {refs,decision_from,decision_to,fields,coverage}=JSON.parse(options.body);
        const matches=[];
        for(const ref of refs){
          const manifestKey=await db().prepare("SELECT manifest_key FROM data_versions WHERE data_ref=?").bind(ref).first("manifest_key");
          const manifest=await (await bucket().get(manifestKey))?.json();
          if(!manifest)return Response.json({refs:matches,incomplete:true});
          if(manifest.research_sessions.includes(decision_from) && manifest.research_sessions.includes(decision_to) &&
             fields.every(field=>Object.hasOwn(manifest.fields,field)) &&
             coverage.every(requirement=>covered(manifest,requirement,decision_from)))matches.push(ref);
        }
        return Response.json({refs:matches});
      }
      const file=await bucket().get(key);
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
