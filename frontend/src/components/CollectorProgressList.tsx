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

export interface CollectorProgressListProps {
  collectors: CollectorProgress[];
  status: InvestigationStatus;
  total: number;
  finished: number;
}

/** ✓ done · spinner/bar running · ○ waiting · ✗ problem. Failures warn but never hide results. */
export function CollectorProgressList({ collectors, status, total, finished }: CollectorProgressListProps) {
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
      {collectors.length === 0 ? (
        <Text size="sm" c="dimmed">
          {en.progress.none}
        </Text>
      ) : (
        <List listStyleType="none" spacing="xs">
          {collectors.map((c) => {
            const visual = visualOf(c.status);
            return (
              <List.Item key={`${c.collector}:${c.target_id}`} data-status={visual}>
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
