import { Alert } from "@mantine/core";
import { IconFlask } from "@tabler/icons-react";
import { en } from "../i18n/en.ts";

/** Fixed at the top while the data on screen is synthetic (demo mode): never mistaken for real. */
export function DemoBanner() {
  return (
    <Alert
      color="yellow"
      variant="filled"
      icon={<IconFlask aria-hidden />}
      role="status"
      title={en.demo.banner}
      style={{ position: "sticky", top: 0, zIndex: 300 }}
      radius={0}
    >
      {en.demo.detail}
    </Alert>
  );
}
