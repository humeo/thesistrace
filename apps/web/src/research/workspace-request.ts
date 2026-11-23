export class RequestFailure extends Error {
  constructor(readonly status: number) { super("Workspace request failed"); }
}

export async function request<T>(url: string, signal?: AbortSignal, method = "GET", body?: unknown, headers?: Record<string,string>): Promise<T> {
  const response = await fetch(url, {signal, method, credentials:"same-origin", cache:"no-store",
    headers:{...(body===undefined?{}:{"Content-Type":"application/json"}),...headers},
    ...(body===undefined?{}:{body:JSON.stringify(body)})});
  if (!response.ok) throw new RequestFailure(response.status);
  if(response.status===204)return undefined as T;
  return response.json() as Promise<T>;
}
