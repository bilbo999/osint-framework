import type { CollectorRead } from "../types/index.ts";
import { api } from "./http.ts";

export function listCollectors(signal?: AbortSignal): Promise<CollectorRead[]> {
  return api<CollectorRead[]>("/collectors", { signal });
}
