import { lazy, Suspense } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { isPublicPolicyPath } from "./legal/routes";
import "./styles.css";

const Workspace = lazy(() => import("./research/PublishedResearchWorkspace"));
const LandingPage = lazy(() => import("./landing/LandingPage"));
const WorkspaceLogin = lazy(() => import("./auth/WorkspaceLogin"));
const PolicyPage = lazy(() => import("./legal/PolicyPage"));
const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
const pathname = window.location.pathname;
const Page = pathname === "/" ? LandingPage : pathname === "/auth/login" ? WorkspaceLogin : Workspace;

createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={client}>
    <Suspense fallback={null}>
      {isPublicPolicyPath(pathname) ? <PolicyPage path={pathname} /> : <Page />}
    </Suspense>
  </QueryClientProvider>,
);
