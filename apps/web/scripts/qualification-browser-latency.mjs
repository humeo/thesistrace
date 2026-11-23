import {chromium} from "@playwright/test";
import {readFileSync,writeSync} from "node:fs";

export async function measureBrowserSamples({input,report,first,second,count,origin}) {
  if (location.origin !== origin) throw Error("Wrong workspace origin");
  async function timed(path, options, expected) {
    const start = performance.now();
    const response = await fetch(path,{...options,cache:"no-store",redirect:"error"});
    if (response.status !== expected) throw Error(path + " returned HTTP " + response.status);
    const value = await response.json();
    return {ms:performance.now()-start,value};
  }
  async function checkLoad() {
    const checks = await Promise.all([first,second].map(id => timed("/api/experiments/"+id, {}, 200)));
    if (checks.some(({value}) => value.kind !== "strategy_backtest" || value.state !== "running")) {
      throw Error("Two distinct running backtests must span every retained measurement");
    }
  }
  const samples = [];
  const startUtc = new Date().toISOString();
  await checkLoad();
  for (let i=0; i<count; i++) {
    const requestId = crypto.randomUUID();
    await globalThis.recordQualificationReceipt({event:"submitting",request_id:requestId});
    const [submission,read] = await Promise.allSettled([
      timed("/api/experiments",{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({...input,request_id:requestId})},202).then(async response=>{
          await globalThis.recordQualificationReceipt({event:"accepted",request_id:requestId,experiment_id:response.value.experiment_id});
          return response;
        }),
      timed("/api/results/"+report,{},200),
    ]);
    if (submission.status === "rejected") throw submission.reason;
    if (read.status === "rejected") throw read.reason;
    const response=submission.value;
    if (read.value.value.result_ref !== report || !response.value.experiment_id || response.value.request_id !== requestId) {
      throw Error("Unexpected experiment or published report in the response");
    }
    await checkLoad();
    samples.push({request_id:requestId,experiment:response.value.experiment_id,submit_ms:response.ms,report_ms:read.value.ms});
  }
  function p95(field) {
    const sorted = samples.map(row => row[field]).sort((a,b)=>a-b);
    return sorted[Math.ceil(sorted.length*0.95)-1];
  }
  return {start_utc:startUtc,end_utc:new Date().toISOString(),origin,report,background_backtests:[first,second],
    concurrent_browser_requests:2,sample_count:samples.length,submit_p95_ms:p95("submit_ms"),read_p95_ms:p95("report_ms"),samples};
}

if (import.meta.main) {
  const origin = "https://qualification.thesistrace.com";
  const [inputFile, report, first, second, countText, ...extra] = process.argv.slice(2);
  const count = Number(countText);
  const ids = [report, first, second];
  if (!inputFile || ids.some(id => !/^[A-Za-z0-9._~-]+$/.test(id ?? "")) || first === second ||
      !Number.isSafeInteger(count) || count < 1 || count > 100 || extra.length) {
    throw Error("Expected strategy-request.json report_id running_backtest_A running_backtest_B sample_count (1..100)");
  }
  const input = JSON.parse(readFileSync(inputFile, "utf8"));
  if (input.plan?.task?.kind !== "strategy_backtest") throw Error("Expected an inline strategy_backtest plan");
  const browser = await chromium.launch({headless:false});
  try {
    const page = await browser.newPage({viewport:{width:1440,height:900}});
    await page.goto(origin + "/auth/login?page=workspace");
    console.error("Sign in to the qualification workspace in the opened browser.");
    await page.waitForURL(url => url.origin === origin && url.pathname === "/workspace", {timeout:300_000});
    await page.exposeFunction("recordQualificationReceipt", ({event,request_id,experiment_id}) => {
      writeSync(1,JSON.stringify({event,request_id,experiment_id})+"\n");
    });
    const evidence = await page.evaluate(measureBrowserSamples,{input,report,first,second,count,origin});
    console.log(JSON.stringify({event:"browser_samples",...evidence}));
  } finally {
    await browser.close();
  }
}
