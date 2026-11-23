import { parser } from "@lezer/python";
import { ResearchError } from "./errors.mjs";
import { SnapshotCoverageError } from "./data-versions.mjs";

const numeric = new Set(["number", "numeric_series", "common_numeric_series"]);
const boolean = new Set(["boolean", "boolean_series", "common_boolean_series"]);
const comparison = new Set(["==", "!=", "<", "<=", ">", ">="]);
const arithmetic = new Set(["+", "-", "*", "/"]);
// Python's integer and floating-point grammars allow underscores only between digits
// (or immediately after a base prefix). A decimal integer with leading zeros must be zero.
const integerToken = /^(?:0(?:_?0)*|[1-9](?:_?\d)*|0[xX](?:_?[\da-fA-F])+|0[bB](?:_?[01])+|0[oO](?:_?[0-7])+)$/;
const floatToken = /^(?:(?:\d(?:_?\d)*)?\.\d(?:_?\d)*(?:[eE][+-]?\d(?:_?\d)*)?|\d(?:_?\d)*[eE][+-]?\d(?:_?\d)*)$/;

function promoted(args, logical) {
  const hasStock = args.some(v => v === "numeric_series" || v === "boolean_series");
  const common = args.some(v => v.startsWith("common_"));
  if (hasStock) return logical ? "boolean_series" : "numeric_series";
  if (common) return logical ? "common_boolean_series" : "common_numeric_series";
  return logical ? "boolean" : "number";
}

function children(node) {
  const items = [];
  for (let child = node.firstChild; child; child = child.nextSibling) {
    if (child.name !== "Comment") items.push(child);
  }
  return items;
}

// Parse the same restricted Python expressions the compute kernel accepts. The
// published catalog supplies field availability and operator arity, types and cost.
export function signalRequirements(source, manifest) {
  const path = "/plan/task/signal/expression";
  function reject(message) { throw new ResearchError("INVALID_PLAN", message, path); }
  const firstLine = source.split(/\r?\n/).find(line => line.trim() && !line.trimStart().startsWith("#"));
  if (/^[ \t]/.test(firstLine ?? "")) reject("Unexpected indentation in signal");
  // Lezer tokenizes Python's valid 2. and 2.e3 as attribute accesses.
  source = source.replace(/(?<![\w.])(\d(?:_?\d)*)\.(?=[eE][+-]?\d|[^\w.]|$)/g, "$1.0");
  const text = node => source.slice(node.from, node.to);
  const tree = parser.parse(source);
  let parentheses=0;
  tree.iterate({ enter(node) {
    if (node.type.isError) reject("Invalid signal syntax");
    if (node.name==="(" && ++parentheses>200) reject("Too many nested parentheses");
    if (node.name===")") parentheses--;
  } });
  const [statement, extra] = children(tree.topNode);
  if (extra || statement?.name !== "ExpressionStatement" || children(statement).length !== 1) reject("Expected one expression");
  const families = new Set(["equity.eod_price"]);
  const fields = new Set();
  const limits = manifest.limits;
  let totalNodes = 0;
  let work = 0;
  let industryWarmup = false;
  function inspect(node, depth) {
    const items = children(node);
    if (depth > limits.depth) reject("Signal exceeds the expression depth limit");
    if (node.name === "ParenthesizedExpression") return inspect(items[1], depth);
    if (++totalNodes > limits.nodes) reject("Signal exceeds the expression node limit");
    work++;
    if (node.name === "Number") {
      const token = text(node);
      const integer = integerToken.test(token);
      if (!integer && !floatToken.test(token)) reject("Invalid numeric literal");
      const literal = token.replaceAll("_", "");
      if (!Number.isFinite(Number(literal))) reject("Expected a finite numeric literal");
      return { type: "number", lookback: 0, integer: integer ? Number(literal) : null };
    }
    if (node.name === "VariableName") {
      const name = text(node).normalize("NFKC");
      if (manifest.catalog_fields && !Object.hasOwn(manifest.catalog_fields,name)) reject("Unknown signal field: "+name);
      if (!Object.hasOwn(manifest.fields, name)) throw new SnapshotCoverageError("Unavailable signal field: " + name,path,name);
      families.add(manifest.fields[name]);
      fields.add(name);
      return { type: "numeric_series", lookback: 0 };
    }
    if (node.name === "UnaryExpression") {
      const op = text(items[0]);
      const arg = inspect(items[1], depth + 1);
      if (!((op === "-" && numeric.has(arg.type)) || (op === "not" && boolean.has(arg.type)))) reject("Invalid unary operator or operand");
      return { type: arg.type, lookback: arg.lookback };
    }
    if (node.name === "BinaryExpression" && items.length === 3) {
      const op = text(items[1]);
      const logical = op === "and" || op === "or";
      if (!(logical || arithmetic.has(op) || comparison.has(op))) reject("Unsupported binary operator");
      const args = [items[0], items[2]].map(child => inspect(child, depth + 1));
      if (!args.every(arg => (logical ? boolean : numeric).has(arg.type))) reject("Invalid binary operands");
      return { type: promoted(args.map(a => a.type), logical || comparison.has(op)), lookback: Math.max(...args.map(a => a.lookback)) };
    }
    if (node.name !== "CallExpression" || items.length !== 2) reject("Unsupported signal expression");
    let callee = items[0];
    while (callee.name === "ParenthesizedExpression") callee = children(callee)[1];
    if (callee.name !== "VariableName") reject("Expected a named signal operator");
    const name = text(callee).normalize("NFKC");
    if (!Object.hasOwn(manifest.operators, name)) reject("Unknown signal operator: " + name);
    const op = manifest.operators[name];
    const argumentsList = children(items[1]).filter(n => !["(", ")", ","].includes(n.name));
    if (argumentsList.length !== op.parameters.length) reject("Incorrect argument count for " + name);
    const args = argumentsList.map(child => inspect(child, depth + 1));
    let window = 0;
    op.parameters.forEach((rule, i) => {
      const arg = args[i];
      switch (rule) {
        case "window":
          if (!Number.isInteger(arg.integer) || arg.integer < 1 || arg.integer > limits.lookback) reject("Window must be an integer in the supported range");
          window = arg.integer;
          break;
        case "industry":
          if (!manifest.industry_codes.includes(String(arg.integer))) reject("Unknown industry code");
          break;
        case "numeric_series": if (arg.type !== "numeric_series") reject("Expected stock numeric series"); break;
        case "temporal_series": if (!["numeric_series", "common_numeric_series"].includes(arg.type)) reject("Expected numeric series"); break;
        case "numeric": if (!numeric.has(arg.type)) reject("Expected numeric argument"); break;
        case "boolean": if (!boolean.has(arg.type)) reject("Expected Boolean argument"); break;
        case "value": break;
        default: reject("Invalid operator parameter rule");
      }
    });
    if (op.result === "common_series") {
      fields.add("close");
      if (!Object.hasOwn(manifest.fields, "close")) throw new SnapshotCoverageError("Common input needs adjusted close",path);
      if (manifest.common_inputs[name].industry) { industryWarmup = true; families.add("equity.industry_membership"); }
      work += limits.common_work - 1 - args.length;
      return { type: "common_numeric_series", lookback: 1 };
    }
    const types = args.map(arg => arg.type);
    let result = op.result === "numeric_series" ? "numeric_series" : types[0];
    if (op.result === "conditional") {
      if (boolean.has(types[1]) !== boolean.has(types[2])) reject("Conditional branches require matching types");
      result = promoted(types, boolean.has(types[1]));
    }
    work += op.base_work + op.window_work * window - 1;
    const lookback = Math.max(0, ...args.map(arg => arg.lookback));
    return { type: result, lookback: lookback + (op.lookback === "historical" ? window : op.lookback === "rolling" ? window - 1 : 0) };
  }
  const root = inspect(statement.firstChild, 1);
  if (root.type !== "numeric_series") reject("A factor must produce a numeric series for stocks");
  if (root.lookback > limits.lookback || work > limits.work) reject("Signal exceeds the published computation limits");
  return { lookback: root.lookback, families, fields, industryWarmup };
}
