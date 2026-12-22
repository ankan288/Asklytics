import type { DashboardResponse, SessionResponse, UploadResponse, AuthResponse, LoginRequest, SignUpRequest, User, Conversation } from "./types"

const API_BASE = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000"

function getStoredToken(): string | null {
  if (typeof window !== "undefined") {
    return localStorage.getItem("asklytics_token") || localStorage.getItem("token") || null
  }
  return null
}

function getStoredRefreshToken(): string | null {
  if (typeof window !== "undefined") {
    return localStorage.getItem("asklytics_refresh_token") || null
  }
  return null
}

let authToken: string | null = getStoredToken()
// Single-flight refresh lock prevents concurrent 401 storms from rotating tokens multiple times
let refreshPromise: Promise<string | null> | null = null

export function setAuthToken(token: string | null) {
  authToken = token
  if (typeof window !== "undefined") {
    if (token) {
      localStorage.setItem("asklytics_token", token)
    } else {
      localStorage.removeItem("asklytics_token")
    }
  }
}

export function getAuthToken(): string | null {
  return authToken || getStoredToken()
}

function clearLocalSessionAndRedirect() {
  authToken = null
  if (typeof window !== "undefined") {
    localStorage.removeItem("asklytics_token")
    localStorage.removeItem("asklytics_refresh_token")
    localStorage.removeItem("asklytics_user")

    const pathname = window.location.pathname
    if (pathname.startsWith("/dashboard") || pathname.startsWith("/admin")) {
      window.location.href = `/login?redirect=${encodeURIComponent(pathname)}`
    }
  }
}

async function performSingleFlightRefresh(): Promise<string | null> {
  if (refreshPromise) return refreshPromise

  refreshPromise = (async () => {
    const storedRefresh = getStoredRefreshToken()
    if (!storedRefresh) return null

    try {
      const res = await fetch(`${API_BASE}/auth/refresh`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: storedRefresh }),
      })
      if (!res.ok) return null

      const data = (await res.json()) as { access_token: string; refresh_token?: string }
      if (!data.access_token) return null

      setAuthToken(data.access_token)
      if (typeof window !== "undefined" && data.refresh_token) {
        localStorage.setItem("asklytics_refresh_token", data.refresh_token)
      }
      return data.access_token
    } catch {
      return null
    } finally {
      refreshPromise = null
    }
  })()

  return refreshPromise
}

async function apiFetch<T>(path: string, options: RequestInit = {}, _isRetry = false): Promise<T> {
  const token = authToken || getStoredToken()
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(options.headers as Record<string, string>),
  }

  if (token) {
    headers["Authorization"] = `Bearer ${token}`
  }

  const res = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers,
  })

const PUBLIC_AUTH_PATHS = new Set([
  "/auth/login",
  "/auth/register",
  "/auth/refresh",
  "/auth/logout",
]);

  // Handle 401 with single-flight automatic token refresh + single retry (skip for public /auth/* login/register/refresh/logout endpoints)
  if (res.status === 401 && !_isRetry && !PUBLIC_AUTH_PATHS.has(path)) {
    const newToken = await performSingleFlightRefresh()
    if (newToken) {
      return apiFetch<T>(path, options, true)
    }
  }

  if (res.status === 401) {
    clearLocalSessionAndRedirect()
    throw new Error("Authentication required. Please log in.")
  }

  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }))
    throw new Error(err.detail || `HTTP ${res.status}`)
  }

  return res.json() as Promise<T>
}

// ─────────────────────────────────────────────────────────────
// Auth API
// ─────────────────────────────────────────────────────────────

export async function login(data: LoginRequest): Promise<AuthResponse> {
  const response = await apiFetch<AuthResponse>("/auth/login", {
    method: "POST",
    body: JSON.stringify(data),
  })
  setAuthToken(response.access_token)
  return response
}

export async function register(data: SignUpRequest): Promise<AuthResponse> {
  const response = await apiFetch<AuthResponse>("/auth/register", {
    method: "POST",
    body: JSON.stringify(data),
  })
  setAuthToken(response.access_token)
  return response
}

export async function refreshToken(refresh_token: string): Promise<AuthResponse> {
  const response = await apiFetch<AuthResponse>("/auth/refresh", {
    method: "POST",
    body: JSON.stringify({ refresh_token }),
  })
  setAuthToken(response.access_token)
  if (typeof window !== "undefined" && response.refresh_token) {
    localStorage.setItem("asklytics_refresh_token", response.refresh_token)
  }
  return response
}

export async function getCurrentUser(): Promise<User> {
  return apiFetch<User>("/auth/me")
}

export async function logoutApi(): Promise<void> {
  const token = authToken || getStoredToken()
  const storedRefresh = getStoredRefreshToken()

  if (token || storedRefresh) {
    try {
      const headers: Record<string, string> = { "Content-Type": "application/json" }
      if (token) headers["Authorization"] = `Bearer ${token}`
      await fetch(`${API_BASE}/auth/logout`, {
        method: "POST",
        headers,
        body: JSON.stringify({ refresh_token: storedRefresh }),
      })
    } catch {
      // Proceed to clear local credentials even if network fails
    }
  }

  setAuthToken(null)
  if (typeof window !== "undefined") {
    localStorage.removeItem("asklytics_token")
    localStorage.removeItem("asklytics_refresh_token")
    localStorage.removeItem("asklytics_user")
  }
}

// ─────────────────────────────────────────────────────────────
// Conversation API
// ─────────────────────────────────────────────────────────────

export async function getConversations(): Promise<Conversation[]> {
  return apiFetch<Conversation[]>("/conversations")
}

export async function getConversation(id: string): Promise<Conversation> {
  return apiFetch<Conversation>(`/conversations/${id}`)
}

export async function createConversation(title: string, datasourceId: string = "default"): Promise<Conversation> {
  return apiFetch<Conversation>("/conversations", {
    method: "POST",
    body: JSON.stringify({ title, datasource_id: datasourceId }),
  })
}

export async function deleteConversation(id: string): Promise<void> {
  await apiFetch(`/conversations/${id}`, { method: "DELETE" })
}

export async function addConversationTurn(
  conversationId: string,
  userPrompt: string,
  sqlGenerated?: string,
  charts?: Record<string, unknown>,
  insightSummary?: string,
  dataLimitations?: string,
  executionTimeMs?: number
): Promise<void> {
  await apiFetch(`/conversations/${conversationId}/turns`, {
    method: "POST",
    body: JSON.stringify({
      user_prompt: userPrompt,
      sql_generated: sqlGenerated,
      charts: charts,
      insight_summary: insightSummary,
      data_limitations: dataLimitations,
      execution_time_ms: executionTimeMs,
    }),
  })
}

// ─────────────────────────────────────────────────────────────
// Session & Query API
// ─────────────────────────────────────────────────────────────

export async function createSession(datasourceId = "default"): Promise<string> {
  const data = await apiFetch<SessionResponse>("/sessions", {
    method: "POST",
    body: JSON.stringify({ datasource_id: datasourceId }),
  })
  return data.session_id
}

export async function postQuery(
  sessionId: string,
  prompt: string,
  datasourceId = "default",
  clearFilters?: string[],
  offset = 0
): Promise<DashboardResponse> {
  return apiFetch<DashboardResponse>("/query", {
    method: "POST",
    body: JSON.stringify({
      session_id: sessionId,
      prompt,
      datasource_id: datasourceId,
      clear_filters: clearFilters,
      offset,
    }),
  })
}

export async function exportQueryCsv(
  sessionId: string,
  sql: string,
  datasourceId = "default"
): Promise<void> {
  const token = authToken || getStoredToken()
  const headers: Record<string, string> = { "Content-Type": "application/json" }
  if (token) headers["Authorization"] = `Bearer ${token}`
  const res = await fetch(`${API_BASE}/query/export`, {
    method: "POST",
    headers,
    body: JSON.stringify({ session_id: sessionId, sql, datasource_id: datasourceId }),
  })
  if (!res.ok) throw new Error(`Export failed (HTTP ${res.status})`)
  const blob = await res.blob()
  const url = URL.createObjectURL(blob)
  const a = document.createElement("a")
  a.href = url
  a.download = "asklytics_export.csv"
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
}

export async function previewCsv(
  file: File,
  locale = "auto",
  typeOverrides?: Record<string, string>
): Promise<{ schema: Record<string, string>; row_count: number; warnings: string[]; preview_rows: Record<string, unknown>[] }> {
  const form = new FormData()
  form.append("file", file)
  form.append("locale", locale)
  if (typeOverrides) form.append("type_overrides", JSON.stringify(typeOverrides))

  const token = authToken || getStoredToken()
  const headers: Record<string, string> = {}
  if (token) headers["Authorization"] = `Bearer ${token}`

  const res = await fetch(`${API_BASE}/upload/preview`, {
    method: "POST",
    body: form,
    headers,
  })
  if (!res.ok) {
    const err = await res.text()
    throw new Error(err || `HTTP ${res.status}`)
  }
  return res.json()
}

export async function uploadCsv(
  file: File,
  locale = "auto",
  typeOverrides?: Record<string, string>
): Promise<UploadResponse> {
  const form = new FormData()
  form.append("file", file)
  form.append("locale", locale)
  if (typeOverrides) form.append("type_overrides", JSON.stringify(typeOverrides))

  const uploadWithToken = async (tok: string | null) => {
    const headers: Record<string, string> = {}
    if (tok) headers["Authorization"] = `Bearer ${tok}`
    return fetch(`${API_BASE}/upload/csv`, {
      method: "POST",
      body: form,
      headers,
    })
  }

  let res = await uploadWithToken(authToken || getStoredToken())
  if (res.status === 401) {
    const refreshed = await performSingleFlightRefresh()
    if (refreshed) {
      res = await uploadWithToken(refreshed)
    }
  }

  if (res.status === 401) {
    clearLocalSessionAndRedirect()
    throw new Error("Authentication required. Please log in.")
  }

  if (!res.ok) {
    const err = await res.text()
    throw new Error(err || `HTTP ${res.status}`)
  }
  return res.json() as Promise<UploadResponse>
}

export async function deleteSession(sessionId: string): Promise<void> {
  await apiFetch<void>(`/sessions/${sessionId}`, { method: "DELETE" })
}

export async function exportMyData(): Promise<Record<string, unknown>> {
  return apiFetch<Record<string, unknown>>("/auth/my-data/export")
}

export async function deleteMyAccount(): Promise<{ status: string; summary: Record<string, number> }> {
  const res = await apiFetch<{ status: string; summary: Record<string, number> }>("/auth/account", {
    method: "DELETE",
  })
  setAuthToken(null)
  if (typeof window !== "undefined") {
    localStorage.removeItem("asklytics_token")
    localStorage.removeItem("asklytics_refresh_token")
    localStorage.removeItem("asklytics_user")
    localStorage.removeItem("bi_session_id")
    localStorage.removeItem("bi_datasource_id")
  }
  return res
}
