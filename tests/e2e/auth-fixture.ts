import { serveTurnstile } from "../fixtures/turnstile";
import { expect, test as base, type Locator, type Page } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";

export type AuthenticatedResearcher = Readonly<{
  cookie: string;
  email: string;
  id: string;
}>;

export const securityTest = base.extend<{ cspGuard: void }>({
  cspGuard: [async ({ page }, use) => {
    resetAuthRateLimits();
    await serveTurnstile(page);
    const violations: Array<Readonly<{
      blockedResource: string;
      columnNumber: number;
      directive: string;
      lineNumber: number;
      sourcePath: string;
    }>> = [];
    await page.exposeFunction(
      "__thesistraceRecordCspViolation",
      (violation: unknown) => {
        if (
          typeof violation === "object"
          && violation !== null
          && "directive" in violation
        ) {
          violations.push(violation as (typeof violations)[number]);
          return;
        }
        violations.push({
          blockedResource: "invalid",
          columnNumber: 0,
          directive: "invalid",
          lineNumber: 0,
          sourcePath: "invalid",
        });
      },
    );
    await page.addInitScript(() => {
      window.addEventListener("securitypolicyviolation", (event) => {
        const record = (window as unknown as {
          __thesistraceRecordCspViolation: (violation: {
            blockedResource: string;
            columnNumber: number;
            directive: string;
            lineNumber: number;
            sourcePath: string;
          }) => Promise<void>;
        }).__thesistraceRecordCspViolation;
        const resourcePath = (value: string): string => {
          if (!value || !value.includes(":")) return value;
          try {
            return new URL(value, window.location.href).pathname;
          } catch {
            return "invalid";
          }
        };
        void record({
          blockedResource: resourcePath(event.blockedURI),
          columnNumber: event.columnNumber,
          directive: event.effectiveDirective,
          lineNumber: event.lineNumber,
          sourcePath: resourcePath(event.sourceFile),
        });
      });
    });
    await use();
    expect(violations).toEqual([]);
  }, { auto: true }],
});

export const test = securityTest.extend<{ researcher: AuthenticatedResearcher }>({
  researcher: [async ({ page }, use, testInfo) => {
    const setupStarted = performance.now();
    const suffix = createHash("sha256").update(testInfo.testId).digest("hex").slice(0, 16);
    const researcher = await createResearcher(page, `browser-core-${suffix}@example.test`);
    const bootstrap = await page.request.post("/api/researcher/bootstrap", {
      data: {},
      headers: sameOriginHeaders(),
    });
    expect(bootstrap.status()).toBe(200);
    expect(await bootstrap.json()).toMatchObject({ researcher_id: researcher.id });
    await openDataOverview(page);
    testInfo.annotations.push({ type: "researcher-setup-ms",
      description: String(Math.round(performance.now() - setupStarted)) });
    await use(researcher);
  // Infrastructure preparation has its own budget; interaction keeps the test timeout.
  }, { auto: true, timeout: 60_000 }],
});

export { expect };

export async function openDataOverview(page: Page): Promise<void> {
  // Cold navigation includes Auth, capability, and Researcher bootstrap before
  // the snapshot request starts. Its catalog and availability share one Head.
  const [overview] = await Promise.all([
    page.waitForResponse((response) => (
      new URL(response.url()).pathname === "/api/data"
      && response.request().method() === "GET"
    )),
    page.goto("/data"),
  ]);
  expect(overview.status(), "Data overview request").toBe(200);
  const snapshot = await overview.json();
  expect(snapshot.catalog.fields.length, "Data snapshot field catalog").toBeGreaterThan(0);
  await expect(page.getByRole("heading", { name: "Data", exact: true })).toBeVisible();
}

export async function createResearcher(
  page: Page,
  email: string,
): Promise<AuthenticatedResearcher> {
  const ipSuffix = Number.parseInt(
    createHash("sha256").update(email).digest("hex").slice(0, 2),
    16,
  ) || 1;
  const provisioned = authFixtureRequest("/__test/provision-session", {
    client_ip: `198.51.100.${ipSuffix}`,
    email,
  });
  if (
    !isRecord(provisioned)
    || typeof provisioned.cookie !== "string"
    || typeof provisioned.researcher_id !== "string"
  ) throw new Error("Private Auth test provisioning returned an invalid result");
  await restoreResearcherSession(page, {
    cookie: provisioned.cookie,
    email,
    id: provisioned.researcher_id,
  });
  return { cookie: provisioned.cookie, email, id: provisioned.researcher_id };
}

export async function restoreResearcherSession(
  page: Page,
  researcher: AuthenticatedResearcher,
): Promise<void> {
  const cookies = researcher.cookie.split("; ").map((pair) => {
    const separator = pair.indexOf("=");
    if (separator <= 0) throw new Error("Private Auth test provisioning returned an invalid Cookie");
    return {
      name: pair.slice(0, separator),
      value: pair.slice(separator + 1),
      url: requiredEnvironment("THESISTRACE_TEST_WEB_ORIGIN"),
    };
  });
  await page.context().addCookies(cookies);
}

export async function emailCode(email: string): Promise<string> {
  const deadline = Date.now() + 5_000;
  while (Date.now() < deadline) {
    const payload = requestResendFixture("GET");
    if (!isRecord(payload) || !Array.isArray(payload.emails)) throw new Error("Invalid mail fixture");
    for (const candidate of [...payload.emails].reverse()) {
      if (!isRecord(candidate) || !Array.isArray(candidate.to) || !candidate.to.includes(email) || typeof candidate.text !== "string") continue;
      const code = candidate.text.match(/\b[0-9]{6}\b/);
      if (code) return code[0];
    }
    await new Promise<void>((resolve) => setTimeout(resolve, 50));
  }
  throw new Error("Verification code was not delivered");
}

export async function requestOperatorCode(page: Page): Promise<string> {
  const sessionResponse = await page.request.get("/api/auth/get-session");
  const session = await sessionResponse.json();
  const send = () => page.request.post("/api/auth/operator/proofs/send-code", { data: {}, headers: sameOriginHeaders() });
  let sent = await send();
  if (sent.status() === 429) {
    expect(await sent.json()).toEqual({ code: "RATE_LIMITED" });
    const retryAfterSeconds = Number(sent.headers()["retry-after"]);
    expect(Number.isInteger(retryAfterSeconds)).toBe(true);
    expect(retryAfterSeconds).toBeGreaterThan(0);
    expect(retryAfterSeconds).toBeLessThanOrEqual(60);
    // Respect the server's fixed rate window; never change the isolated Auth limit.
    await new Promise((resolve) => setTimeout(resolve, retryAfterSeconds * 1_000));
    sent = await send();
  }
  expect(sent.status()).toBe(200);
  return emailCode(session.user.email);
}

export async function fillOperatorCode(input: Locator, invalid?: string): Promise<void> {
  const valid = await requestOperatorCode(input.page());
  await input.fill(invalid ? (valid === "000000" ? "111111" : "000000") : valid);
}

function requestResendFixture(method: "DELETE" | "GET"): unknown {
  return authFixtureRequest("/__test/resend-emails", { method });
}

export function runAuthOperator(...args: string[]): unknown {
  return authFixtureRequest("/__test/operator", { args });
}

export function seedOperatorDirectory(): void {
  const result = authFixtureRequest("/__test/seed-operator-directory", {});
  if (
    !isRecord(result)
    || result.researchers !== 55
    || result.status !== "seeded"
  ) {
    throw new Error("Private Auth Operator directory fixture returned an invalid result");
  }
}

export function resetAuthRateLimits(): void {
  const result = authFixtureRequest("/__test/reset-rate-limits", {});
  if (!isRecord(result) || result.status !== "reset") {
    throw new Error("Private Auth rate-limit fixture returned an invalid result");
  }
}

function authFixtureRequest(path: string, body: Record<string, unknown>): unknown {
  const origin = requiredEnvironment("THESISTRACE_TEST_AUTH_FIXTURE_ORIGIN");
  let output: string;
  try {
    output = execFileSync(
      "curl",
      [
        "--fail",
        "--silent",
        "--show-error",
        "--connect-timeout",
        "2",
        "--max-time",
        "60",
        "--header",
        "content-type: application/json",
        "--request",
        "POST",
        "--data-binary",
        "@-",
        `${origin}${path}`,
      ],
      {
        encoding: "utf8",
        input: JSON.stringify(body),
        killSignal: "SIGKILL",
        maxBuffer: 8 * 1024 * 1024,
        stdio: ["pipe", "pipe", "pipe"],
        timeout: 65_000,
      },
    );
  } catch (failure) {
    const record = isRecord(failure) ? failure : {};
    const stderr = typeof record.stderr === "string"
      ? record.stderr
      : Buffer.isBuffer(record.stderr)
        ? record.stderr.toString("utf8")
        : "";
    const curlCode = /curl: \((\d+)\)/.exec(stderr)?.[1];
    const reason = record.signal === "SIGKILL"
      ? "timeout"
      : curlCode === undefined
        ? "unknown"
        : `curl ${curlCode}`;
    throw new Error(`Private Auth test control request failed (${reason})`);
  }
  try {
    return JSON.parse(output) as unknown;
  } catch {
    throw new Error("Private Auth test control returned invalid JSON");
  }
}

export function sameOriginHeaders(): Record<string, string> {
  return { origin: requiredEnvironment("THESISTRACE_TEST_WEB_ORIGIN") };
}

export function testProjectName(): string {
  const project = requiredEnvironment("THESISTRACE_TEST_PROJECT_NAME");
  if (!/^thesistrace-test-[0-9]{8}t[0-9]{6}z-[0-9]+-[0-9a-f]{8}$/.test(project)) {
    throw new Error("Browser acceptance requires an isolated ThesisTrace Test project");
  }
  return project;
}

function requiredEnvironment(name: string): string {
  const value = process.env[name];
  if (value === undefined || value === "") throw new Error(`Missing ${name}`);
  return value;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
