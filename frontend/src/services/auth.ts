import type { LoginResponse, UserRead } from "../types/index.ts";
import { api, setCsrfToken } from "./http.ts";

export async function login(email: string, password: string): Promise<LoginResponse> {
  const result = await api<LoginResponse>("/auth/login", { method: "POST", json: { email, password } });
  setCsrfToken(result.csrf_token);
  return result;
}

export async function logout(): Promise<void> {
  try {
    await api<void>("/auth/logout", { method: "POST" });
  } finally {
    setCsrfToken(null);
  }
}

export function me(signal?: AbortSignal): Promise<UserRead> {
  return api<UserRead>("/auth/me", { signal });
}
