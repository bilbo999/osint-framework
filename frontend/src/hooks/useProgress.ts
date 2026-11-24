import { useQuery } from "@tanstack/react-query";
import { PROGRESS_POLL_INTERVAL_MS } from "../config.ts";
import { getProgress } from "../services/investigations.ts";
import type { CollectorProgress, InvestigationStatus } from "../types/index.ts";

const ACTIVE: ReadonlySet<InvestigationStatus> = new Set(["queued", "running"]);

export function isActive(status: InvestigationStatus | undefined): boolean {
  return status === undefined || ACTIVE.has(status);
}

/**
 * Polls `/progress` while the run is queued|running. The interval is conditional, so it stops by
 * itself when the run ends, on unmount, and when `investigationId` changes (new query key).
 */
export function useProgress(investigationId: string): {
  status: InvestigationStatus;
  collectors: CollectorProgress[];
  isRunning: boolean;
  isSynthetic: boolean;
  total: number;
  finished: number;
  error: Error | null;
  isLoading: boolean;
} {
  const query = useQuery({
    queryKey: ["progress", investigationId],
    queryFn: ({ signal }) => getProgress(investigationId, signal),
    refetchInterval: (q) => (isActive(q.state.data?.status) ? PROGRESS_POLL_INTERVAL_MS : false),
    refetchIntervalInBackground: false,
  });
  const data = query.data;
  const status = data?.status ?? "queued";
  return {
    status,
    collectors: data?.collectors ?? [],
    isRunning: data ? ACTIVE.has(data.status) : !query.isError,
    isSynthetic: data?.is_synthetic ?? false,
    total: data?.total ?? 0,
    finished: data?.finished ?? 0,
    error: query.error,
    isLoading: query.isPending,
  };
}
