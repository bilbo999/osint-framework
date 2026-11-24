import { MantineProvider } from "@mantine/core";
import { Notifications } from "@mantine/notifications";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { type ReactNode, useEffect, useState } from "react";
import { Navigate, type RouteObject, RouterProvider, createBrowserRouter, useLocation } from "react-router";
import { AppLayout } from "./components/AppLayout.tsx";
import { EmptyState } from "./components/EmptyState.tsx";
import { useAuth } from "./hooks/useAuth.ts";
import { en } from "./i18n/en.ts";
import { DashboardPage } from "./pages/DashboardPage.tsx";
import { FindingsTab } from "./pages/FindingsTab.tsx";
import { InvestigationListPage } from "./pages/InvestigationListPage.tsx";
import { InvestigationPage } from "./pages/InvestigationPage.tsx";
import { LoginPage } from "./pages/LoginPage.tsx";
import { SummaryTab } from "./pages/SummaryTab.tsx";
import { ApiError, setUnauthorizedHandler } from "./services/http.ts";

import "@mantine/core/styles.css";
import "@mantine/notifications/styles.css";

export function makeQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        // Client errors (4xx) will not fix themselves: do not retry them.
        retry: (count, error) => !(error instanceof ApiError && error.status < 500 && error.status !== 0) && count < 2,
        refetchOnWindowFocus: false,
      },
    },
  });
}

function RequireAuth({ children }: { children: ReactNode }) {
  const { user, isLoading } = useAuth();
  const location = useLocation();
  if (isLoading) return null;
  if (!user) return <Navigate to="/login" replace state={{ from: location.pathname + location.search }} />;
  return children;
}

/** Sections that Phase 9b fills in: registered now so the URLs are stable. */
function ComingSoon() {
  return <EmptyState title={en.common.comingSoon} />;
}

export const routes: RouteObject[] = [
  { path: "/login", element: <LoginPage /> },
  {
    element: (
      <RequireAuth>
        <AppLayout />
      </RequireAuth>
    ),
    children: [
      { index: true, element: <DashboardPage /> },
      { path: "investigations", element: <InvestigationListPage /> },
      {
        path: "investigations/:id",
        element: <InvestigationPage />,
        children: [
          { index: true, element: <Navigate to="summary" replace /> },
          { path: "summary", element: <SummaryTab /> },
          { path: "findings", element: <FindingsTab /> },
          { path: "graph", element: <ComingSoon /> },
          { path: "timeline", element: <ComingSoon /> },
          { path: "evidence", element: <ComingSoon /> },
          { path: "exposure", element: <ComingSoon /> },
          { path: "reports", element: <ComingSoon /> },
        ],
      },
      { path: "settings/collectors", element: <ComingSoon /> },
      { path: "*", element: <Navigate to="/" replace /> },
    ],
  },
];

export default function App() {
  const [queryClient] = useState(makeQueryClient);
  const [router] = useState(() => createBrowserRouter(routes));
  // An expired session on any request: drop cached data and go to the login page.
  useEffect(() => {
    setUnauthorizedHandler(() => {
      queryClient.clear();
      void router.navigate("/login");
    });
  }, [queryClient, router]);
  return (
    <MantineProvider defaultColorScheme="auto">
      <Notifications />
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </MantineProvider>
  );
}
