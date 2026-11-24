import { Badge, Text } from "@mantine/core";
import { en } from "../i18n/en.ts";
import type { Severity } from "../types/index.ts";

const COLORS: Record<Severity, string> = {
  info: "gray",
  low: "blue",
  medium: "yellow",
  high: "orange",
  critical: "red",
};

export function SeverityBadge({ severity }: { severity: Severity | null | undefined }) {
  if (!severity) {
    return (
      <Text span c="dimmed" aria-label="No severity">
        –
      </Text>
    );
  }
  return <Badge color={COLORS[severity]}>{en.severity[severity]}</Badge>;
}
