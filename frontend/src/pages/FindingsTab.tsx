import { Stack, Title } from "@mantine/core";
import { useOutletContext } from "react-router";
import { FindingsTable } from "../components/FindingsTable.tsx";
import { en } from "../i18n/en.ts";
import type { InvestigationOutletContext } from "./InvestigationPage.tsx";

export function FindingsTab() {
  const { investigation } = useOutletContext<InvestigationOutletContext>();
  return (
    <Stack gap="md">
      <Title order={2} size="h4">
        {en.findings.title}
      </Title>
      <FindingsTable investigationId={investigation.id} />
    </Stack>
  );
}
