import { randomBytes } from 'node:crypto';
import { lstatSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import { isAbsolute, relative, resolve, sep } from 'node:path';
import { parseEnv } from 'node:util';
import { fail } from './errors.mjs';
import { computeDefaults, nodeTokenNames, validateMount, validateProduction } from './production.mjs';

export const root = resolve(import.meta.dirname, '../..');

function computeFile(mode) {
  const filename = mode === 'qualification' ? 'qualification-compute.env' : 'compute.env';
  const file = process.env.THESISTRACE_ENV_FILE ?? '/etc/thesistrace/' + filename;
  if (!file || !isAbsolute(file)) fail('PRODUCTION_ENV_FILE_PATH_INVALID');
  return file;
}

function readPrivateFile(file, compute) {
  let stat;
  try { stat = lstatSync(file); } catch { fail('CONFIG_FILE_MISSING'); }
  if (!stat.isFile() || (stat.mode & 0o777) !== 0o600 || (compute && stat.uid !== 0)) {
    fail(compute ? 'PRODUCTION_ENV_FILE_PERMISSIONS_INVALID' : 'CONFIG_FILE_PERMISSIONS_INVALID');
  }
  if (compute) {
    const path = relative(realpathSync(root), realpathSync(file));
    if (!path.startsWith('..' + sep) && !isAbsolute(path)) fail('PRODUCTION_ENV_FILE_PATH_INVALID');
  }
  try { return readFileSync(file, 'utf8'); } catch { fail('CONFIG_FILE_READ_FAILED'); }
}

function validateTushareToken(token) {
  const name = 'THESISTRACE_TUSHARE_TOKEN';
  if (!token) fail('CONFIG_VALUE_MISSING', name);
  if (token.length < 8 || token.length > 512 || /\s/.test(token) ||
      /^(test-|development-|placeholder|changeme$|dummy$|example$|tushare-test-token$|<.*>$)/i.test(token)) {
    fail('CONFIG_CREDENTIAL_INVALID', name);
  }
  return token;
}

function cleanEnvironment() {
  return Object.fromEntries(Object.entries(process.env).filter(([name]) =>
    !/^(THESISTRACE_|COMPOSE_|BETTER_AUTH_|RESEND_|CREEM_|OPENAI_BASE_URL$)/.test(name)));
}

export function liveTushareEnvironment() {
  const file = resolve(process.env.THESISTRACE_ENV_FILE ?? resolve(root, '.env'));
  const source = readPrivateFile(file, false);
  const entries = source.split(/\r?\n/).filter(line => line.startsWith('THESISTRACE_TUSHARE_TOKEN='));
  if (entries.length > 1) fail('CONFIG_VARIABLE_DUPLICATED', 'THESISTRACE_TUSHARE_TOKEN');
  const value = entries[0]?.slice('THESISTRACE_TUSHARE_TOKEN='.length);
  if (value && /[$#'"]/.test(value)) fail('CONFIG_LITERAL_REQUIRED', 'THESISTRACE_TUSHARE_TOKEN');
  return { ...cleanEnvironment(), THESISTRACE_TUSHARE_TOKEN: validateTushareToken(value) };
}

function deploymentValues(mode) {
  const source = readPrivateFile(computeFile(mode), true);
  const seen = new Set();
  for (const line of source.split('\n')) {
    if (!line.trim() || line.trimStart().startsWith('#')) continue;
    const match = /^([A-Z][A-Z0-9_]*)=(.*)$/.exec(line);
    if (!match) fail('CONFIG_FILE_SYNTAX_INVALID');
    const [, name, value] = match;
    if (!Object.hasOwn(computeDefaults, name)) fail('CONFIG_VARIABLE_UNKNOWN', name);
    if (seen.has(name)) fail('CONFIG_VARIABLE_DUPLICATED', name);
    seen.add(name);
    if (value !== value.trim() || /^["']/.test(value) || /[\r$#\x00]/.test(value)) fail('CONFIG_LITERAL_REQUIRED', name);
  }
  return { ...computeDefaults, ...parseEnv(source) };
}

export function computeEnvironment(mode) {
  const values = deploymentValues(mode);
  delete values.THESISTRACE_TUSHARE_TOKEN;
  validateProduction(values, mode);
  return { ...cleanEnvironment(), ...values };
}

export function marketEnvironment(mode, collect) {
  const values = deploymentValues(mode);
  validateMount(values, mode);
  const environment = {
    ...cleanEnvironment(),
    THESISTRACE_COMPUTE_IMAGE: values.THESISTRACE_COMPUTE_IMAGE,
    THESISTRACE_DATA_VOLUME: values.THESISTRACE_DATA_VOLUME,
  };
  if (collect) environment.THESISTRACE_TUSHARE_TOKEN = validateTushareToken(values.THESISTRACE_TUSHARE_TOKEN);
  return environment;
}

function writePrivateFile(file, values) {
  const contents = Object.entries(values).map(([name, value]) => name + '=' + value).join('\n') + '\n';
  try { writeFileSync(file, contents, { flag: 'wx', mode: 0o600 }); }
  catch (error) { fail(error.code === 'EEXIST' ? 'CONFIG_FILE_ALREADY_EXISTS' : 'CONFIG_FILE_WRITE_FAILED'); }
}

export function initializeWorker() {
  const web = resolve(root, 'apps/web');
  const config = JSON.parse(readFileSync(resolve(web, 'wrangler.jsonc'), 'utf8'));
  const values = Object.fromEntries(config.env.local.secrets.required.map(name => [name, '']));
  values.WORKOS_COOKIE_PASSWORD = randomBytes(32).toString('hex');
  writePrivateFile(resolve(web, '.dev.vars.local'), values);
}

export function initializeCompute(mode) {
  const values = { ...computeDefaults };
  for (const name of nodeTokenNames) values[name] = randomBytes(32).toString('hex');
  if (mode === 'qualification') {
    values.THESISTRACE_ENVIRONMENT = mode;
    values.THESISTRACE_INTERNAL_API_ORIGIN = 'https://qualification.thesistrace.com';
    values.THESISTRACE_S3_BUCKET = 'thesistrace-qualification-research';
  }
  writePrivateFile(computeFile(mode), values);
}
