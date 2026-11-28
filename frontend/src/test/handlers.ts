// MSW mocks. Only reserved example values (example.com, 192.0.2.0/24): no real data, no real APIs.
import { HttpResponse, http } from "msw";
import type {
  ExposureScoreRead,
  FindingRead,
  InvestigationRead,
  ProgressRead,
  TargetRead,
  UserRead,
} from "../types/index.ts";

export const INV_ID = "11111111-1111-4111-8111-111111111111";
const TARGET_ID = "22222222-2222-4222-8222-222222222222";
const NOW = "2026-01-01T00:00:00Z";

export const user: UserRead = {
  id: "33333333-3333-4333-8333-333333333333",
  email: "analyst@example.com",
  role: "analyst",
  is_active: true,
  created_at: NOW,
  last_login_at: null,
};

export const investigation = (over: Partial<InvestigationRead> = {}): InvestigationRead => ({
  id: INV_ID,
  name: "example.com",
  description: null,
  status: "completed",
  is_synthetic: false,
  created_at: NOW,
  updated_at: NOW,
  closed_at: null,
  ...over,
});

export const target: TargetRead = {
  id: TARGET_ID,
  investigation_id: INV_ID,
  type: "domain",
  value: "example.com",
  seeds: null,
  parent_target_id: null,
  pivot_depth: 0,
  created_at: NOW,
  is_synthetic: false,
};

export const progress = (over: Partial<ProgressRead> = {}): ProgressRead => ({
  investigation_id: INV_ID,
  status: "completed",
  total: 2,
  finished: 2,
  is_synthetic: false,
  collectors: [
    { collector: "dns_records", target_id: TARGET_ID, status: "success", findings: 3, duration_seconds: 0.4 },
    { collector: "whois_rdap", target_id: TARGET_ID, status: "success", findings: 2, duration_seconds: 0.9 },
  ],
  ...over,
});

export const finding = (n: number, over: Partial<FindingRead> = {}): FindingRead => ({
  id: `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`,
  investigation_id: INV_ID,
  target_id: TARGET_ID,
  type: "domain",
  value: `host${n}.example.com`,
  normalized_value: `host${n}.example.com`,
  raw_value: null,
  normalization_steps: [],
  source: "dns",
  source_url: null,
  collector: "dns_records",
  timestamp: NOW,
  confidence: 0.9,
  confidence_factors: null,
  severity: "info",
  provenance_kind: "OBSERVED",
  is_fact: true,
  is_inference: false,
  derived_from: [],
  evidence_id: null,
  relation_hint: null,
  metadata: {},
  is_synthetic: false,
  ...over,
});

export const score = (over: Partial<ExposureScoreRead> = {}): ExposureScoreRead => ({
  id: "44444444-4444-4444-8444-444444444444",
  investigation_id: INV_ID,
  total: 42,
  total_max: 100,
  categories: [],
  scoring_hash: "h",
  scoring_version: 1,
  computed_at: NOW,
  is_synthetic: false,
  confidence: 0.73,
  normalized_total: 51,
  attainable_max: 83,
  coverage: 0.83,
  scale_version: "a".repeat(64),
  reference_at: NOW,
  is_legacy_scale: false,
  ...over,
});

/** A category no collector could look at: `normalized` is null, never 0. */
export const notEvaluatedCategory: ExposureScoreRead["categories"][number] = {
  name: "credential",
  label: "Credential exposure",
  max_points: 25,
  raw_points: 0,
  score: 0,
  capped: false,
  is_synthetic: false,
  contributions: [],
  attainable_max: 0,
  coverage: 0,
  coverage_status: "not_evaluated",
  normalized: null,
};

const page = <T>(items: T[], total = items.length) => ({ items, total, limit: 25, offset: 0 });

export const handlers = [
  http.get("*/api/v1/auth/me", () => HttpResponse.json(user)),
  http.get("*/api/v1/investigations", () => HttpResponse.json(page([investigation()]))),
  http.get("*/api/v1/investigations/:id", () => HttpResponse.json(investigation())),
  http.get("*/api/v1/investigations/:id/progress", () => HttpResponse.json(progress())),
  http.get("*/api/v1/targets", () => HttpResponse.json(page([target]))),
  http.get("*/api/v1/findings", () => HttpResponse.json(page([finding(1)]))),
  http.get("*/api/v1/entities", () => HttpResponse.json(page([], 7))),
  http.get("*/api/v1/relationships", () => HttpResponse.json(page([], 4))),
  http.get("*/api/v1/collectors", () => HttpResponse.json([])),
  http.get("*/api/v1/scores/:id", () =>
    HttpResponse.json({ title: "Not found", status: 404, type: "urn:osint:problem:not-found" }, { status: 404 }),
  ),
];
