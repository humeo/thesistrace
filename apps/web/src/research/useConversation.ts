import type { Spec } from "@json-render/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { request, RequestFailure } from "./workspace-request";

import type { Material } from "./chat-draft";

export type QuestionAnswer = { option_ids: string[]; text: string };
export type UserQuestion = {
  id: number;
  kind: "question";
  question: string;
  question_id: string;
  target?: string;
  mode: "approval" | "single_select" | "multi_select" | "free_text";
  options: {
    id: string;
    label: string;
    experiment_id?: string;
    period?: { decision_from: string; decision_to: string };
  }[];
  closed?: boolean;
  answer: QuestionAnswer | null;
};

export type Activity = { timestamp?:number; call_id: string; name: string; status: string; output: string; duration_ms?: number; truncated?: boolean };
type Reference = {experiment_id: string; result_ref: string};
export type Entry = {id: number; kind: "user" | "assistant"; text: string; materials?: Material[]; steered?:boolean; can_edit?:boolean; versions?:string[]; version?:string; timestamp?:number; failure?: string}
  | ({id: number; kind: "report"; research_kind: string} & Reference)
  | ({id: number; kind: "factor-backtest"; run: {period: {decision_from: string; decision_to: string}}} & Reference)
  | UserQuestion | ({id: number; kind: "activity"} & Activity)
  | {id: number; kind: "experiment" | "batch" | "findings"; surface: Spec; result_ref?: string; research_kind?: string; starts_turn?: boolean};
export type QueueItem = {id: number; kind: "user"; text: string; materials?: Material[]; mode: string} | Extract<Entry, {surface: Spec}>;
export type History = {id: string; title?:string; family?:string; started_at?:number|null; last_entry: number; messages: Entry[]; before: number | null; running: boolean; partial: string;
  activities: Activity[]; queued: QueueItem[]; awaiting_completion: boolean; failure: string | null; can_continue: boolean};

function mergeEntries(older: Entry[], newer: Entry[]) {
  const byId = new Map(older.map(entry => [entry.id, entry]));
  for (const entry of newer) byId.set(entry.id, entry);
  return [...byId.values()].sort((a,b) => a.id - b.id);
}

export function useConversation(url: string | null) {
  const cache = useQueryClient();
  const query = useQuery({queryKey: ["conversation", url], enabled: !!url, staleTime: Infinity,
    queryFn: ({signal}) => request<History>(url!, signal)});
  const ready = query.isSuccess;
  const last = query.data?.last_entry;
  useEffect(() => {
    if (!last || !url) return;
    let seen = false;
    function read() {
      if (document.visibilityState !== "visible" || seen) return;
      seen = true;
      void request(url + "/read", undefined, "POST", {id:last}).then(() => {
        void cache.invalidateQueries({queryKey:["conversations"]});
      }, () => {seen = false;});
    }
    read();
    document.addEventListener("visibilitychange", read);
    return () => document.removeEventListener("visibilitychange", read);
  }, [last, url, cache]);
  const [reconnecting, setReconnecting] = useState(false);
  useEffect(() => {
    if (!url || !ready) return;
    const path = url;
    const controller = new AbortController();
    let timer: number | undefined, attempts = 0, socket: WebSocket;
    let pending = Promise.resolve();
    const key = ["conversation", path];
    async function apply(frame: History) {
      const current = cache.getQueryData<History>(key);
      let before = frame.before, messages = frame.messages;
      const previousLast = current?.messages.at(-1)?.id;
      // Reopening after a long absence can skip more than one server page.
      while (previousLast !== undefined && before !== null && before > previousLast && !controller.signal.aborted) {
        const page = await request<History>(path + "?before=" + before, controller.signal);
        messages = mergeEntries(page.messages, messages);
        before = page.before;
      }
      if (controller.signal.aborted) return;
      cache.setQueryData<History>(key, old => ({...frame, messages: mergeEntries(old?.messages ?? [], messages),
        before: old?.messages.length && old.messages[0].id <= (messages[0]?.id ?? Infinity) ? old.before : before}));
      if (current?.running !== frame.running || previousLast !== frame.messages.at(-1)?.id)
        void cache.invalidateQueries({queryKey:["conversations"]});
      setReconnecting(false);
    }
    function connect() {
      if (controller.signal.aborted) return;
      const endpoint = new URL(path + "/live", location.origin);
      endpoint.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      socket = new WebSocket(endpoint);
      socket.onmessage = event => {
        const source = socket;
        pending = pending.then(() => apply(JSON.parse(event.data))).catch(() => source.close());
        attempts = 0;
      };
      socket.onclose = () => {
        if (controller.signal.aborted) return;
        setReconnecting(true);
        timer = window.setTimeout(async () => {
          try { await apply(await request<History>(path, controller.signal)); }
          catch (error) {
            if (controller.signal.aborted) return;
            if (error instanceof RequestFailure && [401,403,404].includes(error.status)) {
              await cache.resetQueries({queryKey:key,exact:true});
              return;
            }
          }
          connect();
        }, Math.min(10000, 500 * 2 ** Math.min(attempts++, 5)));
      };
    }
    connect();
    return () => { controller.abort(); clearTimeout(timer); socket.close(); };
  }, [url, ready, cache]);
  const older = useMutation({mutationFn: async (before: number) => {
    const page = await request<History>(url + "?before=" + before);
    cache.setQueryData<History>(["conversation", url], old => old && ({ ...old, before: page.before, messages: mergeEntries(page.messages, old.messages) }));
  }});
  return {query, older, reconnecting};
}
