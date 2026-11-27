import { createHash } from "node:crypto";
import { WorkOS } from "@workos-inc/node";
import { AuthService, ConfigurationProvider, CookieSessionStorage, sessionEncryption } from "@workos/authkit-session";
import { getCookie } from "hono/cookie";
import { bodyLimit } from "hono/body-limit";
import { createRemoteJWKSet, errors, jwtVerify } from "jose";
import { z } from "zod";
import { ResearchError } from "./errors.mjs";

class WorkerCookies extends CookieSessionStorage {
  async getCookie(context, name) {
    return getCookie(context, name) ?? null;
  }
}

class BrowserAuth extends AuthService {
  constructor(config, workos) {
    super(config, new WorkerCookies(config), workos, sessionEncryption);
    this.workos = workos;
    this.clientId = config.clientId;
    this.cookiePassword = config.cookiePassword;
  }

  async sendEmailCode(email, client) {
    await this.workos.userManagement.createMagicAuth({ email, ...client });
  }

  async verifyEmailCode(email, code, client) {
    const { accessToken, refreshToken, user, impersonator } = await this.workos.userManagement.authenticateWithMagicAuth({
      clientId: this.clientId, email, code, ...client,
    });
    const session = await sessionEncryption.sealData({ accessToken, refreshToken, user, impersonator }, {
      password: this.cookiePassword, ttl: 0,
    });
    return this.saveSession(undefined, session);
  }
}

export function createBrowserAuth(env) {
  if (!env.WORKOS_SESSION_ISSUER) throw new Error("WorkOS session issuer is required");
  const provider = new ConfigurationProvider();
  provider.configure({
    clientId: env.WORKOS_CLIENT_ID,
    apiKey: env.WORKOS_API_KEY,
    issuer: env.WORKOS_SESSION_ISSUER,
    cookieName: new URL(env.THESISTRACE_PUBLIC_ORIGIN).protocol === "https:" ? "__Host-thesistrace" : "thesistrace-local",
    cookiePassword: env.WORKOS_COOKIE_PASSWORD,
    redirectUri: new URL("/auth/callback", env.THESISTRACE_PUBLIC_ORIGIN).href,
  });
  provider.validate();
  const config = provider.getConfig();
  const workos = new WorkOS({ apiKey: config.apiKey, clientId: config.clientId });
  return new BrowserAuth(config, workos);
}

export function applyAuthHeaders(context, headers) {
  for (const [name, value] of Object.entries(headers ?? {})) {
    for (const entry of Array.isArray(value) ? value : [value]) {
      context.header(name, entry, { append: true });
    }
  }
}

function loginReturnPath(c) {
  const page = c.req.query("page");
  const workspace = page === "workspace";
  const tracking = page === "daily-tracks";
  const params = new URLSearchParams();
  for (const key of (tracking ? ["track", "report"] : workspace ? ["project", "chat", "attach"] : ["report", "experiment", "batch"])) {
    const value = c.req.query(key);
    if (value && /^[a-zA-Z0-9][a-zA-Z0-9._~-]{0,127}$/.test(value)) params.set(key, value);
  }
  if (workspace && params.has("project") && c.req.query("new") === "1") params.set("new", "1");
  if (workspace && c.req.query("view") === "history") params.set("view", "history");
  if (page === "operator-data") return "/operator/data";
  if (page === "data") return "/data";
  const path = tracking ? "/daily-tracks" : workspace || (!page && !params.size) ? "/workspace" : "/research";
  return params.size ? path + "?" + params : path;
}

const emailAddress = z.string().trim().toLowerCase().pipe(z.email().max(254));
const emailRequest = z.object({ email: emailAddress });
const emailVerification = emailRequest.extend({ code: z.string().regex(/^[0-9]{6}$/) });
const loginBody = bodyLimit({ maxSize: 1024 });
const retrySeconds = 60;

function retryAuthentication(c) {
  c.header("Retry-After", String(retrySeconds));
  return c.json({ code: "AUTH_RATE_LIMITED" }, 429);
}

async function emailAttempt(c, operation, email, ipAddress) {
  const ip = await c.env.AUTH_IP_LIMIT.limit({ key: `${operation}:${ipAddress ?? "local"}` });
  if (!ip.success) return false;
  const key = `${operation}:${createHash("sha256").update(email).digest("hex")}`;
  const binding = operation === "send" ? c.env.AUTH_EMAIL_SEND_LIMIT : c.env.AUTH_IP_LIMIT;
  return (await binding.limit({ key })).success;
}

export function mountLogin(app, service) {
  app.get("/auth/login", async c => c.env.ASSETS.fetch(new Request(new URL("/", c.req.url))));
  app.get("/auth/google", async c => {
    const result = await service(c.env).createAuthorization(undefined, { returnPathname: loginReturnPath(c) });
    const url = new URL(result.url);
    // WorkOS supports direct Google authorization on the same endpoint. Keep the SDK's PKCE state and cookie.
    url.searchParams.set("provider", "GoogleOAuth");
    applyAuthHeaders(c, result.headers);
    return c.redirect(url.href);
  });
  app.post("/auth/email/:operation", loginBody, async c => {
    if (c.req.header("Origin") !== c.env.THESISTRACE_PUBLIC_ORIGIN) return c.body(null, 403);
    const operation = c.req.param("operation");
    if (operation !== "send" && operation !== "verify") return c.notFound();
    const sending = operation === "send";
    const input = (sending ? emailRequest : emailVerification).safeParse(await c.req.json().catch(() => null));
    if (!input.success) return c.json({ code: "AUTH_INPUT_INVALID" }, 400);
    const { email, code } = input.data;
    const ipAddress = c.req.header("CF-Connecting-IP");
    if (!await emailAttempt(c, operation, email, ipAddress)) return retryAuthentication(c);
    const client = { ipAddress, userAgent: c.req.header("User-Agent") };
    const auth = service(c.env);
    try {
      if (sending) {
        await auth.sendEmailCode(email, client);
        return c.body(null, 202);
      }
      const { headers } = await auth.verifyEmailCode(email, code, client);
      applyAuthHeaders(c, headers);
      return c.json({ returnPath: loginReturnPath(c) });
    } catch (error) {
      if (error.status === 429) return retryAuthentication(c);
      if (sending && (error.status === 404 || error.code === "user_not_found")) return c.body(null, 202);
      if (!sending && [400, 401, 404, 422].includes(error.status)) return c.json({ code: "AUTH_CODE_INVALID" }, 401);
      // WorkOS errors can carry addresses or credentials. Expose only a stable application status.
      return c.json({ code: "AUTH_UNAVAILABLE" }, 503);
    }
  });
  app.get("/auth/callback", async c => {
    const { code, state } = c.req.query();
    const auth = service(c.env);
    if (code && state) {
      try {
        const result = await auth.handleCallback(c, undefined, { code, state });
        applyAuthHeaders(c, result.headers);
        return c.redirect(result.returnPathname);
      } catch (error) {
        if (!["OAuthStateMismatchError", "PKCECookieMissingError"].includes(error.name)) throw error;
      }
    }
    if (state) applyAuthHeaders(c, (await auth.clearPendingVerifier(undefined, { state })).headers);
    return c.redirect("/auth/login?error=google", 303);
  });
  app.post("/auth/logout", async c => {
    if (c.req.header("Origin") !== c.env.THESISTRACE_PUBLIC_ORIGIN) return c.body(null, 403);
    const auth = service(c.env);
    const session = await auth.withAuth(c);
    if (!session.auth.user) {
      applyAuthHeaders(c, (await auth.clearSession(undefined)).headers);
      return c.redirect("/", 303);
    }
    const result = await auth.signOut(session.auth.sessionId, { returnTo: c.env.THESISTRACE_PUBLIC_ORIGIN });
    applyAuthHeaders(c, result.headers);
    return c.redirect(result.logoutUrl, 303);
  });
}

export function protectedResource(env) {
  return {
    resource: new URL("/mcp", env.THESISTRACE_PUBLIC_ORIGIN).href,
    authorization_servers: [env.WORKOS_CONNECT_ISSUER],
    bearer_methods_supported: ["header"],
    scopes_supported: ["research:read", "research:execute", "research:cancel", "tracking:read", "tracking:execute", "tracking:stop"],
  };
}

// The JWT identifies the client and its scopes. Introspection establishes
// whether that grant is still active for this request, including a continuation.
export function createDelegateVerifier(env) {
  const issuer = env.WORKOS_CONNECT_ISSUER;
  const keys = createRemoteJWKSet(new URL("/oauth2/jwks", issuer));
  const audience = protectedResource(env).resource;
  return async (authorization,reportStage) => {
    const token = /^Bearer ([^\s,]+)$/i.exec(authorization ?? "")?.[1];
    if (!token) return null;
    let claims;
    reportStage?.("jwt_verification");
    try {
      ({ payload: claims } = await jwtVerify(token, keys, {
        issuer, audience, algorithms: ["RS256"], requiredClaims: ["sub", "exp", "client_id"],
      }));
    } catch (error) {
      if (error instanceof errors.JOSEError && !(error instanceof errors.JWKSTimeout)) return null;
      throw new ResearchError("TEMPORARILY_UNAVAILABLE", "Authorization service unavailable");
    }
    if (typeof claims.sub !== "string" || !claims.sub.startsWith("user_") || claims.sub_profile === "ai_agent") return null;
    reportStage?.("token_introspection");
    const res = await fetch(new URL("/oauth2/introspection", issuer), {
      method: "POST",
      // Workerd supports manual redirects. The status check below rejects any redirect.
      redirect: "manual",
      body: new URLSearchParams({
        client_id: env.WORKOS_CONNECT_CLIENT_ID,
        client_secret: env.WORKOS_CONNECT_CLIENT_SECRET,
        token, token_type_hint: "access_token",
      }),
    });
    if (!res.ok) throw new ResearchError("TEMPORARILY_UNAVAILABLE", "Could not check current authorization");
    const grant = await res.json();
    if (grant.active !== true || grant.token_type !== "access_token" ||
        grant.sub !== claims.sub || grant.client_id !== claims.client_id || grant.iss !== issuer) return null;
    const scopes = new Set(typeof claims.scope === "string" ? claims.scope.split(/\s+/) : []);
    return { subject: claims.sub, scopes };
  };
}
