import {SignJWT,jwtVerify} from "jose";
import {contentHash} from "./experiment-intent.mjs";
import {ResearchError} from "./errors.mjs";

const bytes=new TextEncoder();

export async function collectionPage(env,subject,name,query,cursor) {
  const identity=await contentHash([subject,name,query]);
  const key=bytes.encode(env.WORKOS_COOKIE_PASSWORD);
  let position=null;
  if (cursor) {
    try {
      const {payload}=await jwtVerify(cursor,key,{audience:"research-page",algorithms:["HS256"]});
      if (payload.sub!==identity || typeof payload.version!=="string" || !Array.isArray(payload.after)) throw Error();
      position=payload;
    } catch {
      throw new ResearchError("INVALID_INPUT","Cursor is invalid for this query","/cursor");
    }
  }
  async function render(pairs,limit,version,build) {
    let count=Math.min(limit,pairs.length);
    for (;;) {
      const more=count<pairs.length;
      const next=more && count ? await new SignJWT({after:pairs[count-1].key,version}).setAudience("research-page")
        .setSubject(identity).setProtectedHeader({alg:"HS256"}).sign(key) : null;
      const page=build(pairs.slice(0,count).map(row=>row.item),next);
      if (bytes.encode(JSON.stringify(page)).length<=32768) return page;
      if (count<=1) throw new ResearchError("ROW_TOO_LARGE","A complete record exceeds the supported page size");
      count--;
    }
  }
  return {position,render};
}
