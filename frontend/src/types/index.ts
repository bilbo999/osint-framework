// Friendly aliases over the generated OpenAPI types (src/types/openapi.d.ts, `npm run gen:api`).
import type { components } from "./openapi.d.ts";

type Schemas = components["schemas"];

export type Problem = Schemas["Problem"];
export type UserRead = Schemas["UserRead"];
export type LoginResponse = Schemas["LoginResponse"];
export type InvestigationRead = Schemas["InvestigationRead"];
export type InvestigationStatus = Schemas["InvestigationStatus"];
export type TargetType = Schemas["TargetType"];
export type TargetRead = Schemas["TargetRead"];
export type ScanAccepted = Schemas["ScanAccepted"];
export type ProgressRead = Schemas["ProgressRead"];
export type CollectorProgress = Schemas["CollectorProgressRead"];
export type CollectorRunStatus = Schemas["CollectorRunStatus"];
export type CollectorRead = Schemas["CollectorRead"];
export type FindingRead = Schemas["FindingRead"];
export type FindingType = Schemas["FindingType"];
export type ProvenanceKind = Schemas["ProvenanceKind"];
export type Severity = Schemas["Severity"];
export type ExposureScoreRead = Schemas["ExposureScoreRead"];

export interface Page<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
}
