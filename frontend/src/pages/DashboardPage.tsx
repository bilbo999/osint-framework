import { Button, Card, NativeSelect, Stack, TextInput, Title, Text } from "@mantine/core";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { useNavigate } from "react-router";
import { ErrorState } from "../components/ErrorState.tsx";
import { en } from "../i18n/en.ts";
import {
  createInvestigation,
  createTarget,
  deleteInvestigation,
  scanInvestigation,
} from "../services/investigations.ts";
import type { TargetType } from "../types/index.ts";

const DOMAIN = /^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/i;
const IPV4 = /^(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}$/;
const EMAIL = /^[^\s@]+@[^\s@]+\.[a-z]{2,63}$/i;
const URL_WITH_SCHEME = /^[a-z][a-z0-9+.-]*:\/\/\S+$/i;
const PHONE_CHARS = /^\+?[\d\s().-]+$/;
const USERNAME = /^@?[A-Za-z0-9_-]{3,64}$/;
const PERSON = /^\p{L}[\p{L}'.-]*(\s+\p{L}[\p{L}'.-]*){1,4}$/u;

function isIpv6(value: string): boolean {
  if (!value.includes(":") || !/^[0-9a-f:.]+$/i.test(value)) return false;
  try {
    new URL(`http://[${value}]/`);
    return true;
  } catch {
    return false;
  }
}

/** Best guess of what the user typed; `null` when unsure (organizations are never guessed). */
export function detectTargetType(input: string): TargetType | null {
  const value = input.trim();
  if (!value) return null;
  if (URL_WITH_SCHEME.test(value)) return "url";
  if (EMAIL.test(value)) return "email";
  if (IPV4.test(value) || isIpv6(value)) return "ip_address";
  if (DOMAIN.test(value)) return "domain";
  const slash = value.indexOf("/");
  if (slash > 0 && !/\s/.test(value) && DOMAIN.test(value.slice(0, slash))) return "url";
  // Dotted decimals that are not a valid IPv4 (999.1.1.1) are neither a phone nor anything else.
  if (/^\d+(\.\d+){3}$/.test(value)) return null;
  if (PHONE_CHARS.test(value)) {
    const digits = value.replace(/\D/g, "").length;
    if (digits >= 7 && digits <= 15) return "phone";
    return null;
  }
  if (USERNAME.test(value)) return "username";
  if (PERSON.test(value)) return "person";
  return null;
}

const TYPE_ORDER: TargetType[] = [
  "domain",
  "person",
  "organization",
  "email",
  "username",
  "ip_address",
  "phone",
  "url",
];

export function DashboardPage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [value, setValue] = useState("");
  const [type, setType] = useState<TargetType | "">("");
  const [typeEdited, setTypeEdited] = useState(false);
  const [fieldError, setFieldError] = useState<string | null>(null);

  const start = useMutation({
    mutationFn: async ({ targetValue, targetType }: { targetValue: string; targetType: TargetType }) => {
      const investigation = await createInvestigation(targetValue.slice(0, 200));
      try {
        await createTarget(investigation.id, targetType, targetValue.replace(/^@/, ""));
        await scanInvestigation(investigation.id);
      } catch (error) {
        // Do not leave an empty draft behind when the target or the scan is refused.
        await deleteInvestigation(investigation.id).catch(() => undefined);
        throw error;
      }
      return investigation;
    },
    onSuccess: (investigation) => {
      void queryClient.invalidateQueries({ queryKey: ["investigations"] });
      void navigate(`/investigations/${investigation.id}/summary`);
    },
  });

  const onValueChange = (next: string) => {
    setValue(next);
    setFieldError(null);
    if (!typeEdited) setType(detectTargetType(next) ?? "");
  };

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    const trimmed = value.trim();
    if (!trimmed) return setFieldError(en.dashboard.empty);
    if (!type) return setFieldError(en.dashboard.needType);
    start.mutate({ targetValue: trimmed, targetType: type });
  };

  return (
    <Card withBorder padding="xl" maw={560} mx="auto" mt="xl">
      <form onSubmit={onSubmit} noValidate>
        <Stack gap="md">
          <Title order={1} size="h2">
            {en.dashboard.title}
          </Title>
          <Text c="dimmed" size="sm">
            {en.dashboard.subtitle}
          </Text>
          <TextInput
            label={en.dashboard.target}
            placeholder={en.dashboard.targetPlaceholder}
            value={value}
            onChange={(e) => onValueChange(e.currentTarget.value)}
            error={fieldError}
            data-autofocus
            autoFocus
            maxLength={2048}
          />
          <NativeSelect
            label={en.dashboard.type}
            description={type && !typeEdited ? en.dashboard.detected : undefined}
            value={type}
            onChange={(e) => {
              setType(e.currentTarget.value as TargetType | "");
              setTypeEdited(true);
              setFieldError(null);
            }}
            data={[
              { value: "", label: "—" },
              ...TYPE_ORDER.map((t) => ({ value: t, label: en.targetTypes[t] })),
            ]}
          />
          {start.isError && <ErrorState error={start.error} />}
          <Button type="submit" loading={start.isPending} size="md">
            {en.dashboard.start}
          </Button>
        </Stack>
      </form>
    </Card>
  );
}
