import limits from "../shared/chat-material-limits.json" with {type:"json"};
import { BACKGROUND_CONTEXT as context } from "@earendil-works/chord/context";
import { defineDoc, defineDocFamily } from "@earendil-works/pi-durable";
import { fitImage } from "@earendil-works/pi-durable/images/fit";
import { Buffer } from "node:buffer";
import { ResearchError } from "./errors.mjs";
import { checkpointWhen } from "./pi-documents.mjs";

const draftLifetime = 24 * 60 * 60 * 1000;
const maxBytes = limits.maxUploadBytes;
let imageProcessor;
const invalid = message => new ResearchError("INVALID_INPUT", message);
const missing = () => new ResearchError("NOT_FOUND", "Chat material was not found");
const key = (owner, id) => "chat-materials/" + owner + "/" + id;
const uuid = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;
const textTypes = {txt:"text/plain", md:"text/markdown", csv:"text/csv", json:"application/json"};

const materialDoc = defineDocFamily({
  kind:"workspace.chat-material", version:1, checkpointWhen, scope:"session", family:true,
  initial:() => ({draftUntil:0, families:[]}),
});
const cleanupDoc = defineDoc({
  kind:"workspace.chat-material-cleanup", version:1, checkpointWhen, scope:"session",
  initial:() => ({due:{}}),
});
const available = (material, now) => material && (material.families.length || material.draftUntil > now);
const familyKey = (project, family) => project + "/" + family;

export async function retainChatMaterials(tx, project, family, ids) {
  const scope = familyKey(project,family), now = Date.now();
  const cleanup = await tx.doc(cleanupDoc);
  for (const id of new Set(ids)) {
    const record = await tx.doc(materialDoc,id,null);
    if (!available(record,now)) throw missing();
    if (!record.families.includes(scope)) record.families.push(scope);
    record.draftUntil = 0;
    delete cleanup.due[id];
  }
}

export async function releaseChatMaterials(tx, project, family, ids) {
  if (!ids.size) return;
  const scope = familyKey(project,family);
  const cleanup = await tx.doc(cleanupDoc);
  for (const id of ids) {
    const record = await tx.doc(materialDoc,id,null);
    record.families = record.families.filter(value => value !== scope);
    if (!record.families.length) cleanup.due[id] = 0;
  }
}

function fileType(bytes, name) {
  if (bytes.subarray(0,8).toString("hex") === "89504e470d0a1a0a") return "image/png";
  if (bytes.subarray(0,3).toString("hex") === "ffd8ff") return "image/jpeg";
  if (bytes.toString("ascii",0,4) === "RIFF" && bytes.toString("ascii",8,12) === "WEBP") return "image/webp";
  const type = textTypes[name.split(".").pop()?.toLowerCase()];
  if (typeof type !== "string" || bytes.includes(0)) throw invalid("Unsupported file type");
  try { new TextDecoder("utf-8",{fatal:true}).decode(bytes); } catch { throw invalid("Text files must be UTF-8"); }
  return type;
}

export function mountChatMaterials(app) {
  app.post("/chat-materials",async c => {
    const workspace = c.env.workspace;
    const name = c.req.query("name")?.trim();
    if (!name || name.length > 180 || /[\u0000-\u001f/\\]/u.test(name)) throw invalid("Invalid file name");
    const bytes = Buffer.from(await c.req.arrayBuffer());
    if (!bytes.length || bytes.length > maxBytes) throw invalid("Invalid file size");
    const type = fileType(bytes,name), id = crypto.randomUUID();
    if (!type.startsWith("image/") && bytes.length>limits.maxTextBytes) throw new ResearchError("ROW_TOO_LARGE","Text attachment exceeds 256 KB");
    const deadline = Date.now() + draftLifetime;
    await workspace.harness.commit(async tx => {
      (await tx.doc(materialDoc,id,null)).draftUntil = deadline;
      (await tx.doc(cleanupDoc)).due[id] = deadline;
    },context);
    await workspace.schedule(workspace.harness.wake());
    await workspace.env.REPORTS.put(key(workspace.researcher,id),bytes,{
      httpMetadata:{contentType:type}, customMetadata:{name:encodeURIComponent(name)},
    });
    return c.json({id,name,type,size:bytes.length},201);
  });
  app.get("/chat-materials/:id",async c => {
    const object = await readMaterial(c.env.workspace,c.req.param("id"));
    const type = object.httpMetadata.contentType;
    return new Response(object.body,{headers:{"Content-Type":type.startsWith("image/") ? type : "text/plain; charset=utf-8",
      "Content-Security-Policy":"default-src 'none'; sandbox","X-Content-Type-Options":"nosniff","Cache-Control":"private, no-store"}});
  });
  app.delete("/chat-materials/:id",async c => {
    const id = c.req.param("id");
    if (!uuid.test(id)) throw missing();
    const workspace = c.env.workspace;
    await workspace.arm();
    await workspace.harness.commit(async tx => {
      const record = await tx.doc(materialDoc,id,null);
      if (!record.draftUntil || record.families.length) return;
      record.draftUntil = 0;
      (await tx.doc(cleanupDoc)).due[id] = 0;
    },context);
    await workspace.cleanMaterials();
    return c.body(null,204);
  });
}

async function readMaterial(workspace,id) {
  if (!uuid.test(id)) throw missing();
  const record = await workspace.harness.snapshot(materialDoc,id,context);
  if (!available(record,Date.now())) throw missing();
  const object = await workspace.env.REPORTS.get(key(workspace.researcher,id));
  if (!object) throw missing();
  return object;
}

export async function nextMaterialCleanup(harness) {
  const schedule = await harness.snapshot(cleanupDoc,context);
  let next = Infinity;
  for (const due of Object.values(schedule?.due ?? {})) next = Math.min(next,due);
  return next;
}

export async function cleanChatMaterials(workspace) {
  if (await nextMaterialCleanup(workspace.harness) > Date.now()) return;
  const ids = await workspace.harness.commit(async tx => {
    const pending = await tx.doc(cleanupDoc), now = Date.now();
    const due = Object.keys(pending.due).filter(id => pending.due[id] <= now).slice(0,32);
    for (const id of due) (await tx.doc(materialDoc,id,null)).draftUntil = 0;
    return due;
  },context);
  if (!ids.length) return;
  const owner = await workspace.state.storage.get("researcher");
  await workspace.env.REPORTS.delete(ids.map(id => key(owner,id)));
  await workspace.harness.commit(async tx => {
    const pending = await tx.doc(cleanupDoc);
    for (const id of ids) delete pending.due[id];
  },context);
}

export async function resolveMaterials(workspace,ids,text) {
  const materials = [], content = text ? [{type:"text",text}] : [];
  let size = 0, textSize = 0;
  for (const id of ids) {
    const object = await readMaterial(workspace,id);
    size += object.size;
    if (size > maxBytes) throw invalid("Attachments exceed the combined limit");
    const type = object.httpMetadata.contentType, name = decodeURIComponent(object.customMetadata.name);
    materials.push({id,type,name,size:object.size});
    if (type.startsWith("image/")) {
      const {createCloudflarePhotonImages}=await import("@earendil-works/pi-durable/images/cloudflare");
      imageProcessor ??= createCloudflarePhotonImages();
      const fitted=await fitImage(new Uint8Array(await object.arrayBuffer()),type,
        {maxWidth:2000,maxHeight:2000,maxBytes:Math.floor(limits.modelImageBytes/ids.length)},imageProcessor);
      if(fitted.kind!=="fitted") throw invalid("无法读取图片「"+name+"」，请重新选择图片。");
      content.push(fitted.image);
      for(const note of fitted.notes) content.push({type:"text",text:note});
    } else {
      textSize+=object.size;
      if(textSize>limits.maxTextBytes)throw invalid("文本附件的合计大小超过 256 KB。");
      content.push({type:"text",text:name+"\n"+await object.text()});
    }
  }
  return {materials,content};
}
