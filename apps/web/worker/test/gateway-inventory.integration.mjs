import assert from "node:assert/strict";
import {test} from "node:test";
import contract from "../../../core/src/thesistrace/research-api.schema.json" with {type:"json"};
import gateway from "../gateway.mjs";
import {workspaceClient} from "./workspace-client.mjs";

const operations=contract["x-acceptance"];
const ancillary=[
  "GET /api/data","POST /api/researcher/bootstrap","GET /api/billing/usage",
  "GET /api/operator/data/status","POST /api/operator/data/refreshes/dataset",
  "GET /api/operator/data/refreshes/dataset","GET /api/operator/data/refreshes/financial",
  "GET /api/operator/data/refreshes/industry","POST /api/operator/data/refreshes/cancel",
  "POST /api/operator/data/refreshes/retry",
];

test("one Gateway registers all 35 Core operations and publishes the 18 research tools",async t=>{
  const shared=Object.values(operations.operations);
  const owner=Object.values(operations.owner_rest_only);
  assert.equal(shared.length,19);
  assert.equal(owner.length,6);
  const expected=[...shared,...owner].map(route=>route.rest).concat(ancillary).sort();
  const registered=gateway.routes.filter(route=>route.method!=="ALL" && route.path.startsWith("/api/") &&
    !route.path.startsWith("/api/workspace/")).map(route=>route.method+" "+route.path.replace(/:(\w+)/g,"{$1}")).sort();
  assert.deepEqual(registered,expected);

  const {env,restFor,subject,clientFor}=await workspaceClient(t);
  const tools=await clientFor(subject,"research:read research:execute research:cancel tracking:read tracking:execute tracking:stop");
  const published=(await tools.listTools()).tools.map(tool=>tool.name).sort();
  assert.deepEqual(published,[...new Set(shared.map(route=>route.mcp))].sort());
  assert.equal(published.length,18);

  env.WORKOS_OPERATOR_ORGANIZATION_ID="org_qualification";
  const rest=await restFor(subject,{org_id:"org_qualification",permissions:["data:manage"]});
  const reached=[];
  for(const route of registered){
    const [method,template]=route.split(" ");
    const path=template.replace(/\{\w+\}/g,"inventory-probe");
    const response=await rest(path,{method,...(["POST","PATCH"].includes(method) && {body:"{}"})});
    const body=await response.json();
    // A business NOT_FOUND carries an error object. An unmatched route has an empty 404.
    assert.ok(response.ok || body.error?.code,route);
    assert.notEqual(response.status,401,route);
    assert.notEqual(response.status,403,route);
    assert.ok(response.status<500,route+" "+JSON.stringify(body));
    if(method==="DELETE")assert.equal(body.error.code,"INVALID_INPUT",route);
    reached.push({route,status:response.status,code:body.error?.code});
  }
  t.diagnostic(JSON.stringify({core_rest:reached,mcp:published}));
});
