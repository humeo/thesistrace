// @vitest-environment happy-dom
import {act} from "react";
import {createRoot} from "react-dom/client";
import {expect,test,vi} from "vitest";
import {useQuery} from "@tanstack/react-query";
import {WorkspaceQueryProvider} from "../shell/WorkspaceQueryProvider";
import {OperatorDataPage} from "./OperatorDataPage";

function ResearchData() {
  const current=useQuery({queryKey:["data-overview"],queryFn:async()=>(await fetch("/api/data")).json()});
  return <output>{current.data?.data_ref}</output>;
}

test.each(["accepted","lost response"])("publishes from the operator page, refreshes the research snapshot and restores focus after %s",async mode=>{
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT",true);
  let receipt:Record<string,unknown>|null=null;
  let posts=0;
  vi.stubGlobal("fetch",async(url:string,options?:RequestInit)=>{
    if(url==="/api/data")return Response.json({data_ref:receipt?"D2":"D1"});
    if(url==="/api/operator/data/status")return Response.json({operations:receipt?[receipt]:[],next_cursor:null,head:{data_ref:receipt?"D2":"D1"}});
    if(url==="/api/operator/data/refreshes/dataset" && options?.method==="POST"){
      posts++;
      const command=JSON.parse(String(options.body));
      expect(Object.keys(command).sort()).toEqual(["as_of","idempotency_key"]);
      receipt={...command,status:"succeeded",data_ref:"D2",stages:{},failure_code:null};
      if(mode==="lost response")throw new TypeError("response lost");
      return Response.json(receipt);
    }
    if(url.startsWith("/api/operator/data/refreshes/dataset?") && receipt) {
      expect(new URL(url,"https://example.test").searchParams.get("idempotency_key")).toBe(receipt.idempotency_key);
      return Response.json(receipt);
    }
    throw Error("Unexpected request "+url);
  });
  const host=document.createElement("div");
  document.body.append(host);
  const root=createRoot(host);
  try {
    await act(async()=>root.render(<WorkspaceQueryProvider researcherId="operator"><OperatorDataPage/><ResearchData/></WorkspaceQueryProvider>));
    await vi.waitFor(()=>expect(host.querySelector("output")?.textContent).toBe("D1"));
    const input=host.querySelector<HTMLInputElement>("#operator-market-as-of")!;
    await act(async()=>{
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value")!.set!.call(input,"2026-08-14");
      input.dispatchEvent(new Event("change",{bubbles:true}));
    });
    const submit=(form:HTMLFormElement)=>act(async()=>{form.dispatchEvent(new Event("submit",{bubbles:true,cancelable:true}));});
    await submit(host.querySelector("form")!);
    await submit(document.querySelector<HTMLFormElement>('[role="dialog"] form')!);
    await vi.waitFor(()=>{
      expect(host.querySelector("output")?.textContent).toBe("D2");
      expect(host.querySelector("article")?.textContent).toContain("succeeded");
      expect(document.activeElement).toBe(host.querySelector('form button[type="submit"]'));
    });
    expect(posts).toBe(1);
  } finally {
    await act(async()=>root.unmount());
    host.remove();
    vi.unstubAllGlobals();
  }
});
