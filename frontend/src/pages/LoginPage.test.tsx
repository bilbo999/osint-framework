import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import { Route, Routes } from "react-router";
import { setCsrfToken } from "../services/http.ts";
import { user as mockUser } from "../test/handlers.ts";
import { server } from "../test/server.ts";
import { renderApp } from "../test/utils.tsx";
import { LoginPage } from "./LoginPage.tsx";

const unauthenticated = () =>
  server.use(
    http.get("*/api/v1/auth/me", () => HttpResponse.json({ title: "Unauthorized", status: 401 }, { status: 401 })),
  );

function renderLogin() {
  return renderApp(
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="*" element={<p>home</p>} />
    </Routes>,
    { path: "/login" },
  );
}

describe("LoginPage", () => {
  it("has labelled fields and validates empty input", async () => {
    unauthenticated();
    const user = userEvent.setup();
    renderLogin();
    expect(await screen.findByLabelText("Email")).toBeInTheDocument();
    expect(screen.getByLabelText("Password")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("Enter your email.")).toBeInTheDocument();
    expect(screen.getByText("Enter your password.")).toBeInTheDocument();
  });

  it("signs in, keeps the CSRF token in memory and leaves the page", async () => {
    unauthenticated();
    let csrfOnNextPost: string | null = null;
    server.use(
      http.post("*/api/v1/auth/login", () => HttpResponse.json({ user: mockUser, csrf_token: "csrf-1" })),
      http.post("*/api/v1/probe", ({ request }) => {
        csrfOnNextPost = request.headers.get("X-CSRF-Token");
        return HttpResponse.json({});
      }),
    );
    const user = userEvent.setup();
    renderLogin();
    await user.type(await screen.findByLabelText("Email"), "analyst@example.com");
    await user.type(screen.getByLabelText("Password"), "correct horse battery");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("home")).toBeInTheDocument();

    const { api } = await import("../services/http.ts");
    await api("/probe", { method: "POST" });
    await waitFor(() => expect(csrfOnNextPost).toBe("csrf-1"));
    expect(localStorage.length).toBe(0); // no token in localStorage
    setCsrfToken(null);
  });

  it("shows a plain message for wrong credentials", async () => {
    unauthenticated();
    server.use(
      http.post("*/api/v1/auth/login", () =>
        HttpResponse.json({ title: "Invalid credentials", status: 401 }, { status: 401 }),
      ),
    );
    const user = userEvent.setup();
    renderLogin();
    await user.type(await screen.findByLabelText("Email"), "analyst@example.com");
    await user.type(screen.getByLabelText("Password"), "wrong");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Incorrect email or password.");
  });
});
