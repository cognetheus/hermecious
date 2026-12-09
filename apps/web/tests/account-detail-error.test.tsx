// @vitest-environment jsdom
// P1.4.3 account detail error state (audit F039): an API failure other than 404/422 renders an alert,
// never a crash or edit forms guessed from an error envelope. The API is faked at `apiGet`.
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { loadFailureText } from "../lib/accounts";

const responses = new Map<string, { status: number; body: unknown }>();

vi.mock("../lib/api", () => ({
  apiGet: vi.fn(async (path: string) => {
    const key = path.startsWith("/api/v1/auth/me") ? "me" : "account";
    return responses.get(key) ?? { status: 500, body: {} };
  }),
}));
vi.mock("next/navigation", () => ({
  notFound: () => {
    throw new Error("NEXT_NOT_FOUND");
  },
  useRouter: () => ({ refresh: vi.fn() }),
}));

const ME = { status: 200, body: { id: "u1", display_name: null, email: "o@x.example", role: "owner", organization_id: "o" } };
const OUTAGE = {
  status: 503,
  body: { error: { code: "DEPENDENCY_UNAVAILABLE", message: "Database unavailable", request_id: "req-123", retryable: true } },
};

async function renderPage() {
  const { default: AccountPage } = await import("../app/accounts/[id]/page");
  render(await AccountPage({ params: Promise.resolve({ id: "acc-1" }) }));
}

afterEach(() => {
  cleanup();
  responses.clear();
});

describe("account detail page errors", () => {
  it("shows the API message and request ID when the account read fails", async () => {
    responses.set("me", ME);
    responses.set("account", OUTAGE);
    await renderPage();
    expect(screen.getByRole("alert").textContent).toBe(
      "Could not load this account: Database unavailable (request req-123)",
    );
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("shows an alert, not edit forms, when the session read fails", async () => {
    responses.set("me", OUTAGE);
    responses.set("account", { status: 200, body: { id: "acc-1", facts: [], aliases: [], audits: [] } });
    await renderPage();
    expect(screen.getByRole("alert").textContent).toContain("Could not load your session: Database unavailable");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("still sends 404 to the not-found page", async () => {
    responses.set("me", ME);
    responses.set("account", { status: 404, body: { error: { message: "Not found" } } });
    await expect(renderPage()).rejects.toThrow("NEXT_NOT_FOUND");
  });
});

describe("loadFailureText", () => {
  it("falls back to the HTTP status for a body without an envelope", () => {
    expect(loadFailureText("this account", 500, null)).toBe("Could not load this account: HTTP 500");
    expect(loadFailureText("this account", 502, { error: { message: 7 } })).toBe("Could not load this account: HTTP 502");
  });
});
