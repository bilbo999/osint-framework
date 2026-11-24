import type { FindingRead, FindingType, Page, ProvenanceKind } from "../types/index.ts";
import { api, toQuery } from "./http.ts";

export interface FindingsQuery {
  investigationId: string;
  types?: FindingType[];
  minConfidence?: number;
  /** The API accepts a single provenance per request. */
  provenance?: ProvenanceKind;
  limit: number;
  offset: number;
}

export function listFindings(query: FindingsQuery, signal?: AbortSignal): Promise<Page<FindingRead>> {
  const qs = toQuery({
    investigation_id: query.investigationId,
    type: query.types,
    min_confidence: query.minConfidence ? query.minConfidence : undefined,
    provenance: query.provenance,
    limit: query.limit,
    offset: query.offset,
  });
  return api<Page<FindingRead>>(`/findings${qs}`, { signal });
}
