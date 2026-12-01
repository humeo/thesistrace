import { useQuery } from "@tanstack/react-query";
import { request } from "./workspace-request";

export const projectsUrl = "/api/workspace/projects";
export const standalone = "standalone";
export type ProjectLink = { id: string; title: string };
export type ChatLink = { id: string; family?:string; title: string | null; project: string; updated_at: number; status: "unread" | "running" | "question" | "approval" | "failed" | "idle" };
export type ProjectRecord = ProjectLink & {
  instructions: string;
  conversations: Omit<ChatLink, "project">[];
  reports: { experiment_id: string; result_ref: string | null }[];
};

export function chatLink(project?: string, chat?: string, attach?: string) {
  const search = new URLSearchParams();
  if (project && project !== standalone) search.set("project", project);
  if (chat) search.set("chat", chat);
  if (attach) search.set("attach", attach);
  return "/workspace" + (search.size ? "?" + search : "");
}

export function projectApi(id: string) {
  return projectsUrl + "/" + encodeURIComponent(id);
}

export function useProjects() {
  return useQuery({ queryKey: ["projects"], queryFn: ({ signal }) => request<{items: ProjectLink[]}>(projectsUrl, signal) });
}

export function useConversations() {
  return useQuery<{items: ChatLink[]}>({ queryKey: ["conversations"], refetchInterval: q => q.state.data?.items.some(c => c.status === "running" || c.status === "question" || c.status === "approval") ? 5000 : false, queryFn: ({ signal }) => request<{items: ChatLink[]}>("/api/workspace/conversations", signal) });
}
