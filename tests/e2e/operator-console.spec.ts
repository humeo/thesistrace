import type { Page } from "@playwright/test";

import {
  createResearcher,
  emailCode,
  expect,
  fillOperatorCode,
  requestOperatorCode,
  resetAuthRateLimits,
  restoreResearcherSession,
  runAuthOperator,
  sameOriginHeaders,
  seedOperatorDirectory,
  securityTest as test,
  type AuthenticatedResearcher,
} from "./auth-fixture";

test("Operator confirms session revocation with an emailed code", {tag:"@isolated"}, async ({page}) => {
  const operator = await createResearcher(page,"otp-operator-e2e@example.test");
  expect(runAuthOperator("assign-operator","--researcher-id",operator.id)).toMatchObject({status:"assigned"});
  const ordinary = await createResearcher(page,"otp-target-e2e@example.test");
  await restoreResearcherSession(page,operator);
  await page.goto("/operator/researchers");
  const row = page.getByRole("row").filter({hasText:ordinary.email});
  await row.getByRole("button",{name:`Revoke 1 Login Sessions for ${ordinary.email}`}).click();
  const dialog = page.getByRole("alertdialog",{name:"Revoke Login Sessions?"});
  await expect(dialog.getByLabel("Verification code")).toBeFocused();
  await dialog.getByRole("button",{name:"Send confirmation code"}).click();
  await expect(dialog.getByRole("status")).toContainText("A code was sent");
  const code = await emailCode(operator.email);
  await dialog.getByLabel("Verification code").fill(code === "000000" ? "111111" : "000000");
  await dialog.getByRole("button",{name:"Revoke sessions",exact:true}).click();
  await expect(dialog.getByRole("alert")).toContainText("incorrect or has expired");
  await dialog.getByLabel("Verification code").fill(code);
  await dialog.getByRole("button",{name:"Revoke sessions",exact:true}).click();
  await expect(dialog).not.toBeVisible();
  await expect(row.locator('[data-label="Current sessions"]')).toHaveText("0");
  const session = await (await page.request.get("/api/auth/get-session")).json();
  expect(session.user.id).toBe(operator.id);
});

test("Operator access control and desktop navigation", { tag: "@isolated" }, async ({ page }) => {
  test.setTimeout(240_000);
  const { operatorMutationRequests, operator, ordinary } = await prepareOperator(page);
  const { researcherTable, operatorRow } = await prepareOperatorDirectory(page, operator, ordinary);
  const oldConsoleToken = "00000000-0000-4000-8000-000000000001." + "a".repeat(43);
  const applicationShell = page.locator(".app-shell");
  const collapseSidebar = page.getByRole("button", { name: "Collapse sidebar" });
  await expect(collapseSidebar).toBeVisible();
  await collapseSidebar.focus();
  await collapseSidebar.press("Enter");
  await expect(applicationShell).toHaveClass(/app-shell-collapsed/);
  const expandSidebar = page.getByRole("button", { name: "Expand sidebar" });
  await expect(expandSidebar).toBeFocused();
  await expect(page.getByRole("link", { name: "Operator", exact: true })).toBeVisible();
  await expandSidebar.press("Enter");
  await expect(applicationShell).not.toHaveClass(/app-shell-collapsed/);

  const capability = await page.request.get("/api/auth/operator/capability");
  expect(capability.status()).toBe(200);
  expect(await capability.json()).toEqual({ operator: true });
  const directory = await page.request.get("/api/auth/operator/researchers");
  expect(directory.status()).toBe(200);
  const serializedDirectory = JSON.stringify(await directory.json());
  expect(serializedDirectory).toContain(operator.id);
  expect(serializedDirectory).toContain(ordinary.id);
  expect(serializedDirectory).not.toMatch(/token|ip_address|user_agent/i);

  const deniedResearcher = await createResearcher(
    page,
    "browser-ordinary-denied@example.test",
  );
  await bootstrapResearcher(page, deniedResearcher);
  await page.goto("/data");
  await expect(page.getByRole("heading", { name: "Data", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "Operator", exact: true })).toHaveCount(0);

  const deniedApi = await page.request.get("/api/auth/operator/researchers");
  expect(deniedApi.status()).toBe(404);
  expect(await deniedApi.text()).toBe("");
  for (const [path, data] of [
    [
      "/api/auth/operator/proofs",
      {
        email: "ordinary-denied@example.test",
        operation: "invitation.issue",
        otp: "123456",
      },
    ],
    [
      "/api/auth/operator/invitations/issue",
      { email: "ordinary-denied@example.test", proof: oldConsoleToken },
    ],
    [
      "/api/auth/operator/researchers/sessions/revoke",
      { proof: oldConsoleToken, researcher_id: deniedResearcher.id },
    ],
  ] as const) {
    const deniedMutation = await page.request.post(path, {
      data,
      headers: sameOriginHeaders(),
    });
    expect(deniedMutation.status()).toBe(404);
    expect(await deniedMutation.text()).toBe("");
  }
  const deniedDocument = await page.goto("/operator/researchers");
  expect(deniedDocument?.status()).toBe(404);
  expect(await deniedDocument?.text()).toBe("");
  await expect(page.locator("#root")).toHaveCount(0);
});

test("Operator researchers and Session revocation", { tag: "@isolated" }, async ({ page }) => {
  test.setTimeout(240_000);
  const { operatorMutationRequests, operator, ordinary } = await prepareOperator(page);
  const { researcherTable, operatorRow } = await prepareOperatorDirectory(page, operator, ordinary);
  const currentOperatorRow = researcherTable.getByRole("row").filter({
    hasText: operator.email,
  });
  await expect(currentOperatorRow.getByText("Current Operator", { exact: true }))
    .toBeVisible();
  await expect(currentOperatorRow.getByRole("button", { name: /Revoke/ }))
    .toHaveCount(0);
  const ordinaryRow = researcherTable.getByRole("row").filter({
    hasText: ordinary.email,
  });
  await expect(ordinaryRow.locator('[data-label="Current sessions"]')).toHaveText("1");
  const revokeSessions = ordinaryRow.getByRole("button", {
    name: `Revoke 1 Login Sessions for ${ordinary.email}`,
  });
  await revokeSessions.focus();
  await revokeSessions.press("Enter");
  let revocationDialog = page.getByRole("alertdialog", {
    name: "Revoke Login Sessions?",
  });
  await expect(revocationDialog).toBeVisible();
  await expect(revocationDialog).toContainText("browser-ordinary");
  await expect(revocationDialog).toContainText(ordinary.email);
  await expect(revocationDialog).toContainText(ordinary.id);
  await expect(revocationDialog).toContainText("Current Login Sessions");
  await expect(revocationDialog).toContainText(
    "Every current Login Session for this Researcher will be revoked.",
  );
  const revocationPassword = revocationDialog.getByLabel("Verification code");
  await expect(revocationPassword).toBeFocused();
  await revocationPassword.fill("123456");
  await revocationPassword.press("Shift+Tab");
  expect(await revocationDialog.evaluate((element) =>
    element.contains(document.activeElement)
  )).toBe(true);
  await page.keyboard.press("Escape");
  await expect(revocationDialog).toHaveCount(0);
  await expect(revokeSessions).toBeFocused();

  await revokeSessions.press("Enter");
  revocationDialog = page.getByRole("alertdialog", {
    name: "Revoke Login Sessions?",
  });
  await expect(revocationDialog.getByLabel("Verification code")).toHaveValue("");
  await revocationDialog.getByLabel("Verification code").fill("123456");
  await revocationDialog.getByRole("button", { name: "Cancel" }).click();
  await expect(revocationDialog).toHaveCount(0);
  await expect(revokeSessions).toBeFocused();

  await revokeSessions.press("Enter");
  revocationDialog = page.getByRole("alertdialog", {
    name: "Revoke Login Sessions?",
  });
  await expect(revocationDialog.getByLabel("Verification code")).toHaveValue("");
  await fillOperatorCode(revocationDialog.getByLabel("Verification code"));
  await revocationDialog.getByLabel("Verification code").press("Enter");
  await expect(revocationDialog).toHaveCount(0);
  await expect(page.getByRole("status").filter({
    hasText: `Revoked 1 Login Session for ${ordinary.email}.`,
  })).toBeVisible();
  await expect(ordinaryRow.locator('[data-label="Current sessions"]')).toHaveText("0");
  await expect(ordinaryRow.getByText("No active Sessions", { exact: true })).toBeVisible();
  await expect(ordinaryRow.getByRole("button", { name: /Revoke/ })).toHaveCount(0);
  await expect(page.locator("#operator-console-focus-fallback")).toBeFocused();

  const sessionProofRequests = operatorMutationRequests.filter((request) => {
    if (request.path !== "/api/auth/operator/proofs") return false;
    const body = JSON.parse(request.body) as { operation?: unknown };
    return body.operation === "researcher.sessions.revoke";
  });
  const sessionMutations = operatorMutationRequests.filter(
    (request) =>
      request.path === "/api/auth/operator/researchers/sessions/revoke",
  );
  expect(sessionProofRequests).toHaveLength(1);
  expect(JSON.parse(sessionProofRequests[0]?.body ?? "{}")).toEqual({
    operation: "researcher.sessions.revoke",
    otp: expect.any(String),
    researcher_id: ordinary.id,
  });
  expect(sessionMutations).toHaveLength(1);
  expect(JSON.parse(sessionMutations[0]?.body ?? "{}")).toEqual({
    proof: expect.any(String),
    researcher_id: ordinary.id,
  });
  expect(JSON.parse(sessionMutations[0]?.body ?? "{}")).not.toHaveProperty("password");

  await restoreResearcherSession(page, ordinary);
  await refreshRevokedSessionOnBrowserEvent(page);
  await expect(page.getByRole("heading", { name: "Welcome to QAgentis" }))
    .toBeVisible();
  await restoreResearcherSession(page, operator);
  await refreshOperatorSessionOnBrowserEvent(page);
  await expect(page.getByRole("heading", { name: "Researcher access" })).toBeVisible();
  expect((await page.request.get("/api/auth/operator/capability")).status()).toBe(200);

  const search = page.getByRole("searchbox", { name: "Search researchers" });
  await search.fill("browser-page-");
  await page.getByRole("button", { name: "Search", exact: true }).click();
  await expect(researcherTable.getByText("browser-page-55@example.test", { exact: true }))
    .toBeVisible();
  await expect(researcherTable.getByText("browser-page-01@example.test", { exact: true }))
    .toHaveCount(0);

  const researcherPagination = page.getByRole("navigation", {
    name: "Researchers pagination",
  });
  const nextPage = researcherPagination.getByRole("button", { name: "Next" });
  const previousPage = researcherPagination.getByRole("button", { name: "Previous" });
  await expect(nextPage).toBeEnabled();
  let releaseCursorRequest: () => void = () => undefined;
  let markCursorRequestStarted: () => void = () => undefined;
  const cursorRequestReleased = new Promise<void>((resolve) => {
    releaseCursorRequest = resolve;
  });
  const cursorRequestStarted = new Promise<void>((resolve) => {
    markCursorRequestStarted = resolve;
  });
  await page.route("**/api/auth/operator/researchers?*", async (route) => {
    const url = new URL(route.request().url());
    if (!url.searchParams.has("cursor")) {
      await route.continue();
      return;
    }
    markCursorRequestStarted();
    await cursorRequestReleased;
    await route.continue();
  });
  try {
    await nextPage.click();
    await cursorRequestStarted;
    await expect(page.getByRole("status").filter({
      hasText: "Refreshing Operator Console…",
    })).toBeVisible();
    await expect(nextPage).toBeDisabled();
    await expect(previousPage).toBeDisabled();
    await expect(search).toBeDisabled();
    releaseCursorRequest();
    await expect(researcherPagination).toContainText("Page 2");
    await expect(researcherTable.getByText("browser-page-01@example.test", { exact: true }))
      .toBeVisible();
  } finally {
    releaseCursorRequest();
    await page.unroute("**/api/auth/operator/researchers?*");
  }
  await previousPage.click();
  await expect(researcherPagination).toContainText("Page 1");
  await expect(researcherTable.getByText("browser-page-55@example.test", { exact: true }))
    .toBeVisible();


});

async function bootstrapResearcher(
  page: Page,
  researcher: AuthenticatedResearcher,
): Promise<void> {
  const response = await page.request.post("/api/researcher/bootstrap", {
    data: {},
    headers: sameOriginHeaders(),
  });
  expect(response.status()).toBe(200);
  expect(await response.json()).toMatchObject({ researcher_id: researcher.id });
}

async function refreshRevokedSessionOnBrowserEvent(page: Page): Promise<void> {
  const sessionResponse = page.waitForResponse(
    (response) => new URL(response.url()).pathname === "/api/auth/get-session",
  );
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  const response = await sessionResponse;
  expect(response.ok()).toBe(true);
  expect(await response.json()).toBeNull();
  await nextAnimationFrame(page);
}

async function refreshOperatorSessionOnBrowserEvent(page: Page): Promise<void> {
  const sessionResponse = page.waitForResponse(
    (response) => new URL(response.url()).pathname === "/api/auth/get-session",
  );
  const capabilityResponse = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === "/api/auth/operator/capability",
  );
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  const responses = await Promise.all([sessionResponse, capabilityResponse]);
  expect(responses[0].ok()).toBe(true);
  expect(responses[1].status()).toBe(200);
  await nextAnimationFrame(page);
}

async function nextAnimationFrame(page: Page): Promise<void> {
  await page.evaluate(
    () => new Promise<void>((resolve) => window.requestAnimationFrame(() => resolve())),
  );
}

async function prepareOperator(page: Page) {
  const operatorMutationRequests: Array<Readonly<{ path: string; body: string }>> = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    const path = url.pathname;
    if (
      request.method() === "POST"
      && (
        path === "/api/auth/operator/proofs"
        || path === "/api/auth/operator/researchers/sessions/revoke"
      )
    ) {
      operatorMutationRequests.push({ body: request.postData() ?? "", path });
    }
  });
  const operator = await createResearcher(page, "browser-operator@example.test");
  await bootstrapResearcher(page, operator);
  expect(runAuthOperator("assign-operator", "--researcher-id", operator.id)).toMatchObject({
    command: "assign-operator",
    researcher_id: operator.id,
    status: "assigned",
  });

  const ordinary = await createResearcher(page, "browser-ordinary@example.test");
  await bootstrapResearcher(page, ordinary);
  await page.goto("/data");
  await expect(page.getByRole("heading", { name: "Data", exact: true })).toBeVisible();
  await restoreResearcherSession(page, operator);
  return { operatorMutationRequests, operator, ordinary };
}

async function prepareOperatorDirectory(
  page: Page,
  operator: Awaited<ReturnType<typeof createResearcher>>,
  ordinary: Awaited<ReturnType<typeof createResearcher>>,
) {
  seedOperatorDirectory();
  await restoreResearcherSession(page, operator);
  const operatorDocument = await page.goto("/operator/researchers");
  expect(operatorDocument?.status()).toBe(200);
  await expect(page.getByRole("link", { name: "Operator", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Researcher access" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Researchers" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Invitations" })).toHaveCount(0);
  const researcherTable = page.getByRole("table", { name: "Researchers" });
  const operatorRow = researcherTable.getByRole("row").filter({ hasText: operator.email });
  await expect(operatorRow.getByText("browser-operator", { exact: true })).toBeVisible();
  await expect(operatorRow.getByText(operator.email, { exact: true })).toBeVisible();
  await operatorRow.getByRole("button", { name: "Details · browser-operator", exact: true }).click();
  const operatorDetails = researcherTable.getByRole("row").filter({ hasText: operator.id });
  await expect(operatorDetails.getByText(operator.id, { exact: true })).toBeVisible();
  await expect(operatorRow.locator('[data-label="Access"]')).toHaveText("Active");
  await expect(operatorDetails.locator("dt").filter({ hasText: /^Created$/ }).locator("xpath=following-sibling::dd/time")).toHaveCount(1);
  await expect(operatorRow.locator('[data-label="Latest login"]')).toHaveText(/.+/);
  await expect(operatorRow.locator('[data-label="Current sessions"]')).toHaveText("1");
  await expect(researcherTable.getByText(ordinary.email, { exact: true })).toBeVisible();

  return { researcherTable, operatorRow };
}
