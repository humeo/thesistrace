import {expect, test} from "@playwright/test";
// @ts-expect-error The qualification command also runs directly in Node.
import {measureBrowserSamples} from "../scripts/qualification-browser-latency.mjs";

test("the load probe measures accepted submissions and discards a run whose background backtests finish",async ({page})=>{
  const origin = "https://qualification.thesistrace.com";
  type Receipt = {event:string, request_id:string, experiment_id?:string};
  const receipts:Receipt[]=[];
  await page.exposeFunction("recordQualificationReceipt", (receipt:Receipt)=>{receipts.push(receipt);});
  let reportStatus=200;
  let ended = false;
  let submitted = 0;
  await page.route(origin+"/**",async route=>{
    const path = new URL(route.request().url()).pathname;
    if (path === "/") return route.fulfill({contentType:"text/html",body:"<title>Qualification</title>"});
    if (path === "/api/experiments") {
      submitted += 1;
      return route.fulfill({status:202,json:{experiment_id:"new-"+submitted,request_id:route.request().postDataJSON().request_id}});
    }
    if (path === "/api/results/R1") return route.fulfill({status:reportStatus,json:{result_ref:"R1"}});
    return route.fulfill({json:{state:ended?"succeeded":"running",kind:"strategy_backtest"}});
  });
  await page.goto(origin);
  const args = {input:{},report:"R1",first:"background-1",second:"background-2",origin,count:3};
  const result = await page.evaluate(measureBrowserSamples,args) as {
    sample_count:number; submit_p95_ms:number; read_p95_ms:number;
    samples:Array<{submit_ms:number,report_ms:number}>;
  };
  expect(result.sample_count).toBe(3);
  expect(result.submit_p95_ms).toBe(Math.max(...result.samples.map(row=>row.submit_ms)));
  expect(result.read_p95_ms).toBe(Math.max(...result.samples.map(row=>row.report_ms)));
  ended = true;
  await expect(page.evaluate(measureBrowserSamples,args)).rejects.toThrow("Two distinct running backtests");
  expect(submitted).toBe(3);
  ended=false; reportStatus=503;
  await expect(page.evaluate(measureBrowserSamples,args)).rejects.toThrow("503");
  expect(receipts.at(-1)).toEqual({event:"accepted",request_id:receipts.at(-2)?.request_id,experiment_id:"new-4"});
});
