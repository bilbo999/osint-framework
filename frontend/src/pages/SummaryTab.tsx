import { Badge, Card, Group, SimpleGrid, Stack, Text, Title } from "@mantine/core";
import { useOutletContext } from "react-router";
import { ConfidenceMeter } from "../components/ConfidenceMeter.tsx";
import { ErrorState } from "../components/ErrorState.tsx";
import { ScoreGauge } from "../components/ScoreGauge.tsx";
import { useSummaryData, useTargets } from "../hooks/useInvestigation.ts";
import { en } from "../i18n/en.ts";
import type { InvestigationOutletContext } from "./InvestigationPage.tsx";

function Stat({ label, value }: { label: string; value: number | undefined }) {
  return (
    <Card withBorder padding="md">
      <Text size="sm" c="dimmed">
        {label}
      </Text>
      <Text fz={28} fw={700} aria-label={`${label}: ${value ?? "…"}`}>
        {value ?? "…"}
      </Text>
    </Card>
  );
}

export function SummaryTab() {
  const { investigation, status, collectors } = useOutletContext<InvestigationOutletContext>();
  const { score, findingsCount, entities, relationships, collectors: catalog } = useSummaryData(
    investigation.id,
    status,
  );
  const targets = useTargets(investigation.id);

  // "Sources used": the source of every collector that produced data in this run.
  const sourceByCollector = new Map((catalog.data ?? []).map((c) => [c.name, c.source]));
  const sources = [
    ...new Set(
      collectors
        .filter((c) => c.status === "success" && c.findings > 0)
        .map((c) => sourceByCollector.get(c.collector) ?? c.collector),
    ),
  ];

  const error = score.error ?? findingsCount.error ?? entities.error ?? relationships.error;
  if (error) return <ErrorState error={error} onRetry={() => void score.refetch()} />;

  return (
    <Stack gap="lg">
      <Group gap="xs">
        <Text c="dimmed">{en.summary.target}:</Text>
        {(targets.data?.items ?? []).map((t) => (
          <Badge key={t.id} variant="outline" size="lg" tt="none">
            {t.value}
          </Badge>
        ))}
      </Group>

      <Card withBorder padding="lg">
        <Group align="center" gap="xl" wrap="wrap">
          {score.data ? (
            <ScoreGauge value={score.data.total} max={score.data.total_max} label={en.summary.exposure} />
          ) : (
            <Text c="dimmed">{score.isPending ? en.common.loading : en.summary.noScore}</Text>
          )}
          <Stack gap={4} maw={420}>
            <Title order={2} size="h4">
              {en.summary.exposure}
            </Title>
            <Text size="sm" c="dimmed">
              {en.summary.exposureHelp}
            </Text>
            {score.data && (
              <Stack gap={2} mt="sm">
                <Text size="sm" fw={500}>
                  {en.summary.confidence}
                </Text>
                <ConfidenceMeter value={score.data.confidence} label={en.summary.confidence} />
                <Text size="xs" c="dimmed">
                  {en.summary.confidenceHelp}
                </Text>
              </Stack>
            )}
          </Stack>
        </Group>
      </Card>

      <SimpleGrid cols={{ base: 1, xs: 3 }}>
        <Stat label={en.summary.findings} value={findingsCount.data} />
        <Stat label={en.summary.entities} value={entities.data} />
        <Stat label={en.summary.relationships} value={relationships.data} />
      </SimpleGrid>

      <Stack gap="xs">
        <Title order={2} size="h4">
          {en.summary.sources}
        </Title>
        {sources.length === 0 ? (
          <Text size="sm" c="dimmed">
            {en.summary.noSources}
          </Text>
        ) : (
          <Group gap="xs">
            {sources.map((s) => (
              <Badge key={s} variant="light" tt="none">
                {s}
              </Badge>
            ))}
          </Group>
        )}
      </Stack>
    </Stack>
  );
}
