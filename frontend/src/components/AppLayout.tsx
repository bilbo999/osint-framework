import { Anchor, AppShell, Button, Container, Group, Text } from "@mantine/core";
import { IconLogout } from "@tabler/icons-react";
import { Link, NavLink, Outlet, useNavigate } from "react-router";
import { useAuth } from "../hooks/useAuth.ts";
import { en } from "../i18n/en.ts";

export function AppLayout() {
  const { user, logout } = useAuth();
  const navigate = useNavigate();
  const onLogout = () => logout.mutate(undefined, { onSettled: () => void navigate("/login") });
  return (
    <AppShell header={{ height: 56 }} padding="md">
      <AppShell.Header>
        <Group h="100%" px="md" justify="space-between">
          <Group gap="lg">
            <Anchor component={Link} to="/" fw={700} underline="never" c="inherit">
              {en.appName}
            </Anchor>
            <nav aria-label="Main">
              <Group gap="md">
                <Anchor component={NavLink} to="/" end size="sm">
                  {en.nav.newInvestigation}
                </Anchor>
                <Anchor component={NavLink} to="/investigations" size="sm">
                  {en.nav.investigations}
                </Anchor>
              </Group>
            </nav>
          </Group>
          <Group gap="sm">
            {user && (
              <Text size="sm" c="dimmed">
                {user.email}
              </Text>
            )}
            <Button variant="subtle" size="xs" leftSection={<IconLogout size={16} aria-hidden />} onClick={onLogout}>
              {en.nav.logout}
            </Button>
          </Group>
        </Group>
      </AppShell.Header>
      <AppShell.Main>
        <Container size="lg" px={0}>
          <Outlet />
        </Container>
      </AppShell.Main>
    </AppShell>
  );
}
