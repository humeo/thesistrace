import { createHash } from 'node:crypto';
import { fail } from './errors.mjs';

const computeIdentities = {
  'research-a': 'THESISTRACE_RESEARCH_NODE_A_TOKEN',
  'research-b': 'THESISTRACE_RESEARCH_NODE_B_TOKEN',
};
export const nodeTokenNames = Object.values(computeIdentities);

export const computeDefaults = {
  THESISTRACE_ENVIRONMENT: 'production',
  THESISTRACE_COMPUTE_IMAGE: '',
  THESISTRACE_DATA_VOLUME: '',
  THESISTRACE_INTERNAL_API_ORIGIN: 'https://thesistrace.com',
  THESISTRACE_S3_ENDPOINT_URL: '',
  THESISTRACE_S3_BUCKET: 'thesistrace-research',
  THESISTRACE_S3_ACCESS_KEY_ID: '',
  THESISTRACE_S3_SECRET_ACCESS_KEY: '',
  THESISTRACE_TUSHARE_TOKEN: '',
  ...Object.fromEntries(nodeTokenNames.map(name => [name, ''])),
};

export function validateMount(values, mode) {
  if (values.THESISTRACE_ENVIRONMENT !== mode) fail('CONFIG_ENVIRONMENT_INVALID', 'THESISTRACE_ENVIRONMENT');
  if (!/(?:@sha256:[a-f0-9]{64}|:[a-f0-9]{7,40})$/.test(values.THESISTRACE_COMPUTE_IMAGE)) {
    fail('PRODUCTION_IMAGE_REVISION_REQUIRED', 'THESISTRACE_COMPUTE_IMAGE');
  }
  if (!/^[a-zA-Z0-9][a-zA-Z0-9_.-]*$/.test(values.THESISTRACE_DATA_VOLUME)) {
    fail('PRODUCTION_DATA_VOLUME_REQUIRED', 'THESISTRACE_DATA_VOLUME');
  }
}

export function validateProduction(values, mode) {
  validateMount(values, mode);
  for (const name of Object.keys(values)) {
    if (!values[name]) fail('CONFIG_VALUE_MISSING', name);
  }
  for (const name of ['THESISTRACE_INTERNAL_API_ORIGIN', 'THESISTRACE_S3_ENDPOINT_URL']) {
    let url;
    try { url = new URL(values[name]); } catch { fail('PRODUCTION_ORIGIN_INVALID', name); }
    if (url.protocol !== 'https:' || values[name] !== url.origin) fail('PRODUCTION_ORIGIN_INVALID', name);
  }
  if (mode === 'qualification' && (values.THESISTRACE_INTERNAL_API_ORIGIN !== 'https://qualification.thesistrace.com' ||
      values.THESISTRACE_S3_BUCKET !== 'thesistrace-qualification-research')) fail('QUALIFICATION_BINDINGS_INVALID');
  const tokens = nodeTokenNames.map(name => values[name]);
  if (tokens.some(token => !/^[A-Za-z0-9._~-]{32,256}$/.test(token)) || new Set(tokens).size !== tokens.length) {
    fail('PRODUCTION_NODE_IDENTITIES_INVALID', ...nodeTokenNames);
  }
}

// Apply both registrations atomically. The NOT NULL constraint rejects a changed
// credential rather than silently replacing the identity of a running executor.
export function nodeRegistrationSql(values) {
  const rows = Object.entries(computeIdentities).map(([id, envName]) => {
    const hash = createHash('sha256').update(values[envName]).digest('hex');
    return "('" + id + "','" + hash + "')";
  });
  return 'INSERT INTO compute_nodes(node_id,token_sha256) VALUES\n' + rows.join(',\n') +
    '\nON CONFLICT(node_id) DO UPDATE SET token_sha256=' +
    'CASE WHEN compute_nodes.token_sha256=excluded.token_sha256 THEN excluded.token_sha256 ELSE NULL END;\n';
}
