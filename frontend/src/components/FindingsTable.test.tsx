import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import { INV_ID, finding } from "../test/handlers.ts";
import { server } from "../test/server.ts";
import { renderApp } from "../test/utils.tsx";
import { FindingsTable } from "./FindingsTable.tsx";
import { ProvenanceBadge } from "./ProvenanceBadge.tsx";

const rowsOf = () => within(screen.getByRole("table")).getAllByRole("row").slice(1);
const valuesOf = () => rowsOf().map((r) => within(r).getAllByRole("cell")[1]?.textContent);

function useFindingsApi(items = [finding(1), finding(2), finding(3)], total = items.length) {
  const queries: URLSearchParams[] = [];
  server.use(
    http.get("*/api/v1/findings", ({ request }) => {
      queries.push(new URL(request.url).searchParams);
      return HttpResponse.json({ items, total, limit: 25, offset: 0 });
    }),
  );
  return queries;
}

describe("FindingsTable", () => {
  it("is an accessible table with column headers (Type, Value, Source, Confidence, Date, Severity, Origin)", async () => {
    useFindingsApi();
    renderApp(<FindingsTable investigationId={INV_ID} />);
    const table = await screen.findByRole("table", { name: "Findings" });
    const headers = within(table).getAllByRole("columnheader").map((h) => h.textContent);
    expect(headers).toEqual(["Type", "Value", "Source", "Confidence", "Date", "Severity", "Origin"]);
  });

  it("sorts a column ascending, descending and back to server order", async () => {
    useFindingsApi([
      finding(1, { confidence: 0.5, value: "b.example.com" }),
      finding(2, { confidence: 0.9, value: "c.example.com" }),
      finding(3, { confidence: 0.7, value: "a.example.com" }),
    ]);
    const user = userEvent.setup();
    renderApp(<FindingsTable investigationId={INV_ID} />);
    await screen.findByRole("table");

    await user.click(screen.getByRole("button", { name: "Sort by Value" }));
    expect(valuesOf()).toEqual(["a.example.com", "b.example.com", "c.example.com"]);
    expect(screen.getByRole("columnheader", { name: /Value/ })).toHaveAttribute("aria-sort", "ascending");

    await user.click(screen.getByRole("button", { name: "Sort by Value" }));
    expect(valuesOf()).toEqual(["c.example.com", "b.example.com", "a.example.com"]);

    await user.click(screen.getByRole("button", { name: "Sort by Value" }));
    expect(valuesOf()).toEqual(["b.example.com", "c.example.com", "a.example.com"]);

    await user.click(screen.getByRole("button", { name: "Sort by Confidence" }));
    await user.click(screen.getByRole("button", { name: "Sort by Confidence" }));
    expect(valuesOf()).toEqual(["c.example.com", "a.example.com", "b.example.com"]);
  });

  it("sends the filters to the server and returns to page 1", async () => {
    const queries = useFindingsApi();
    const user = userEvent.setup();
    renderApp(<FindingsTable investigationId={INV_ID} />);
    await screen.findByRole("table");

    await user.selectOptions(screen.getByLabelText("Minimum confidence"), "0.7");
    await waitFor(() => expect(queries.at(-1)?.get("min_confidence")).toBe("0.7"));

    await user.selectOptions(screen.getByLabelText("Origin", { selector: "select" }), "INFERRED");
    await waitFor(() => expect(queries.at(-1)?.get("provenance")).toBe("INFERRED"));

    await user.click(screen.getByRole("textbox", { name: "Filter by type" }));
    await user.click(await screen.findByRole("option", { name: "email", hidden: true }));
    await waitFor(() => expect(queries.at(-1)?.getAll("type")).toEqual(["email"]));
    expect(queries.at(-1)?.get("offset")).toBe("0");
  });

  it("applies the initial filters", async () => {
    const queries = useFindingsApi();
    renderApp(
      <FindingsTable
        investigationId={INV_ID}
        initialFilters={{ type: ["domain", "email"], minConfidence: 0.5, provenance: ["DERIVED"] }}
      />,
    );
    await screen.findByRole("table");
    const q = queries[0];
    expect(q?.getAll("type")).toEqual(["domain", "email"]);
    expect(q?.get("min_confidence")).toBe("0.5");
    expect(q?.get("provenance")).toBe("DERIVED");
  });

  it("paginates on the server", async () => {
    const queries: URLSearchParams[] = [];
    server.use(
      http.get("*/api/v1/findings", ({ request }) => {
        const params = new URL(request.url).searchParams;
        queries.push(params);
        const offset = Number(params.get("offset"));
        return HttpResponse.json({
          items: [finding(offset + 1, { value: `row${offset + 1}.example.com` })],
          total: 60,
          limit: 25,
          offset,
        });
      }),
    );
    const user = userEvent.setup();
    renderApp(<FindingsTable investigationId={INV_ID} />);
    expect(await screen.findByText("row1.example.com")).toBeInTheDocument();
    expect(screen.getByText("Page 1 of 3")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Next page" }));
    expect(await screen.findByText("row26.example.com")).toBeInTheDocument();
    expect(queries.at(-1)?.get("offset")).toBe("25");
    expect(queries.at(-1)?.get("limit")).toBe("25");
    expect(screen.getByText("Page 2 of 3")).toBeInTheDocument();
  });

  it("labels inferences as 'Inference' and facts as 'Observed'", async () => {
    useFindingsApi([
      finding(1, { provenance_kind: "OBSERVED" }),
      finding(2, { provenance_kind: "CORRELATED", is_fact: false, is_inference: true, derived_from: [finding(1).id] }),
    ]);
    renderApp(<FindingsTable investigationId={INV_ID} />);
    await screen.findByRole("table");
    const badges = rowsOf().map((r) => within(r).getAllByRole("cell").at(-1)?.textContent);
    expect(badges).toEqual(["Observed", "Inference"]);
  });

  it("renders a value as text, never as HTML", async () => {
    useFindingsApi([finding(1, { value: "<img src=x onerror=alert(1)>" })]);
    renderApp(<FindingsTable investigationId={INV_ID} />);
    expect(await screen.findByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
  });

  it("calls onSelect with the finding id", async () => {
    useFindingsApi([finding(1)]);
    const picked: string[] = [];
    const user = userEvent.setup();
    renderApp(<FindingsTable investigationId={INV_ID} onSelect={(id) => picked.push(id)} />);
    await user.click(await screen.findByRole("button", { name: "host1.example.com" }));
    expect(picked).toEqual([finding(1).id]);
  });

  it("shows an empty state and an error state", async () => {
    useFindingsApi([], 0);
    const { unmount } = renderApp(<FindingsTable investigationId={INV_ID} />);
    expect(await screen.findByText("No findings match these filters.")).toBeInTheDocument();
    unmount();

    server.use(http.get("*/api/v1/findings", () => HttpResponse.json({ title: "Boom", status: 500 }, { status: 500 })));
    renderApp(<FindingsTable investigationId={INV_ID} />);
    expect(await screen.findByRole("alert")).toBeInTheDocument();
  });
});

describe("ProvenanceBadge", () => {
  it.each([
    ["OBSERVED", "Observed"],
    ["DERIVED", "Derived"],
    ["INFERRED", "Inference"],
    ["CORRELATED", "Inference"],
  ] as const)("%s reads %s", (kind, label) => {
    renderApp(<ProvenanceBadge kind={kind} />);
    expect(screen.getByText(label).closest("[data-provenance]")).toHaveAttribute("data-provenance", kind);
  });
});
