// @vitest-environment jsdom
// P1.1 (AUTH-05): the UI reports sign-out only after the server confirmed the session is gone (204, or 401 when it
// already was). The API is faked at `fetch`; the component is real.
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import LogoutButton from "../app/logout-button";

const router = vi.hoisted(() => ({ replace: vi.fn(), refresh: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => router }));

type Reply = number | "network-error";

function fakeApi(csrf: Reply, logout: Reply) {
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      calls.push(url);
      const reply = url.endsWith("/auth/csrf") ? csrf : logout;
      if (reply === "network-error") {
        throw new TypeError("Failed to fetch");
      }
      const body = reply === 200 ? JSON.stringify({ csrf_token: "csrf" }) : reply === 204 ? null : "{}";
      return new Response(body, { status: reply });
    }),
  );
  return calls;
}

beforeEach(() => {
  router.replace.mockReset();
  router.refresh.mockReset();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function clickSignOut() {
  render(<LogoutButton />);
  fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
}

describe("LogoutButton", () => {
  it.each([
    ["revoked", 200, 204],
    ["already logged out at logout", 200, 401],
  ] as const)("navigates to /login when the session is %s", async (_label, csrf, logout) => {
    const calls = fakeApi(csrf, logout);
    await clickSignOut();
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith("/login"));
    expect(calls).toEqual(["/api/v1/auth/csrf", "/api/v1/auth/logout"]);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("navigates without a logout call when the session is already invalid", async () => {
    const calls = fakeApi(401, 204);
    await clickSignOut();
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith("/login"));
    expect(calls).toEqual(["/api/v1/auth/csrf"]);
  });

  it.each([
    ["the CSRF fetch returns 503", 503, 204],
    ["the CSRF fetch fails on the network", "network-error", 204],
    ["logout returns 503", 200, 503],
    ["logout returns 403", 200, 403],
    ["logout fails on the network", 200, "network-error"],
  ] as const)("stays on the page with an error when %s", async (_label, csrf, logout) => {
    fakeApi(csrf, logout);
    await clickSignOut();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("still signed in");
    expect(router.replace).not.toHaveBeenCalled();
    expect(router.refresh).not.toHaveBeenCalled();
    expect((screen.getByRole("button", { name: "Sign out" }) as HTMLButtonElement).disabled).toBe(false);
  });
});
