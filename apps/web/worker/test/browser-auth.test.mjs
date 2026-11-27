import assert from "node:assert/strict";
import { test } from "node:test";
import { Hono } from "hono";
import { sessionEncryption } from "@workos/authkit-session";
import { createBrowserAuth, mountLogin } from "../identity.mjs";

const origin = "https://workbench.example.test";
const user = { id: "user_123", email: "owner@example.com", email_verified: true, first_name: "Owner" };
const authResponse = { user, access_token: "fixture-access", refresh_token: "fixture-refresh" };

function fixture() {
  const allowed = { async limit() { return { success: true }; } };
  const env = {
    THESISTRACE_PUBLIC_ORIGIN: origin,
    WORKOS_SESSION_ISSUER: "https://api.workos.com",
    WORKOS_CLIENT_ID: "client_test",
    WORKOS_API_KEY: "sk_test",
    WORKOS_COOKIE_PASSWORD: "a-fake-cookie-password-for-browser-auth-tests",
    AUTH_IP_LIMIT: allowed,
    AUTH_EMAIL_SEND_LIMIT: allowed,
    ASSETS: { fetch(request) { return new Response(new URL(request.url).pathname); } },
  };
  const auth = createBrowserAuth(env);
  const app = new Hono();
  mountLogin(app, () => auth);
  const request = (path, init) => app.request(origin + path, init, env);
  const post = (path, body, requestOrigin = origin) => request(path, {
    method: "POST",
    headers: { "Origin": requestOrigin, "Content-Type": "application/json", "CF-Connecting-IP": "192.0.2.1" },
    body: JSON.stringify(body),
  });
  return { request, post, env };
}

test("Google uses the AuthKit PKCE and session cookies and restores each application destination", async t => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    calls.push({ url: String(url), body: JSON.parse(options.body) });
    return Response.json(authResponse);
  });
  const { request } = fixture();
  const login = await request("/auth/login?page=daily-tracks&track=T1");
  assert.equal(login.status, 200);
  assert.equal(await login.text(), "/");

  for (const [entry, destination] of [
    ["?page=workspace&project=P1&chat=C2&attach=R1", "/workspace?project=P1&chat=C2&attach=R1"],
    ["?page=workspace&project=P1&new=1", "/workspace?project=P1&new=1"],
    ["", "/workspace"],
    ["?report=R1", "/research?report=R1"],
    ["?page=daily-tracks&track=T1&report=R1", "/daily-tracks?track=T1&report=R1"],
  ]) {
    const start = await request("/auth/google" + entry);
    assert.equal(start.status, 302);
    const authorization = new URL(start.headers.get("Location"));
    assert.equal(authorization.origin, "https://api.workos.com");
    assert.equal(authorization.searchParams.get("provider"), "GoogleOAuth");
    assert.equal(authorization.searchParams.get("code_challenge_method"), "S256");
    assert.ok(authorization.searchParams.get("code_challenge"));
    const state = authorization.searchParams.get("state");
    const cookie = start.headers.get("Set-Cookie").split(";")[0];
    const callback = await request("/auth/callback?" + new URLSearchParams({ code: "fixture", state }), {
      headers: { Cookie: cookie },
    });
    assert.equal(callback.status, 302);
    assert.equal(callback.headers.get("Location"), destination);
    assert.ok(callback.headers.getSetCookie().some(value => value.startsWith("__Host-thesistrace=")));
    assert.equal(calls.at(-1).url, "https://api.workos.com/user_management/authenticate");
    assert.ok(calls.at(-1).body.code_verifier);
  }
});

test("email uses WorkOS for delivery and verification and sets the same encrypted session cookie", async t => {
  const calls = t.mock.method(globalThis, "fetch", async (url, options) => {
    const path = new URL(url).pathname;
    const body = JSON.parse(options.body);
    assert.equal(body.email, user.email);
    assert.equal(body.ip_address, "192.0.2.1");
    if (path === "/user_management/magic_auth") return Response.json({ email: user.email, code: "123456" });
    assert.equal(path, "/user_management/authenticate");
    if (body.code !== "123456") return Response.json({ code: "invalid_grant", message: "Expired code" }, { status: 401 });
    return Response.json(authResponse);
  });
  const { post, env } = fixture();
  assert.equal((await post("/auth/email/send", { email: user.email }, "https://elsewhere.test")).status, 403);
  assert.equal((await post("/auth/email/send", { email: "bad" })).status, 400);
  assert.equal((await post("/auth/email/verify", { email: user.email, code: "12" })).status, 400);
  assert.equal(calls.mock.callCount(), 0);
  const sent = await post("/auth/email/send", { email: " Owner@Example.com " });
  assert.equal(sent.status, 202);
  assert.equal(await sent.text(), "");
  const bad = await post("/auth/email/verify", { email: user.email, code: "111111" });
  assert.equal(bad.status, 401);
  assert.equal(bad.headers.has("Set-Cookie"), false);
  const verified = await post("/auth/email/verify?page=daily-tracks&track=T1&report=R2", { email: user.email, code: "123456" });
  assert.equal(verified.status, 200);
  assert.deepEqual(await verified.json(), { returnPath: "/daily-tracks?track=T1&report=R2" });
  const cookie = verified.headers.get("Set-Cookie");
  assert.match(cookie, /^__Host-thesistrace=.+; Path=\/;.*HttpOnly; Secure; SameSite=Lax/i);
  const session = await sessionEncryption.unsealData(decodeURIComponent(cookie.slice(cookie.indexOf("=") + 1, cookie.indexOf(";"))),
    { password: env.WORKOS_COOKIE_PASSWORD });
  assert.equal(session.accessToken, authResponse.access_token);
  assert.equal(session.refreshToken, authResponse.refresh_token);
  assert.equal(session.user.id, user.id);

  env.AUTH_EMAIL_SEND_LIMIT = { async limit() { return { success: false }; } };
  const throttled = await post("/auth/email/send", { email: user.email });
  assert.equal(throttled.status, 429);
  assert.equal(throttled.headers.get("Retry-After"), "60");
  assert.equal(calls.mock.callCount(), 3);
});
