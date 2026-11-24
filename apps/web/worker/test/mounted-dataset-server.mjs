import {spawn} from "node:child_process";
import {once} from "node:events";
import {fileURLToPath} from "node:url";

const root=fileURLToPath(new URL("../../../../",import.meta.url));
const localhostFetch=globalThis.fetch;

export async function mountedDatasetBinding(t,mount) {
  const server=spawn("uv",["run","--project","apps/core","python","-m","thesistrace.entrypoints.dataset_documents","--port","0"],{
    cwd:root,env:{...process.env,THESISTRACE_DATA_MOUNT:mount,PYTHONUNBUFFERED:"1"},stdio:["ignore","ignore","pipe"],
  });
  const exited=once(server,"close");
  t.after(async ()=>{
    server.kill();
    await exited;
  });
  let output="";
  const listen=Promise.withResolvers();
  server.stderr.on("data",chunk=>{
    output+=chunk;
    const address=output.match(/Uvicorn running on (http:\/\/127\.0\.0\.1:\d+)/)?.[1];
    if(address)listen.resolve(address);
  });
  const address=await Promise.race([listen.promise,exited.then(()=>{throw new Error(output);})]);
  return {fetch:(url,options)=>localhostFetch(new URL(new URL(url).pathname,address),{...options,redirect:"error"})};
}
