import { Group, RingProgress, Stack, Text, Tooltip } from "@mantine/core";
import { en } from "../i18n/en.ts";

export interface ScoreGaugeProps {
  value: number;
  max: number;
  label: string;
  /** Share of the scale that could be measured (0–1); `null` for scores of the previous scale. */
  coverage: number | null;
  /** Version of the scale (a hash), shown abbreviated next to the coverage explanation. */
  scaleVersion?: string | null;
}

/** Exposure score ring. Presentation only: it invents no risk bands (thresholds live in scoring.yaml). */
export function ScoreGauge({ value, max, label, coverage, scaleVersion }: ScoreGaugeProps) {
  const percent = max > 0 ? Math.min(100, (value / max) * 100) : 0;
  const shown = Math.round(value);
  return (
    <Group gap="md" wrap="nowrap">
      <Stack align="center" gap={4} role="img" aria-label={`${label}: ${shown} / ${max}`}>
        <RingProgress
          size={140}
          thickness={14}
          roundCaps
          sections={[{ value: percent, color: coverage === null ? "gray" : "blue" }]}
          label={
            <Text ta="center" fw={700} size="xl" aria-hidden>
              {shown}
            </Text>
          }
        />
        <Text size="sm" c="dimmed" aria-hidden>
          {label} (0–{max})
        </Text>
      </Stack>
      {coverage === null ? (
        <Text size="sm" c="dimmed" maw={140}>
          {en.summary.legacyScale}
        </Text>
      ) : (
        <Tooltip
          label={
            <>
              {en.summary.coverageHelp}
              {scaleVersion && (
                <Text size="xs" mt={4}>
                  {en.summary.scaleVersion(scaleVersion.slice(0, 8))}
                </Text>
              )}
            </>
          }
          events={{ hover: true, focus: true, touch: true }}
          multiline
          w={280}
          withArrow
        >
          <Text size="sm" fw={500} tabIndex={0} td="underline" style={{ textDecorationStyle: "dotted" }}>
            {en.summary.coverage(Math.round(coverage * 100))}
          </Text>
        </Tooltip>
      )}
    </Group>
  );
}
