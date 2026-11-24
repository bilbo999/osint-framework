import { RingProgress, Stack, Text } from "@mantine/core";

/** Exposure score ring. Presentation only: it invents no risk bands (thresholds live in scoring.yaml). */
export function ScoreGauge({ value, max, label }: { value: number; max: number; label: string }) {
  const percent = max > 0 ? Math.min(100, (value / max) * 100) : 0;
  const shown = Math.round(value);
  return (
    <Stack align="center" gap={4} role="img" aria-label={`${label}: ${shown} / ${max}`}>
      <RingProgress
        size={140}
        thickness={14}
        roundCaps
        sections={[{ value: percent, color: "blue" }]}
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
  );
}
