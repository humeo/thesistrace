import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createServer } from "node:http";
import app from "../index.mjs";

// Expose the test's private R2 and Gateway on loopback to the unmodified Contabo clients.
export async function nodeBridge(t, env, {corrupt, observe, beforeGateway,transformUpload,rejectUpload} = {}) {
  const server = createServer(async (req,res) => {
    try {
      const url = new URL(req.url, "http://localhost");
      if (url.pathname.startsWith("/test-bucket/")) {
        const key=decodeURIComponent(url.pathname.slice("/test-bucket/".length));
        if (req.method === "PUT") {
          const chunks=[];
          for await (const chunk of req) chunks.push(chunk);
          const uploaded=Buffer.concat(chunks);
          const existing=req.headers["if-match"];
          if(!existing) assert.equal(req.headers["if-none-match"],"*");
          if (req.headers["content-md5"]) assert.equal(createHash("md5").update(uploaded).digest("base64"),req.headers["content-md5"]);
          if(rejectUpload?.(key)) return res.writeHead(403).end();
          const body=transformUpload?transformUpload(key,uploaded):uploaded;
          const sha256=req.headers["x-amz-meta-sha256"];
          const object=await env.REPORTS.put(key,body,{onlyIf:existing ? {etagMatches:String(existing).replaceAll('"','')} : {etagDoesNotMatch:"*"},customMetadata:sha256 ? {sha256} : {}});
          return res.writeHead(object ? 200 : 412,object ? {ETag:object.httpEtag}:{}).end();
        }
        const object=req.method==="HEAD" ? await env.REPORTS.head(key) : await env.REPORTS.get(key);
        if(!object) return res.writeHead(404).end();
        const headers={"Content-Length":object.size,ETag:object.httpEtag};
        if(object.customMetadata?.sha256) headers["x-amz-meta-sha256"]=object.customMetadata.sha256;
        res.writeHead(200,headers);
        if(req.method==="HEAD") return res.end();
        const bytes=Buffer.from(await object.arrayBuffer());
        if(corrupt?.(key)) bytes[0]^=1;
        return res.end(bytes);
      }
      const chunks=[];
      for await(const chunk of req) chunks.push(chunk);
      const request=new Request("https://product.example"+url.pathname+url.search,{method:req.method,headers:req.headers,
        body:chunks.length ? Buffer.concat(chunks) : undefined});
      const bindings=(await beforeGateway?.(url.pathname)) ?? env;
      const response=await app.fetch(request,bindings);
      if(observe) await observe(url.pathname,response.clone());
      res.writeHead(response.status,Object.fromEntries(response.headers)).end(Buffer.from(await response.arrayBuffer()));
    } catch(error) {res.writeHead(500).end(error.message);}
  });
  await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
  t.after(()=>new Promise(resolve=>server.close(resolve)));
  return "http://127.0.0.1:"+server.address().port;
}
