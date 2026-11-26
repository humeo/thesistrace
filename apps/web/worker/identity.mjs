import { WorkOS } from "@workos-inc/node";
import { AuthService, ConfigurationProvider, CookieSessionStorage, sessionEncryption } from "@workos/authkit-session";
import { getCookie } from "hono/cookie";
import { createRemoteJWKSet, errors, jwtVerify } from "jose";
import { ResearchError } from "./errors.mjs";

class WorkerCookies extends CookieSessionStorage {
  async getCookie(context, name) {
    return getCookie(context, name) ?? null;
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
  return new AuthService(config, new WorkerCookies(config), workos, sessionEncryption);
}

export function applyAuthHeaders(context, headers) {
  for (const [name, value] of Object.entries(headers ?? {})) {
    for (const entry of Array.isArray(value) ? value : [value]) {
      context.header(name, entry, { append: true });
    }
  }
}

export function mountLogin(app, service) {
  app.get("/auth/login", async c => {
    const page = c.req.query("page");
    const workspace = page === "workspace";
    const tracking=c.req.query("page")==="daily-tracks";
    const params = new URLSearchParams();
    for (const key of (tracking?["track"]:workspace ? ["project","chat","attach"] : ["report","experiment","batch"])) {
      const value = c.req.query(key);
      if (value && /^[a-zA-Z0-9][a-zA-Z0-9._~-]{0,127}$/.test(value)) params.set(key,value);
    }
    if (workspace && params.has("project") && c.req.query("new") === "1") params.set("new","1");
    if (workspace && c.req.query("view") === "history") params.set("view","history");
    const returnPathname = page === "operator-data" ? "/operator/data" :
      page === "data" ? "/data" : (tracking ? "/daily-tracks" : workspace || (!page && !params.size) ? "/workspace" : "/research") +
      (params.size ? "?" + params : "");
    const result = await service(c.env).createSignIn(undefined, { returnPathname });
    applyAuthHeaders(c, result.headers);
    return c.redirect(result.url);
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
    return c.text("登录未完成，请重新登录。", 400);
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
