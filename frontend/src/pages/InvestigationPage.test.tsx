import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router";
import { INV_ID, investigation, notEvaluatedCategory, progress, score, target } from "../test/handlers.ts";
import { server } from "../test/server.ts";
import { renderApp } from "../test/utils.tsx";
import { FindingsTab } from "./FindingsTab.tsx";
import { InvestigationPage } from "./InvestigationPage.tsx";
import { SummaryTab } from "./SummaryTab.tsx";

// Poll fast so the polling tests do not wait 2 s.
vi.mock("../config.ts", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../config.ts")>()),
  PROGRESS_POLL_INTERVAL_MS: 25,
}));

function renderInvestigation(tab: "summary" | "findings" = "summary") {
  return renderApp(
    <Routes>
      <Route path="investigations/:id" element={<InvestigationPage />}>
        <Route path="summary" element={<SummaryTab />} />
        <Route path="findings" element={<FindingsTab />} />
      </Route>
    </Routes>,
    { path: `/investigations/${INV_ID}/${tab}` },
  );
}

describe("progress", () => {
  it("polls while running and stops when the investigation finishes", async () => {
    let calls = 0;
    server.use(
      http.get("*/api/v1/investigations/:id/progress", () => {
        calls += 1;
        const done = calls >= 3;
        return HttpResponse.json(
          progress({
            status: done ? "completed" : "running",
            finished: done ? 2 : 1,
            collectors: [
              { collector: "dns_records", target_id: INV_ID, status: "success", findings: 3, duration_seconds: 1 },
              { collector: "whois_rdap", target_id: INV_ID, status: done ? "success" : "running", findings: 0, duration_seconds: null },
            ],
          }),
        );
      }),
    );
    renderInvestigation();

    const list = await screen.findByRole("region", { name: "Progress" });
    expect(await within(list).findByText(/dns_records/)).toBeInTheDocument();
    await waitFor(() => expect(calls).toBeGreaterThanOrEqual(3));
    await waitFor(() => expect(screen.getAllByText("Completed").length).toBeGreaterThan(0));

    const settled = calls;
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(calls).toBe(settled); // polling stopped
  });

  it("lists the targets added by pivots once the run finishes", async () => {
    let served = false;
    let finished = false;
    server.use(
      // Stays running until the first target list has been served, so that list is the old one.
      http.get("*/api/v1/investigations/:id/progress", () => {
        finished = served;
        return HttpResponse.json(progress({ status: finished ? "completed" : "running" }));
      }),
      http.get("*/api/v1/targets", () => {
        served = true;
        const pivot = { ...target, id: "66666666-6666-4666-8666-666666666666", type: "ip_address", value: "192.0.2.10" };
        const items = finished ? [target, pivot] : [target];
        return HttpResponse.json({ items, total: items.length, limit: 25, offset: 0 });
      }),
    );
    renderInvestigation();
    expect(await screen.findByText("192.0.2.10")).toBeInTheDocument();
  });

  it("shows ✓ / working / waiting per collector", async () => {
    server.use(
      http.get("*/api/v1/investigations/:id/progress", () =>
        HttpResponse.json(
          progress({
            status: "running",
            finished: 1,
            total: 3,
            collectors: [
              { collector: "dns_records", target_id: INV_ID, status: "success", findings: 3, duration_seconds: 1 },
              { collector: "whois_rdap", target_id: INV_ID, status: "running", findings: 0, duration_seconds: null },
              { collector: "crtsh", target_id: INV_ID, status: "pending", findings: 0, duration_seconds: null },
            ],
          }),
        ),
      ),
    );
    renderInvestigation();
    const region = await screen.findByRole("region", { name: "Progress" });
    const statusOf = async (name: string) => (await within(region).findByText(name)).closest("li")?.getAttribute("data-status");
    expect(await statusOf("dns_records")).toBe("done");
    expect(await statusOf("whois_rdap")).toBe("running");
    expect(await statusOf("crtsh")).toBe("waiting");
    expect(screen.getByText(/Done · 3 findings/)).toBeInTheDocument();
  });

  it("shows one line per collector when it ran on several targets", async () => {
    const t2 = "55555555-5555-4555-8555-555555555555";
    server.use(
      http.get("*/api/v1/investigations/:id/progress", () =>
        HttpResponse.json(
          progress({
            collectors: [
              { collector: "rdap_ip", target_id: INV_ID, status: "success", findings: 2, duration_seconds: 1 },
              { collector: "rdap_ip", target_id: t2, status: "success", findings: 3, duration_seconds: 1 },
              { collector: "cymru_asn", target_id: INV_ID, status: "success", findings: 1, duration_seconds: 1 },
              { collector: "cymru_asn", target_id: t2, status: "running", findings: 0, duration_seconds: null },
            ],
          }),
        ),
      ),
    );
    renderInvestigation();
    const region = await screen.findByRole("region", { name: "Progress" });
    expect(await within(region).findAllByText("rdap_ip")).toHaveLength(1);
    expect(within(region).getByText(/Done · 5 findings/)).toBeInTheDocument();
    expect(within(region).getByText("cymru_asn").closest("li")).toHaveAttribute("data-status", "running");
  });

  it("warns with the failed collectors on COMPLETED_WITH_WARNINGS without hiding results", async () => {
    server.use(
      http.get("*/api/v1/investigations/:id/progress", () =>
        HttpResponse.json(
          progress({
            status: "completed_with_warnings",
            collectors: [
              { collector: "dns_records", target_id: INV_ID, status: "success", findings: 3, duration_seconds: 1 },
              { collector: "crtsh", target_id: INV_ID, status: "timeout", findings: 0, duration_seconds: 30 },
            ],
          }),
        ),
      ),
      http.get("*/api/v1/findings", () =>
        HttpResponse.json({ items: [], total: 5, limit: 1, offset: 0 }),
      ),
    );
    renderInvestigation();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Some sources could not be checked");
    expect(alert).toHaveTextContent("crtsh");
    expect(alert).not.toHaveTextContent("dns_records");
    // Results still render.
    expect(await screen.findByLabelText("Findings: 5")).toBeInTheDocument();
  });
});

describe("summary", () => {
  it("shows score, average confidence, counts and sources", async () => {
    server.use(
      http.get("*/api/v1/scores/:id", () => HttpResponse.json(score())),
      http.get("*/api/v1/findings", () => HttpResponse.json({ items: [], total: 12, limit: 1, offset: 0 })),
      http.get("*/api/v1/collectors", () =>
        HttpResponse.json([
          { name: "dns_records", source: "dns" },
          { name: "whois_rdap", source: "rdap" },
        ]),
      ),
    );
    renderInvestigation();

    // The normalized total (51), not the raw one (42), together with its coverage.
    expect(await screen.findByRole("img", { name: "Exposure score: 51 / 100" })).toBeInTheDocument();
    expect(screen.getByText("Coverage 83%")).toBeInTheDocument();
    expect(screen.queryByText("Previous scale, no coverage")).not.toBeInTheDocument();
    expect(screen.getByText("73%")).toBeInTheDocument();
    expect(await screen.findByLabelText("Findings: 12")).toBeInTheDocument();
    expect(await screen.findByLabelText("Items found: 7")).toBeInTheDocument();
    expect(await screen.findByLabelText("Connections: 4")).toBeInTheDocument();
    expect(await screen.findByText("example.com", { selector: "span *, span" })).toBeInTheDocument();
    expect(await screen.findByText("dns")).toBeInTheDocument();
    expect(screen.getByText("rdap")).toBeInTheDocument();
    expect(screen.queryByText("DEMO / SYNTHETIC DATA")).not.toBeInTheDocument();
  });

  it("explains the coverage when a category could not be evaluated", async () => {
    server.use(
      http.get("*/api/v1/scores/:id", () =>
        HttpResponse.json(
          score({ total: 20, normalized_total: 37.7, attainable_max: 53, coverage: 0.53, categories: [notEvaluatedCategory] }),
        ),
      ),
    );
    renderInvestigation();

    expect(await screen.findByRole("img", { name: "Exposure score: 38 / 100" })).toBeInTheDocument();
    await userEvent.hover(screen.getByText("Coverage 53%"));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("does not count as zero");
    expect(tooltip).toHaveTextContent("Scale version aaaaaaaa.");
  });

  it("labels a score of the previous scale and shows its raw total without coverage", async () => {
    server.use(
      http.get("*/api/v1/scores/:id", () =>
        HttpResponse.json(
          score({
            normalized_total: null,
            attainable_max: null,
            coverage: null,
            scale_version: null,
            reference_at: null,
            is_legacy_scale: true,
          }),
        ),
      ),
    );
    renderInvestigation();

    expect(await screen.findByRole("img", { name: "Exposure score: 42 / 100" })).toBeInTheDocument();
    expect(screen.getByText("Previous scale, no coverage")).toBeInTheDocument();
    expect(screen.queryByText(/^Coverage/)).not.toBeInTheDocument();
  });

  it("says so when there is no score yet", async () => {
    renderInvestigation();
    expect(await screen.findByText("No score yet.")).toBeInTheDocument();
  });

  it("shows the demo banner for synthetic investigations", async () => {
    server.use(
      http.get("*/api/v1/investigations/:id", () => HttpResponse.json(investigation({ is_synthetic: true }))),
    );
    renderInvestigation();
    expect(await screen.findByText("DEMO / SYNTHETIC DATA")).toBeInTheDocument();
  });

  it("shows an error state when the investigation does not exist", async () => {
    server.use(
      http.get("*/api/v1/investigations/:id", () =>
        HttpResponse.json({ title: "Not found", status: 404 }, { status: 404 }),
      ),
    );
    renderInvestigation();
    expect(await screen.findByRole("alert")).toHaveTextContent("We could not find that.");
  });
});
