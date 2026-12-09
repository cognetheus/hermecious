"use client";

// P5.4: the inbox or a conversation failed to load (for example, the API was unreachable). No detail of the error is
// shown, and retrying only reloads; nothing is sent.
import Link from "next/link";

export default function InboxError({ retry }: { error: unknown; retry: () => void }) {
  return (
    <main>
      <p>
        <Link href="/inbox/whatsapp">Back to inbox</Link>
      </p>
      <p role="alert">
        The WhatsApp inbox could not be loaded.{" "}
        <button type="button" onClick={() => retry()}>
          Retry
        </button>
      </p>
    </main>
  );
}
