import { HttpResponse, http } from "msw";
import { describe, expect, it, vi } from "vitest";
import { server } from "../test/server.ts";
import { ApiError, api, setCsrfToken, setUnauthorizedHandler, toQuery } from "./http.ts";

function captureHeaders(method: "get" | "post" | "patch" | "delete") {
  const seen: { csrf: string | null; contentType: string | null }[] = [];
  server.use(
    http[method]("*/api/v1/thing", ({ request }) => {
      seen.push({
        csrf: request.headers.get("X-CSRF-Token"),
        contentType: request.headers.get("Content-Type"),
      });
      return HttpResponse.json({ ok: true });
    }),
  );
  return seen;
}

describe("api()", () => {
  it.each(["post", "patch", "delete"] as const)("sends the CSRF header on %s", async (method) => {
    setCsrfToken("tok-123");
    const seen = captureHeaders(method);
    await api("/thing", { method: method.toUpperCase() });
    expect(seen[0]?.csrf).toBe("tok-123");
  });

  it("does not send the CSRF header on GET", async () => {
    setCsrfToken("tok-123");
    const seen = captureHeaders("get");
    await api("/thing");
    expect(seen[0]?.csrf).toBeNull();
  });

  it("falls back to the readable CSRF cookie after a page reload", async () => {
    document.cookie = "osint_session_csrf=from-cookie";
    const seen = captureHeaders("post");
    await api("/thing", { method: "POST" });
    expect(seen[0]?.csrf).toBe("from-cookie");
    document.cookie = "osint_session_csrf=; max-age=0";
  });

  it("serialises `json` and sets the content type", async () => {
    const seen = captureHeaders("post");
    await api("/thing", { method: "POST", json: { a: 1 } });
    expect(seen[0]?.contentType).toBe("application/json");
  });

  it("maps a 401 to the unauthorized handler (redirect to login) and an ApiError", async () => {
    const onUnauthorized = vi.fn();
    setUnauthorizedHandler(onUnauthorized);
    server.use(
      http.get("*/api/v1/thing", () =>
        HttpResponse.json({ title: "Unauthorized", status: 401 }, { status: 401 }),
      ),
    );
    await expect(api("/thing")).rejects.toMatchObject({ status: 401 });
    expect(onUnauthorized).toHaveBeenCalledOnce();
  });

  it("does not redirect when the login itself answers 401 (wrong password)", async () => {
    const onUnauthorized = vi.fn();
    setUnauthorizedHandler(onUnauthorized);
    server.use(
      http.post("*/api/v1/auth/login", () =>
        HttpResponse.json({ title: "Invalid credentials", status: 401 }, { status: 401 }),
      ),
    );
    await expect(api("/auth/login", { method: "POST", json: {} })).rejects.toBeInstanceOf(ApiError);
    expect(onUnauthorized).not.toHaveBeenCalled();
  });

  it("converts an RFC 9457 Problem into a typed ApiError", async () => {
    server.use(
      http.get("*/api/v1/thing", () =>
        HttpResponse.json(
          {
            type: "urn:osint:problem:validation",
            title: "Invalid input",
            status: 422,
            detail: "value is required",
            request_id: "r1",
          },
          { status: 422, headers: { "Content-Type": "application/problem+json" } },
        ),
      ),
    );
    const error = await api("/thing").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    const apiError = error as ApiError;
    expect(apiError.status).toBe(422);
    expect(apiError.problem.type).toBe("urn:osint:problem:validation");
    expect(apiError.problem.request_id).toBe("r1");
    expect(apiError.message).toBe("value is required");
  });

  it("builds a generic Problem when the body is not JSON", async () => {
    server.use(http.get("*/api/v1/thing", () => new HttpResponse("boom", { status: 502 })));
    const error = (await api("/thing").catch((e: unknown) => e)) as ApiError;
    expect(error.status).toBe(502);
    expect(error.problem.status).toBe(502);
  });

  it("returns undefined on 204", async () => {
    server.use(http.delete("*/api/v1/thing", () => new HttpResponse(null, { status: 204 })));
    await expect(api("/thing", { method: "DELETE" })).resolves.toBeUndefined();
  });

  it("reports a network failure as ApiError(0)", async () => {
    server.use(http.get("*/api/v1/thing", () => HttpResponse.error()));
    await expect(api("/thing")).rejects.toMatchObject({ status: 0 });
  });
});

describe("toQuery", () => {
  it("repeats array keys and skips empty values", () => {
    expect(toQuery({ type: ["a", "b"], limit: 5, x: undefined, y: "", z: null })).toBe("?type=a&type=b&limit=5");
    expect(toQuery({})).toBe("");
  });
});
