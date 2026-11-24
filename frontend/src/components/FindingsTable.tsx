import { Button, Group, MultiSelect, NativeSelect, Skeleton, Stack, Table, Text, UnstyledButton } from "@mantine/core";
import { IconChevronDown, IconChevronUp, IconSelector } from "@tabler/icons-react";
import { useMemo, useState } from "react";
import { FINDINGS_PAGE_SIZE } from "../config.ts";
import { useFindings } from "../hooks/useFindings.ts";
import { en } from "../i18n/en.ts";
import type { FindingRead, FindingType, ProvenanceKind, Severity } from "../types/index.ts";
import { ConfidenceMeter } from "./ConfidenceMeter.tsx";
import { EmptyState } from "./EmptyState.tsx";
import { ErrorState } from "./ErrorState.tsx";
import { ProvenanceBadge } from "./ProvenanceBadge.tsx";
import { SeverityBadge } from "./SeverityBadge.tsx";

export interface FindingsTableProps {
  investigationId: string;
  initialFilters?: { type?: FindingType[]; minConfidence?: number; provenance?: ProvenanceKind[] };
  onSelect?: (findingId: string) => void;
}

type SortKey = "type" | "value" | "source" | "confidence" | "timestamp" | "severity" | "provenance";
type SortState = { key: SortKey; dir: "asc" | "desc" } | null;

const SEVERITY_RANK: Record<Severity, number> = { info: 0, low: 1, medium: 2, high: 3, critical: 4 };

// Mirrors the FindingType enum for the filter (the generated types only expose it as a union).
const FINDING_TYPES: FindingType[] = [
  "domain", "subdomain", "tld", "ip_address", "email", "username", "phone", "url", "person_name",
  "organization", "certificate", "mx_record", "ns_record", "txt_record", "spf_policy", "dmarc_policy",
  "domain_registration", "network_registration", "reverse_dns", "autonomous_system", "geolocation",
  "email_validation", "phone_metadata", "gravatar_profile", "account_presence", "breach_exposure",
  "technology",
];
const PROVENANCES: ProvenanceKind[] = ["OBSERVED", "DERIVED", "INFERRED", "CORRELATED"];
const CONFIDENCE_OPTIONS = [0, 0.5, 0.7, 0.9];

export const humanize = (text: string): string => text.replace(/_/g, " ");

function compare(a: FindingRead, b: FindingRead, key: SortKey): number {
  switch (key) {
    case "confidence":
      return a.confidence - b.confidence;
    case "timestamp":
      return Date.parse(a.timestamp) - Date.parse(b.timestamp);
    case "severity":
      return (a.severity ? SEVERITY_RANK[a.severity] : -1) - (b.severity ? SEVERITY_RANK[b.severity] : -1);
    case "provenance":
      return a.provenance_kind.localeCompare(b.provenance_kind);
    default:
      return a[key].localeCompare(b[key]);
  }
}

function SortHeader({
  label,
  sortKey,
  sort,
  onSort,
}: {
  label: string;
  sortKey: SortKey;
  sort: SortState;
  onSort: (key: SortKey) => void;
}) {
  const active = sort?.key === sortKey ? sort.dir : null;
  const Icon = active === "asc" ? IconChevronUp : active === "desc" ? IconChevronDown : IconSelector;
  return (
    <Table.Th aria-sort={active === "asc" ? "ascending" : active === "desc" ? "descending" : "none"}>
      <UnstyledButton onClick={() => onSort(sortKey)} aria-label={en.findings.sortBy(label)}>
        <Group gap={4} wrap="nowrap">
          <Text fw={600} size="sm">
            {label}
          </Text>
          <Icon size={14} aria-hidden />
        </Group>
      </UnstyledButton>
    </Table.Th>
  );
}

/**
 * Filters and paging go to the server (the API has no sort parameter yet): sorting reorders the
 * current page only. `value` is rendered as text (React escapes it); never as HTML.
 */
export function FindingsTable({ investigationId, initialFilters, onSelect }: FindingsTableProps) {
  const [types, setTypes] = useState<FindingType[]>(initialFilters?.type ?? []);
  const [minConfidence, setMinConfidence] = useState(initialFilters?.minConfidence ?? 0);
  // The API takes one provenance per request: only the first initial value is applied.
  const [provenance, setProvenance] = useState<ProvenanceKind | "">(initialFilters?.provenance?.[0] ?? "");
  const [page, setPage] = useState(1);
  const [sort, setSort] = useState<SortState>(null);

  const query = useFindings({
    investigationId,
    types: types.length ? types : undefined,
    minConfidence: minConfidence || undefined,
    provenance: provenance || undefined,
    limit: FINDINGS_PAGE_SIZE,
    offset: (page - 1) * FINDINGS_PAGE_SIZE,
  });

  const rows = useMemo(() => {
    const items = query.data?.items ?? [];
    if (!sort) return items;
    const sign = sort.dir === "asc" ? 1 : -1;
    return [...items].sort((a, b) => sign * compare(a, b, sort.key));
  }, [query.data, sort]);

  const total = query.data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / FINDINGS_PAGE_SIZE));

  const onSort = (key: SortKey) =>
    setSort((current) =>
      current?.key !== key ? { key, dir: "asc" } : current.dir === "asc" ? { key, dir: "desc" } : null,
    );
  const resetPage = <T,>(setter: (value: T) => void) => (value: T) => {
    setter(value);
    setPage(1);
  };

  return (
    <Stack gap="md">
      <Group align="flex-end" gap="md">
        <MultiSelect
          label={en.findings.filterType}
          data={FINDING_TYPES.map((t) => ({ value: t, label: humanize(t) }))}
          value={types}
          onChange={(v) => resetPage(setTypes)(v as FindingType[])}
          searchable
          clearable
          comboboxProps={{ withinPortal: false }}
          miw={240}
        />
        <NativeSelect
          label={en.findings.filterConfidence}
          value={String(minConfidence)}
          onChange={(e) => resetPage(setMinConfidence)(Number(e.currentTarget.value))}
          data={CONFIDENCE_OPTIONS.map((c) => ({
            value: String(c),
            label: c === 0 ? en.findings.any : `≥ ${Math.round(c * 100)}%`,
          }))}
        />
        <NativeSelect
          label={en.findings.filterProvenance}
          value={provenance}
          onChange={(e) => resetPage(setProvenance)(e.currentTarget.value as ProvenanceKind | "")}
          data={[
            { value: "", label: en.findings.any },
            ...PROVENANCES.map((p) => ({ value: p, label: `${en.provenance[p]}${p === "CORRELATED" ? " (correlated)" : p === "INFERRED" ? " (inferred)" : ""}` })),
          ]}
        />
      </Group>

      {query.isError ? (
        <ErrorState error={query.error} onRetry={() => void query.refetch()} />
      ) : query.isPending ? (
        <Skeleton height={160} aria-label={en.common.loading} />
      ) : rows.length === 0 ? (
        <EmptyState title={en.findings.empty} hint={en.findings.emptyHint} />
      ) : (
        <Table.ScrollContainer minWidth={760}>
          <Table striped highlightOnHover aria-label={en.findings.title}>
            <Table.Thead>
              <Table.Tr>
                <SortHeader label={en.findings.type} sortKey="type" sort={sort} onSort={onSort} />
                <SortHeader label={en.findings.value} sortKey="value" sort={sort} onSort={onSort} />
                <SortHeader label={en.findings.source} sortKey="source" sort={sort} onSort={onSort} />
                <SortHeader label={en.findings.confidence} sortKey="confidence" sort={sort} onSort={onSort} />
                <SortHeader label={en.findings.timestamp} sortKey="timestamp" sort={sort} onSort={onSort} />
                <SortHeader label={en.findings.severity} sortKey="severity" sort={sort} onSort={onSort} />
                <SortHeader label={en.findings.provenance} sortKey="provenance" sort={sort} onSort={onSort} />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {rows.map((f) => (
                <Table.Tr key={f.id}>
                  <Table.Td>{humanize(f.type)}</Table.Td>
                  <Table.Td style={{ wordBreak: "break-all" }}>
                    {onSelect ? (
                      <UnstyledButton onClick={() => onSelect(f.id)} c="blue" td="underline">
                        {f.value}
                      </UnstyledButton>
                    ) : (
                      f.value
                    )}
                  </Table.Td>
                  <Table.Td>{f.source}</Table.Td>
                  <Table.Td>
                    <ConfidenceMeter value={f.confidence} />
                  </Table.Td>
                  <Table.Td>
                    <time dateTime={f.timestamp}>{new Date(f.timestamp).toLocaleString()}</time>
                  </Table.Td>
                  <Table.Td>
                    <SeverityBadge severity={f.severity} />
                  </Table.Td>
                  <Table.Td>
                    <ProvenanceBadge kind={f.provenance_kind} />
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}

      <Group justify="space-between">
        <Text size="sm" c="dimmed" aria-live="polite">
          {en.findings.total(total)}
        </Text>
        <Group gap="xs">
          <Button variant="default" size="xs" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
            {en.common.previous}
          </Button>
          <Text size="sm">{en.findings.pageOf(page, pages)}</Text>
          <Button variant="default" size="xs" disabled={page >= pages} onClick={() => setPage((p) => p + 1)}>
            {en.common.next}
          </Button>
        </Group>
      </Group>
    </Stack>
  );
}
