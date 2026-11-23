// Operator-only conversion of fingerprint-verified admission commands into current Gateway hashes.
import {readFileSync} from "node:fs";
import {portfolioDependencies} from "../worker/portfolio.mjs";
import {batchIntent} from "../worker/research-batches.mjs";
import {forwardActionHash,forwardStartIntent} from "../worker/forward-tests.mjs";
import {experimentIntent} from "../worker/experiment-intent.mjs";

const requests=JSON.parse(readFileSync(0,"utf8")),hashes=[];
for(const {operation,args} of requests){
  if(operation==="tracking_dependencies"){
    const {warmup,families,dependencies}=portfolioDependencies(args.plan,args.resolved,{...args.manifest,fields:args.manifest.catalog_fields});
    hashes.push({warmup,families:Object.fromEntries(families),dependencies});
  }else if(["refresh_forward_test","stop_forward_test"].includes(operation)){
    hashes.push(await forwardActionHash(args));
  }else if(operation==="run_experiment")hashes.push((await experimentIntent(args)).hash);
  else if(operation==="start_forward_test")hashes.push((await forwardStartIntent(args)).hash);
  else if(operation==="submit_research_batch")hashes.push((await batchIntent(args)).hash);
  else throw Error("Unknown admission operation");
}
process.stdout.write(JSON.stringify(hashes));
