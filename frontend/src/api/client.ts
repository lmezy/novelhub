const BASE = "/api"

function token(): string | null {
  return localStorage.getItem("novelhub_token")
}

async function fetchResponse(path: string, options: RequestInit = {}): Promise<Response> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(options.headers as Record<string, string> | undefined),
  }
  const t = token()
  if (t) {
    headers["Authorization"] = `Bearer ${t}`
  }

  const res = await fetch(`${BASE}${path}`, { ...options, headers })
  if (!res.ok) {
    const body = await res.json().catch(() => ({}))
    if (res.status === 401 && path !== "/auth/login" && t && token() === t) {
      localStorage.removeItem("novelhub_token")
      window.dispatchEvent(new CustomEvent("novelhub:unauthorized"))
    }
    let msg: string
    if (Array.isArray(body.detail)) {
      msg = body.detail.map((e: any) => `${e.loc?.join(".") || ""}: ${e.msg}`).join("; ")
    } else if (typeof body.detail === "string") {
      msg = body.detail
    } else {
      msg = `Request failed: ${res.status}`
    }
    throw new Error(msg)
  }
  return res
}

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const res = await fetchResponse(path, options)
  return res.status === 204 ? undefined as T : res.json()
}

export const api = {
  async getBlob(path: string): Promise<Blob> {
    return (await fetchResponse(path)).blob()
  },
  get<T>(path: string, signal?: AbortSignal): Promise<T> {
    return request<T>(path, { signal })
  },
  post<T>(path: string, data?: unknown, signal?: AbortSignal): Promise<T> {
    return request<T>(path, { method: "POST", body: data ? JSON.stringify(data) : undefined, signal })
  },
  put<T>(path: string, data?: unknown, options: Pick<RequestInit, "keepalive" | "signal"> = {}): Promise<T> {
    return request<T>(path, { ...options, method: "PUT", body: data ? JSON.stringify(data) : undefined })
  },
  patch<T>(path: string, data?: unknown): Promise<T> {
    return request<T>(path, { method: "PATCH", body: data ? JSON.stringify(data) : undefined })
  },
  delete<T>(path: string): Promise<T> {
    return request<T>(path, { method: "DELETE" })
  },
}
