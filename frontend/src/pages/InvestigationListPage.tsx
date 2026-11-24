import { Anchor, Badge, Button, Group, Skeleton, Stack, Table, Text, Title } from "@mantine/core";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router";
import { EmptyState } from "../components/EmptyState.tsx";
import { ErrorState } from "../components/ErrorState.tsx";
import { en } from "../i18n/en.ts";
import { listInvestigations } from "../services/investigations.ts";

const PAGE_SIZE = 25;

export function InvestigationListPage() {
  const [page, setPage] = useState(1);
  const query = useQuery({
    queryKey: ["investigations", page],
    queryFn: ({ signal }) => listInvestigations({ limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE }, signal),
    placeholderData: keepPreviousData,
  });
  const pages = Math.max(1, Math.ceil((query.data?.total ?? 0) / PAGE_SIZE));

  return (
    <Stack gap="md">
      <Title order={1} size="h2">
        {en.list.title}
      </Title>
      {query.isError ? (
        <ErrorState error={query.error} onRetry={() => void query.refetch()} />
      ) : query.isPending ? (
        <Skeleton height={120} aria-label={en.common.loading} />
      ) : query.data.items.length === 0 ? (
        <EmptyState title={en.list.empty} hint={en.list.emptyHint} />
      ) : (
        <>
          <Table.ScrollContainer minWidth={480}>
            <Table striped aria-label={en.list.title}>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{en.list.name}</Table.Th>
                  <Table.Th>{en.list.status}</Table.Th>
                  <Table.Th>{en.list.created}</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {query.data.items.map((inv) => (
                  <Table.Tr key={inv.id}>
                    <Table.Td>
                      <Group gap="xs">
                        <Anchor component={Link} to={`/investigations/${inv.id}/summary`}>
                          {inv.name}
                        </Anchor>
                        {inv.is_synthetic && (
                          <Badge color="yellow" variant="filled" size="xs">
                            DEMO
                          </Badge>
                        )}
                      </Group>
                    </Table.Td>
                    <Table.Td>{en.status[inv.status]}</Table.Td>
                    <Table.Td>
                      <time dateTime={inv.created_at}>{new Date(inv.created_at).toLocaleString()}</time>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
          <Group justify="flex-end" gap="xs">
            <Button variant="default" size="xs" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
              {en.common.previous}
            </Button>
            <Text size="sm">{en.findings.pageOf(page, pages)}</Text>
            <Button variant="default" size="xs" disabled={page >= pages} onClick={() => setPage((p) => p + 1)}>
              {en.common.next}
            </Button>
          </Group>
        </>
      )}
    </Stack>
  );
}
