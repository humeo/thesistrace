import assert from "node:assert/strict";
import {test} from "node:test";
import {PersonalWorkspace} from "../personal-workspace.mjs";
import {activeSessionActor} from "../chat-authorization.mjs";

test("WorkOS session paging, expiration, revocation and outages control delayed tools",async t=>{
  const subject="user_researcher",sid="session_origin";
  const workspace=Object.assign(Object.create(PersonalWorkspace.prototype),{
    state:{storage:{get:async()=> "owner"}},
    env:{WORKOS_API_KEY:"sk_test_fixture",WORKOS_CLIENT_ID:"client_fixture",
      DB:{prepare:()=>({bind:()=>({first:async()=>subject})})}},
  });
  let status="active",ends=null,expires=Date.now()+60000,returnedUser=subject,down=false;
  t.mock.method(globalThis,"fetch",async input=>{
    const url=new URL(input instanceof Request?input.url:input);
    assert.equal(url.hostname,"api.workos.com");
    assert.equal(url.pathname,"/user_management/users/"+subject+"/sessions");
    if(down)return new Response(null,{status:403});
    const next=url.searchParams.get("after")==="cursor";
    return Response.json({object:"list",data:[{object:"session",id:next?sid:"another",user_id:returnedUser,
      status,ended_at:ends,expires_at:new Date(expires).toISOString()}],list_metadata:{after:next?null:"cursor",before:null}});
  });
  const check=()=>activeSessionActor(workspace,sid);
  assert.deepEqual(await check(),{subject,owner:true,source:"chat"});
  const denied=e=>e.body?.error.code==="FORBIDDEN";
  status="revoked";await assert.rejects(check,denied);
  status="active";ends=new Date().toISOString();await assert.rejects(check,denied);
  ends=null;expires=Date.now()-1;await assert.rejects(check,denied);
  expires=Date.now()+60000;returnedUser="user_other";await assert.rejects(check,denied);
  down=true;await assert.rejects(check,e=>e.body?.error.code==="TEMPORARILY_UNAVAILABLE");
});
