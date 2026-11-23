import { lazy, Suspense } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import "./styles.css";

const Workspace = lazy(() => import("./research/PublishedResearchWorkspace"));
const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });

createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={client}>
    <Suspense fallback={<p role="status">正在打开工作区…</p>}><Workspace /></Suspense>
  </QueryClientProvider>,
);
