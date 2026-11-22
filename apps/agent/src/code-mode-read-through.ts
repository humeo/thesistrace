import { CODE_MODE_READ_TOOLS } from "./code-mode-activity.js";

type ReadCall = { name: string; input: Record<string, unknown> };
export type CodeModeReadThrough = Readonly<{ kind: "call" | "batch"; calls: ReadCall[] }>;
const reads = new Set<string>(CODE_MODE_READ_TOOLS);

export function codeModeReadThroughBatch(calls: readonly ReadCall[]): string {
  return `const __readThroughs = ${JSON.stringify(calls)};\nreturn await Promise.all([${calls.map(call => `external_${call.name}(${JSON.stringify(call.input)})`).join(",")}]);`;
}

/** Prove only unchanged literal reads; arbitrary programs provide no oracle evidence. */
export function readCodeModeReadThrough(input: unknown): CodeModeReadThrough | undefined {
  if (!input || typeof input !== "object" || !("code" in input) || typeof input.code !== "string"
    || Buffer.byteLength(input.code, "utf8") > 64 * 1024) return undefined;
  const single = /^\s*return\s+await\s+external_([a-z_]+)\((.*)\)\s*;?\s*$/s.exec(input.code);
  try {
    if (single && reads.has(single[1]!)) {
      const args: unknown = JSON.parse(single[2]!);
      return isRecord(args) ? { kind: "call", calls: [{ name: single[1]!, input: args }] } : undefined;
    }
    const batch = /^const __readThroughs = (.+);\n/.exec(input.code);
    if (!batch) return undefined;
    const calls: unknown = JSON.parse(batch[1]!);
    if (!Array.isArray(calls) || !calls.length || !calls.every(call => isRecord(call)
      && typeof call.name === "string" && reads.has(call.name) && isRecord(call.input))) return undefined;
    // Metadata alone cannot prove a call happened. Verify the complete program.
    return codeModeReadThroughBatch(calls) === input.code ? { kind: "batch", calls } : undefined;
  } catch { return undefined; }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** Written by the host after dispatch, outside the program-controlled result. */
export const HOST_READ_REFERENCES = "thesistrace/research-reads";
const resourceId = /^[a-zA-Z0-9][a-zA-Z0-9._~-]{0,127}$/;
export type ResearchReadReference = {
  started?: number; finished?: number;
  experiment_id?: string; batch_id?: string; forward_test_id?: string;
  result_ref?: string; evidence_ref?: string; state?: string; confirmed?: true;
};

export function dispatchedReadReference(name: string, args: unknown): ResearchReadReference | undefined {
  if (!isRecord(args)) return undefined;
  const ref = name === "read_result" ? args.result_ref : name === "read_evidence" ? args.evidence_ref : args.id;
  if (typeof ref !== "string" || !resourceId.test(ref)) return undefined;
  switch (name) {
    case "get_experiment": return { experiment_id: ref };
    case "get_research_batch": return { batch_id: ref };
    case "get_forward_test": return { forward_test_id: ref };
    case "read_result": return { result_ref: ref };
    case "read_evidence": return { evidence_ref: ref };
  }
}

export function confirmReadReference(reference: ResearchReadReference, result: unknown): void {
  if (!isRecord(result)) return;
  if (reference.result_ref && result.result_ref === reference.result_ref) reference.confirmed = true;
  if (reference.experiment_id && result.experiment_id === reference.experiment_id
    && ["queued", "running", "succeeded", "failed", "cancelled", "cancelling"].includes(String(result.state))) {
    reference.state = String(result.state);
  }
  if (reference.forward_test_id && result.forward_test_id === reference.forward_test_id) {
    if (["active", "blocked", "stopped", "stopping"].includes(String(result.state))) reference.state = String(result.state);
    if (typeof result.result_ref === "string" && resourceId.test(result.result_ref)) {
      reference.result_ref = result.result_ref;
    }
  }
}
