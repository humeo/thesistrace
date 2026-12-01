import limits from "../shared/chat-material-limits.json" with {type:"json"};
import { fitImage } from "@earendil-works/pi-durable/images/fit";
import { Buffer } from "node:buffer";
import { bodyLimit } from "hono/body-limit";
import { ResearchError } from "./errors.mjs";
import { bootstrap } from "./reports.mjs";

const prefix = "/api/workspace/chat-materials";
const maxBytes = limits.maxUploadBytes;
let imageProcessor;
const invalid = message => new ResearchError("INVALID_INPUT", message);
const missing = () => new ResearchError("NOT_FOUND", "Chat material was not found");
const key = (owner, id) => "chat-materials/" + owner + "/" + id;
const uuid = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;
const textTypes = {txt:"text/plain", md:"text/markdown", csv:"text/csv", json:"application/json"};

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
  app.post(prefix,bodyLimit({maxSize:maxBytes}),async c => {
    const {researcher_id} = await bootstrap(c.env,c.get("actor").subject);
    const name = c.req.query("name")?.trim();
    if (!name || name.length > 180 || /[\u0000-\u001f/\\]/u.test(name)) throw invalid("Invalid file name");
    const bytes = Buffer.from(await c.req.arrayBuffer());
    if (!bytes.length || bytes.length > maxBytes) throw invalid("Invalid file size");
    const type = fileType(bytes,name), id = crypto.randomUUID();
    if (!type.startsWith("image/") && bytes.length>limits.maxTextBytes) throw new ResearchError("ROW_TOO_LARGE","Text attachment exceeds 256 KB");
    await c.env.REPORTS.put(key(researcher_id,id),bytes,{httpMetadata:{contentType:type}, customMetadata:{name:encodeURIComponent(name)}});
    return c.json({id,name,type,size:bytes.length},201);
  });
  app.get(prefix+"/:id",async c => {
    const {researcher_id} = await bootstrap(c.env,c.get("actor").subject);
    const id = c.req.param("id");
    const object = uuid.test(id) && await c.env.REPORTS.get(key(researcher_id,id));
    if (!object) throw missing();
    const type = object.httpMetadata.contentType;
    return new Response(object.body,{headers:{"Content-Type":type.startsWith("image/") ? type : "text/plain; charset=utf-8",
      "Content-Security-Policy":"default-src 'none'; sandbox","X-Content-Type-Options":"nosniff","Cache-Control":"private, no-store"}});
  });
}

export async function resolveMaterials(env,owner,ids,text) {
  const materials = [], content = text ? [{type:"text",text}] : [];
  let size = 0, textSize = 0;
  for (const id of ids) {
    const object = await env.REPORTS.get(key(owner,id));
    if (!object) throw missing();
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
