import type {
  InvestigationRead,
  Page,
  ProgressRead,
  ScanAccepted,
  TargetRead,
  TargetType,
} from "../types/index.ts";
import { api, toQuery } from "./http.ts";

export function createInvestigation(name: string): Promise<InvestigationRead> {
  return api<InvestigationRead>("/investigations", { method: "POST", json: { name } });
}

export function getInvestigation(id: string, signal?: AbortSignal): Promise<InvestigationRead> {
  return api<InvestigationRead>(`/investigations/${id}`, { signal });
}

export function listInvestigations(
  params: { limit: number; offset: number },
  signal?: AbortSignal,
): Promise<Page<InvestigationRead>> {
  return api<Page<InvestigationRead>>(`/investigations${toQuery(params)}`, { signal });
}

export function deleteInvestigation(id: string): Promise<void> {
  return api<void>(`/investigations/${id}`, { method: "DELETE" });
}

export function createTarget(
  investigationId: string,
  type: TargetType,
  value: string,
): Promise<TargetRead> {
  return api<TargetRead>("/targets", {
    method: "POST",
    json: { investigation_id: investigationId, type, value },
  });
}

export function listTargets(investigationId: string, signal?: AbortSignal): Promise<Page<TargetRead>> {
  return api<Page<TargetRead>>(`/targets${toQuery({ investigation_id: investigationId })}`, { signal });
}

export function scanInvestigation(id: string): Promise<ScanAccepted> {
  return api<ScanAccepted>(`/investigations/${id}/scan`, { method: "POST" });
}

export function getProgress(id: string, signal?: AbortSignal): Promise<ProgressRead> {
  return api<ProgressRead>(`/investigations/${id}/progress`, { signal });
}

/** `total` of a one-item page: the cheapest way to count what the API lists. */
export async function countOf(
  resource: "entities" | "relationships",
  investigationId: string,
  signal?: AbortSignal,
): Promise<number> {
  const page = await api<Page<unknown>>(
    `/${resource}${toQuery({ investigation_id: investigationId, limit: 1 })}`,
    { signal },
  );
  return page.total;
}
