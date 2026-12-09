// P5.4: shown while the inbox or a conversation loads from the API (read-only; nothing is sent).
export default function InboxLoading() {
  return (
    <main>
      <p role="status">Loading WhatsApp conversations…</p>
    </main>
  );
}
