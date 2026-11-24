import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import { Route, Routes, useLocation } from "react-router";
import { INV_ID, investigation, target } from "../test/handlers.ts";
import { server } from "../test/server.ts";
import { renderApp } from "../test/utils.tsx";
import { DashboardPage, detectTargetType } from "./DashboardPage.tsx";

describe("detectTargetType", () => {
  it.each([
    ["example.com", "domain"],
    ["sub.example.co.uk", "domain"],
    ["192.0.2.10", "ip_address"],
    ["2001:db8::1", "ip_address"],
    ["jane.doe@example.com", "email"],
    ["https://example.com/path?q=1", "url"],
    ["example.com/path", "url"],
    ["+1 555 0100", "phone"],
    ["(555) 010-0123", "phone"],
    ["@jdoe_99", "username"],
    ["jdoe_99", "username"],
    ["Jane Doe", "person"],
    ["María José Núñez", "person"],
  ])("%s -> %s", (input, expected) => {
    expect(detectTargetType(input)).toBe(expected);
  });

  it.each(["", "   ", "12", "!!!", "999.999.999.999"])("%j is not guessed", (input) => {
    expect(detectTargetType(input)).toBeNull();
  });
});

function Where() {
  return <p data-testid="where">{useLocation().pathname}</p>;
}

function renderDashboard() {
  return renderApp(
    <Routes>
      <Route index element={<DashboardPage />} />
      <Route path="*" element={<Where />} />
    </Routes>,
    { path: "/" },
  );
}

describe("DashboardPage", () => {
  it("creates investigation + target + scan, then opens the investigation", async () => {
    const calls: string[] = [];
    let targetBody: unknown;
    server.use(
      http.post("*/api/v1/investigations", () => {
        calls.push("investigation");
        return HttpResponse.json(investigation({ status: "draft" }), { status: 201 });
      }),
      http.post("*/api/v1/targets", async ({ request }) => {
        calls.push("target");
        targetBody = await request.json();
        return HttpResponse.json(target, { status: 201 });
      }),
      http.post("*/api/v1/investigations/:id/scan", () => {
        calls.push("scan");
        return HttpResponse.json(
          { job_id: "j1", investigation_id: INV_ID, status: "queued" },
          { status: 202 },
        );
      }),
    );
    const user = userEvent.setup();
    renderDashboard();

    await user.type(screen.getByLabelText("What do you want to analyze?"), "example.com");
    // The type was autodetected and is shown (editable).
    expect(screen.getByLabelText("What is it?")).toHaveValue("domain");
    await user.click(screen.getByRole("button", { name: "Start" }));

    await waitFor(() =>
      expect(screen.getByTestId("where")).toHaveTextContent(`/investigations/${INV_ID}/summary`),
    );
    expect(calls).toEqual(["investigation", "target", "scan"]);
    expect(targetBody).toEqual({ investigation_id: INV_ID, type: "domain", value: "example.com" });
  });

  it("lets the user override the detected type", async () => {
    const user = userEvent.setup();
    renderDashboard();
    await user.type(screen.getByLabelText("What do you want to analyze?"), "acme");
    await user.selectOptions(screen.getByLabelText("What is it?"), "organization");
    await user.type(screen.getByLabelText("What do you want to analyze?"), "x");
    expect(screen.getByLabelText("What is it?")).toHaveValue("organization");
  });

  it("validates an empty input without calling the API", async () => {
    const user = userEvent.setup();
    renderDashboard();
    await user.click(screen.getByRole("button", { name: "Start" }));
    expect(await screen.findByText("Enter something to analyze.")).toBeInTheDocument();
  });

  it("asks for a type when it cannot tell what the input is", async () => {
    const user = userEvent.setup();
    renderDashboard();
    await user.type(screen.getByLabelText("What do you want to analyze?"), "!!!");
    await user.click(screen.getByRole("button", { name: "Start" }));
    expect(await screen.findByText("We could not tell what this is. Choose a type.")).toBeInTheDocument();
  });

  it("shows the server's validation problem and removes the empty investigation", async () => {
    let deleted = false;
    server.use(
      http.post("*/api/v1/investigations", () =>
        HttpResponse.json(investigation({ status: "draft" }), { status: 201 }),
      ),
      http.post("*/api/v1/targets", () =>
        HttpResponse.json(
          { type: "urn:osint:problem:validation", title: "Invalid input", status: 422, detail: "Not a valid domain." },
          { status: 422, headers: { "Content-Type": "application/problem+json" } },
        ),
      ),
      http.delete("*/api/v1/investigations/:id", () => {
        deleted = true;
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const user = userEvent.setup();
    renderDashboard();
    await user.type(screen.getByLabelText("What do you want to analyze?"), "example.com");
    await user.click(screen.getByRole("button", { name: "Start" }));
    expect(await screen.findByText("Not a valid domain.")).toBeInTheDocument();
    expect(deleted).toBe(true);
  });
});
