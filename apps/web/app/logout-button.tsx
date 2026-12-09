"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";

const FAILED = "Sign-out failed: you are still signed in. Try again.";

export default function LogoutButton() {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const router = useRouter();

  // Only a confirmed revocation (204) or an already-invalid session (401) counts as signed out. Anything else
  // (503, 403, network failure) leaves the server session live, so the page must not pretend otherwise.
  async function signOut(): Promise<boolean> {
    // The CSRF token is fetched on demand and kept only in memory.
    const csrf = await fetch("/api/v1/auth/csrf", { credentials: "same-origin", cache: "no-store" });
    if (csrf.status === 401) {
      return true;
    }
    if (!csrf.ok) {
      return false;
    }
    const { csrf_token: token } = (await csrf.json()) as { csrf_token: string };
    const response = await fetch("/api/v1/auth/logout", {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-CSRF-Token": token },
    });
    return response.status === 204 || response.status === 401;
  }

  async function logout() {
    setPending(true);
    setError(null);
    let signedOut = false;
    try {
      signedOut = await signOut();
    } catch {
      signedOut = false;
    }
    if (signedOut) {
      router.replace("/login");
      router.refresh();
      return;
    }
    setError(FAILED);
    setPending(false);
  }

  return (
    <>
      <button type="button" onClick={logout} disabled={pending}>
        {pending ? "Signing out…" : "Sign out"}
      </button>
      {error !== null && <p role="alert">{error}</p>}
    </>
  );
}
