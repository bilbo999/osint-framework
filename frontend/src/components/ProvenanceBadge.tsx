import { Badge, Tooltip } from "@mantine/core";
import { en } from "../i18n/en.ts";
import type { ProvenanceKind } from "../types/index.ts";

const COLORS: Record<ProvenanceKind, string> = {
  OBSERVED: "teal",
  DERIVED: "blue",
  INFERRED: "orange",
  CORRELATED: "orange",
};

export function isInference(kind: ProvenanceKind): boolean {
  return kind === "INFERRED" || kind === "CORRELATED";
}

/** Inferences get their own colour and wording: they are never shown as facts (CLAUDE.md rule 3). */
export function ProvenanceBadge({ kind }: { kind: ProvenanceKind }) {
  const badge = (
    <Badge color={COLORS[kind]} variant={isInference(kind) ? "outline" : "light"} data-provenance={kind}>
      {en.provenance[kind]}
    </Badge>
  );
  return isInference(kind) ? <Tooltip label={en.provenance.inferenceHint}>{badge}</Tooltip> : badge;
}
