import { Group, Progress, Text } from "@mantine/core";
import { en } from "../i18n/en.ts";

/** Confidence is 0–1 in the API; shown as a percentage with a text value (not colour only). */
export function ConfidenceMeter({ value, label = en.findings.confidence }: { value: number; label?: string }) {
  const percent = Math.round(Math.min(1, Math.max(0, value)) * 100);
  return (
    <Group gap="xs" wrap="nowrap">
      <Progress value={percent} w={60} size="sm" aria-label={label} />
      <Text size="sm" component="span">
        {percent}%
      </Text>
    </Group>
  );
}
