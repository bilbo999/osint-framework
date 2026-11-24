import type { ExposureScoreRead } from "../types/index.ts";
import { ApiError, api } from "./http.ts";

/** Latest score, or `null` while none has been computed (the API answers 404 until then). */
export async function getLatestScore(
  investigationId: string,
  signal?: AbortSignal,
): Promise<ExposureScoreRead | null> {
  try {
    return await api<ExposureScoreRead>(`/scores/${investigationId}`, { signal });
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}
