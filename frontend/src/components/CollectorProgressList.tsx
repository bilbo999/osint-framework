import { Alert, Group, List, Loader, Progress, Stack, Text, ThemeIcon } from "@mantine/core";
import { IconAlertTriangle, IconCheck, IconCircle, IconX } from "@tabler/icons-react";
import { en } from "../i18n/en.ts";
import type { CollectorProgress, CollectorRunStatus, InvestigationStatus } from "../types/index.ts";

type Visual = "done" | "running" | "waiting" | "problem" | "skipped";

const VISUAL: Record<CollectorRunStatus, Visual> = {
  success: "done",
  running: "running",
  pending: "waiting",
  skipped: "skipped",
  timeout: "problem",
  error: "problem",
  rate_limited: "problem",
  circuit_open: "problem",
};

export function visualOf(status: CollectorRunStatus): Visual {
  return VISUAL[status];
}

function Marker({ visual }: { visual: Visual }) {
  switch (visual) {
    case "done":
      return (
        <ThemeIcon color="teal" size="sm" radius="xl" aria-hidden>
          <IconCheck size={14} />
        </ThemeIcon>
      );
    case "running":
      return <Loader size="sm" aria-hidden />;
    case "problem":
      return (
        <ThemeIcon color="red" size="sm" radius="xl" aria-hidden>
          <IconX size={14} />
        </ThemeIcon>
      );
    default:
      return (
        <ThemeIcon color="gray" variant="light" size="sm" radius="xl" aria-hidden>
          <IconCircle size={14} />
        </ThemeIcon>
      );
  }
}

// What to show when one collector ran on several targets (pivots): the least finished state wins.
const PRECEDENCE: Visual[] = ["running", "waiting", "problem", "done", "skipped"];

export interface CollectorRow {
  collector: string;
  visual: Visual;
  findings: number;
}

/** `/progress` has one entry per (collector, target); users care about one line per collector. */
export function groupByCollector(collectors: CollectorProgress[]): CollectorRow[] {
  const rows = new Map<string, CollectorRow>();
  for (const c of collectors) {
    const visual = visualOf(c.status);
    const row = rows.get(c.collector);
    if (!row) rows.set(c.collector, { collector: c.collector, visual, findings: c.findings });
    else {
      row.findings += c.findings;
      if (PRECEDENCE.indexOf(visual) < PRECEDENCE.indexOf(row.visual)) row.visual = visual;
    }
  }
  return [...rows.values()];
}

export interface CollectorProgressListProps {
  collectors: CollectorProgress[];
  status: InvestigationStatus;
  total: number;
  finished: number;
}

/** ✓ done · spinner/bar running · ○ waiting · ✗ problem. Failures warn but never hide results. */
export function CollectorProgressList({ collectors, status, total, finished }: CollectorProgressListProps) {
  const rows = groupByCollector(collectors);
  const failed = collectors.filter((c) => visualOf(c.status) === "problem");
  const percent = total > 0 ? Math.round((finished / total) * 100) : 0;
  return (
    <Stack gap="sm" aria-label={en.progress.title}>
      {(status === "queued" || status === "running") && (
        <Progress value={percent} animated aria-label={en.progress.title} />
      )}
      {status === "failed" && (
        <Alert color="red" title={en.progress.failedTitle} role="alert">
          {en.progress.failedBody}
        </Alert>
      )}
      {status === "completed_with_warnings" && (
        <Alert color="yellow" icon={<IconAlertTriangle aria-hidden />} title={en.progress.warningTitle} role="alert">
          {en.progress.warningBody} {[...new Set(failed.map((c) => c.collector))].join(", ")}
        </Alert>
      )}
      {rows.length === 0 ? (
        <Text size="sm" c="dimmed">
          {en.progress.none}
        </Text>
      ) : (
        <List listStyleType="none" spacing="xs">
          {rows.map((c) => {
            const visual = c.visual;
            return (
              <List.Item key={c.collector} data-status={visual}>
                <Group gap="sm" wrap="nowrap">
                  <Marker visual={visual} />
                  <Text size="sm" fw={500}>
                    {c.collector}
                  </Text>
                  <Text size="sm" c="dimmed">
                    {en.progress[visual]}
                    {visual === "done" ? ` · ${en.progress.findings(c.findings)}` : ""}
                  </Text>
                </Group>
              </List.Item>
            );
          })}
        </List>
      )}
    </Stack>
  );
}
