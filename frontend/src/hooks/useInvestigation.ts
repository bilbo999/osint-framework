import { useQuery } from "@tanstack/react-query";
import { listCollectors } from "../services/collectors.ts";
import { countOf, getInvestigation, listTargets } from "../services/investigations.ts";
import { getLatestScore } from "../services/scores.ts";
import { listFindings } from "../services/findings.ts";

export function useInvestigation(id: string) {
  return useQuery({
    queryKey: ["investigation", id],
    queryFn: ({ signal }) => getInvestigation(id, signal),
  });
}

export function useTargets(id: string) {
  return useQuery({
    queryKey: ["targets", id],
    queryFn: ({ signal }) => listTargets(id, signal),
  });
}

/** Everything the summary tab shows. `enabled` lets the page wait until the run has produced data. */
export function useSummaryData(id: string, status: string | undefined) {
  // `status` is in every key: when the run finishes the numbers are recomputed.
  const score = useQuery({
    queryKey: ["score", id, status],
    queryFn: ({ signal }) => getLatestScore(id, signal),
  });
  const findingsCount = useQuery({
    queryKey: ["findings-count", id, status],
    queryFn: async ({ signal }) =>
      (await listFindings({ investigationId: id, limit: 1, offset: 0 }, signal)).total,
  });
  const entities = useQuery({
    queryKey: ["entities-count", id, status],
    queryFn: ({ signal }) => countOf("entities", id, signal),
  });
  const relationships = useQuery({
    queryKey: ["relationships-count", id, status],
    queryFn: ({ signal }) => countOf("relationships", id, signal),
  });
  const collectors = useQuery({
    queryKey: ["collectors"],
    queryFn: ({ signal }) => listCollectors(signal),
    staleTime: 60_000,
  });
  return { score, findingsCount, entities, relationships, collectors };
}
