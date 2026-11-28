import { Anchor, Badge, Group, Loader, Stack, Title } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { NavLink, Outlet, useParams } from "react-router";
import { CollectorProgressList } from "../components/CollectorProgressList.tsx";
import { DemoBanner } from "../components/DemoBanner.tsx";
import { ErrorState } from "../components/ErrorState.tsx";
import { useInvestigation } from "../hooks/useInvestigation.ts";
import { useProgress } from "../hooks/useProgress.ts";
import { en } from "../i18n/en.ts";
import type { InvestigationRead, InvestigationStatus } from "../types/index.ts";

export interface InvestigationOutletContext {
  investigation: InvestigationRead;
  /** Live status (from the progress poll); it can be ahead of `investigation.status`. */
  status: InvestigationStatus;
  collectors: ReturnType<typeof useProgress>["collectors"];
}

export function InvestigationPage() {
  const { id = "" } = useParams();
  const queryClient = useQueryClient();
  const investigation = useInvestigation(id);
  const progress = useProgress(id);

  // When the run ends, refresh what it changed (the poll already stopped by itself): the investigation
  // row and its targets, since pivots add new ones during the run.
  const wasRunning = useRef(false);
  useEffect(() => {
    if (progress.isRunning) wasRunning.current = true;
    else if (wasRunning.current) {
      wasRunning.current = false;
      void queryClient.invalidateQueries({ queryKey: ["investigation", id] });
      void queryClient.invalidateQueries({ queryKey: ["targets", id] });
    }
  }, [progress.isRunning, queryClient, id]);

  if (investigation.isError) return <ErrorState error={investigation.error} onRetry={() => void investigation.refetch()} />;
  if (!investigation.data) return <Loader aria-label={en.common.loading} />;
  const data = investigation.data;
  const synthetic = data.is_synthetic || progress.isSynthetic;
  const status = progress.error ? data.status : progress.status;

  return (
    <Stack gap="md">
      {synthetic && <DemoBanner />}
      <Group justify="space-between">
        <Title order={1} size="h2">
          {data.name}
        </Title>
        <Badge size="lg" variant="light" color={status === "failed" ? "red" : status === "completed_with_warnings" ? "yellow" : "blue"}>
          {en.status[status]}
        </Badge>
      </Group>

      <section aria-label={en.progress.title}>
        {progress.error ? (
          <ErrorState error={progress.error} />
        ) : (
          <CollectorProgressList
            collectors={progress.collectors}
            status={status}
            total={progress.total}
            finished={progress.finished}
          />
        )}
      </section>

      <nav aria-label="Investigation sections">
        <Group gap="lg">
          <Anchor component={NavLink} to="summary">
            {en.summary.tab}
          </Anchor>
          <Anchor component={NavLink} to="findings">
            {en.findings.title}
          </Anchor>
        </Group>
      </nav>

      <Outlet context={{ investigation: data, status, collectors: progress.collectors } satisfies InvestigationOutletContext} />
    </Stack>
  );
}
