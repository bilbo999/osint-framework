import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import * as authService from "../services/auth.ts";
import { ApiError } from "../services/http.ts";

export const ME_KEY = ["me"] as const;

export function useAuth() {
  const queryClient = useQueryClient();
  const meQuery = useQuery({
    queryKey: ME_KEY,
    queryFn: ({ signal }) => authService.me(signal),
    // 401 just means "signed out"; anything else may be transient.
    retry: (count, error) => !(error instanceof ApiError && error.status === 401) && count < 2,
    staleTime: 5 * 60_000,
  });

  const loginMutation = useMutation({
    mutationFn: (credentials: { email: string; password: string }) =>
      authService.login(credentials.email, credentials.password),
    onSuccess: (result) => {
      queryClient.setQueryData(ME_KEY, result.user);
    },
  });

  const logoutMutation = useMutation({
    mutationFn: authService.logout,
    onSettled: () => {
      queryClient.clear();
    },
  });

  return {
    user: meQuery.data ?? null,
    isLoading: meQuery.isPending,
    login: loginMutation,
    logout: logoutMutation,
  };
}
