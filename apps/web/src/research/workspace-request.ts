export class RequestFailure extends Error {
  constructor(readonly status: number) { super("Workspace request failed"); }
}

export async function request<T>(url: string, signal?: AbortSignal, method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(url, {signal, method, credentials:"same-origin", cache:"no-store",
    ...(body === undefined ? {} : {headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})});
  if (!response.ok) throw new RequestFailure(response.status);
  return response.json() as Promise<T>;
}
