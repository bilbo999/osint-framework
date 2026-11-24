import { Alert, Button, Card, PasswordInput, Stack, TextInput, Title } from "@mantine/core";
import { type FormEvent, useState } from "react";
import { Navigate, useLocation, useNavigate } from "react-router";
import { useAuth } from "../hooks/useAuth.ts";
import { en } from "../i18n/en.ts";
import { ApiError } from "../services/http.ts";

export function LoginPage() {
  const { user, login } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const from = (location.state as { from?: string } | null)?.from ?? "/";
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [errors, setErrors] = useState<{ email?: string; password?: string }>({});

  if (user) return <Navigate to={from} replace />;

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    const next = {
      email: email.trim() ? undefined : en.login.emailRequired,
      password: password ? undefined : en.login.passwordRequired,
    };
    setErrors(next);
    if (next.email || next.password) return;
    login.mutate({ email: email.trim(), password }, { onSuccess: () => void navigate(from, { replace: true }) });
  };

  const rejected = login.error instanceof ApiError && login.error.status === 401;
  return (
    <Card withBorder padding="xl" maw={400} mx="auto" mt={80}>
      <form onSubmit={onSubmit} noValidate>
        <Stack gap="md">
          <Title order={1} size="h2">
            {en.login.title}
          </Title>
          {login.isError && (
            <Alert color="red" role="alert">
              {rejected ? en.login.invalid : en.common.error}
            </Alert>
          )}
          <TextInput
            label={en.login.email}
            type="email"
            autoComplete="username"
            value={email}
            onChange={(e) => setEmail(e.currentTarget.value)}
            error={errors.email}
            autoFocus
          />
          <PasswordInput
            label={en.login.password}
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.currentTarget.value)}
            error={errors.password}
          />
          <Button type="submit" loading={login.isPending}>
            {en.login.submit}
          </Button>
        </Stack>
      </form>
    </Card>
  );
}
