import { Alert, Button } from "@mantine/core";
import { IconAlertCircle } from "@tabler/icons-react";
import { en } from "../i18n/en.ts";
import { ApiError } from "../services/http.ts";

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 404) return en.common.notFound;
    return error.problem.detail ?? error.problem.title;
  }
  return en.common.error;
}

export function ErrorState({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  return (
    <Alert color="red" icon={<IconAlertCircle aria-hidden />} title={en.common.error} role="alert">
      {errorMessage(error)}
      {onRetry && (
        <Button mt="sm" size="xs" variant="light" color="red" onClick={onRetry} display="block">
          {en.common.retry}
        </Button>
      )}
    </Alert>
  );
}
