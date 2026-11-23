import { lstatSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { resolve, relative, sep } from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const web = fileURLToPath(new URL("../", import.meta.url));
const productFile = resolve(web, "wrangler.jsonc");
const qualificationDir = resolve(web, ".wrangler/qualification");
const qualificationFile = resolve(qualificationDir, "wrangler.json");
const product = JSON.parse(readFileSync(productFile,"utf8"));
const usage = "Use qualification-config D1_UUID or deploy qualification|product PRIVATE_SECRETS_JSON";
const [action, target, file, ...extra] = process.argv.slice(2);

function qualificationConfig(id) {
  if (!/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(id) ||
      product.d1_databases.some(db => db.database_id === id)) throw Error("A separate qualification D1 UUID is required");
  const config = structuredClone(product);
  const host = "qualification.thesistrace.com";
  config.name = "thesistrace-qualification";
  config.routes = [{pattern:host,custom_domain:true}];
  config.vars.THESISTRACE_PUBLIC_ORIGIN = "https://" + host;
  config.main = resolve(web, product.main);
  config.assets.directory = resolve(web, product.assets.directory);
  config.$schema = resolve(web, product.$schema);
  config.d1_databases = [{binding:"DB",database_name:"thesistrace-qualification",database_id:id,
    migrations_dir:resolve(web,product.d1_databases[0].migrations_dir)}];
  config.r2_buckets = [{binding:"REPORTS",bucket_name:"thesistrace-qualification-research"},
    {binding:"RECOVERY",bucket_name:"thesistrace-qualification-recovery"}];
  return config;
}

try {
  if (action === "qualification-config" && target && !file) {
    const config = qualificationConfig(target);
    mkdirSync(qualificationDir,{recursive:true});
    writeFileSync(qualificationFile,JSON.stringify(config,null,2)+"\n");
    console.info(qualificationFile);
  } else if (action === "deploy" && ["qualification","product"].includes(target) && file && !extra.length) {
    const configPath = target === "product" ? productFile : qualificationFile;
    const config = JSON.parse(readFileSync(configPath,"utf8"));
    if (target === "qualification" && JSON.stringify(config) !== JSON.stringify(qualificationConfig(config.d1_databases[0].database_id))) {
      throw Error("Qualification bindings differ from the generated configuration");
    }
    const repo = realpathSync(resolve(web,"../.."));
    const stat = lstatSync(file);
    const secretPath = realpathSync(file);
    if (!stat.isFile() || !secretPath.endsWith(".json") || (stat.mode & 0o077) || !relative(repo,secretPath).startsWith(".."+sep)) {
      throw Error("Use a private JSON file outside the checkout, with owner-only access");
    }
    let secrets;
    try { secrets = JSON.parse(readFileSync(secretPath,"utf8")); } catch { throw Error("Secret file must contain valid JSON"); }
    const required = product.secrets.required;
    if (!secrets || Array.isArray(secrets) || typeof secrets !== "object" || Object.keys(secrets).length !== required.length ||
        required.some(name => typeof secrets[name] !== "string" || !secrets[name].trim())) {
      throw Error("Expected bindings: " + required.join(", "));
    }
    if (!/^org_[A-Za-z0-9]+$/.test(secrets.WORKOS_OPERATOR_ORGANIZATION_ID) || secrets.WORKOS_COOKIE_PASSWORD.length < 32) {
      throw Error("Check the selected WorkOS organization ID and cookie key length");
    }
    const run = spawnSync("pnpm",["exec","wrangler","deploy","--config",configPath,"--secrets-file",secretPath],{cwd:web,stdio:"inherit"});
    if (run.error) throw run.error;
    process.exitCode = run.status ?? 1;
  } else throw Error(usage);
} catch (error) {
  console.error(error.message);
  process.exitCode = 2;
}
