// The ONLY place that calls fetch (enforced by eslint no-restricted-globals).
import { CSRF_COOKIE, CSRF_HEADER } from "../config.ts";
import type { Problem } from "../types/index.ts";

export const API_PREFIX = "/api/v1";
const UNSAFE_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
/** A 401 on these paths is an answer (wrong password, no session yet), not an expired session. */
const NO_REDIRECT_ON_401 = new Set(["/auth/login", "/auth/me"]);

export class ApiError extends Error {
  readonly status: number;
  readonly problem: Problem;
  constructor(status: number, problem: Problem) {
    super(problem.detail ?? problem.title);
    this.name = "ApiError";
    this.status = status;
    this.problem = problem;
  }
}

// The session cookie is HttpOnly: the UI never sees it, nor stores any token (no localStorage).
let csrfToken: string | null = null;
export function setCsrfToken(token: string | null): void {
  csrfToken = token;
}

function csrfFromCookie(): string | null {
  for (const part of document.cookie.split(";")) {
    const [name, ...rest] = part.trim().split("=");
    if (name === CSRF_COOKIE) return decodeURIComponent(rest.join("="));
  }
  return null;
}

let onUnauthorized: () => void = () => {
  if (window.location.pathname !== "/login") window.location.assign("/login");
};
export function setUnauthorizedHandler(handler: () => void): void {
  onUnauthorized = handler;
}

export type QueryValue = string | number | boolean | null | undefined | readonly (string | number)[];

/** Builds `?a=1&b=x&b=y`; arrays repeat the key, null/undefined/empty are skipped. */
export function toQuery(params: Record<string, QueryValue>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === "") continue;
    if (typeof value === "object") value.forEach((v) => search.append(key, String(v)));
    else search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

async function toApiError(response: Response): Promise<ApiError> {
  let problem: Problem | null = null;
  try {
    const body: unknown = await response.json();
    if (body && typeof body === "object" && "title" in body) problem = body as Problem;
  } catch {
    // not JSON: fall through to the generic problem
  }
  return new ApiError(
    response.status,
    problem ?? { type: "about:blank", title: response.statusText || "Request failed", status: response.status },
  );
}

export async function api<T>(path: string, init: RequestInit & { json?: unknown } = {}): Promise<T> {
  const { json, headers: initHeaders, ...rest } = init;
  const method = (rest.method ?? "GET").toUpperCase();
  const headers = new Headers(initHeaders);
  headers.set("Accept", "application/json, application/problem+json");
  let body = rest.body;
  if (json !== undefined) {
    headers.set("Content-Type", "application/json");
    body = JSON.stringify(json);
  }
  if (UNSAFE_METHODS.has(method)) {
    const token = csrfToken ?? csrfFromCookie();
    if (token) headers.set(CSRF_HEADER, token);
  }

  let response: Response;
  try {
    response = await fetch(`${API_PREFIX}${path}`, {
      ...rest,
      method,
      headers,
      body,
      credentials: "same-origin",
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError(0, {
      type: "about:blank",
      title: "Network error",
      status: 0,
      detail: "Could not reach the server.",
    });
  }

  if (response.status === 401 && !NO_REDIRECT_ON_401.has(path)) onUnauthorized();
  if (!response.ok) throw await toApiError(response);
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}
