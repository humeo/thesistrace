import assert from "node:assert/strict";
import {test} from "node:test";
import {Hono} from "hono";
import {mountFeedback} from "../feedback.mjs";

test("feedback sends text or a rating, and an unchanged retry uses the same delivery key",async t=>{
  const app=new Hono();
  app.use("*",async(c,next)=>{c.set("actor",{subject:"user_1",email:"owner@example.test"});await next();});
  app.onError((error,c)=>c.json(error.body,error.status??500));
  mountFeedback(app);
  const deliveries=[];
  const delivery=t.mock.method(globalThis,"fetch",async(url,options)=>{
    assert.equal(url,"https://api.resend.com/emails");
    deliveries.push({key:options.headers["Idempotency-Key"],body:JSON.parse(options.body)});
    return new Response(null,{status:deliveries.length===1?503:200});
  });
  const env={RESEND_API_KEY:"fixture",RESEND_FROM_EMAIL:"feedback@example.test"};
  const key=crypto.randomUUID();
  const send=(text,sentiment,request_id=key)=>app.request("/api/workspace/feedback",{
    method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({request_id,text,sentiment}),
  },env);
  assert.equal((await send("  ",null)).status,422);
  assert.equal(delivery.mock.callCount(),0);
  assert.equal((await send("请增加搜索",null)).status,503);
  assert.equal((await send("请增加搜索",null)).status,204);
  assert.deepEqual(deliveries[0],deliveries[1]);
  assert.deepEqual(deliveries[1].body.to,["support@qagentis.com"]);
  assert.match(deliveries[1].body.text,/owner@example\.test/);
  assert.match(deliveries[1].body.text,/请增加搜索/);
  assert.equal((await send("","happy",crypto.randomUUID())).status,204);
  assert.match(deliveries[2].body.text,/很喜欢/);
  assert.notEqual(deliveries[2].key,deliveries[1].key);
});
