import type { ChatStreamState } from "@switch-console/switch-client/contracts/chats";

const LABEL: Record<ChatStreamState, string> = {
  connecting: "Connecting…",
  "catching-up": "Catching up…",
  live: "Live",
  offline: "Offline",
};

/** Whether what the page shows is live, so a dropped connection is never silent. */
export function StreamBadge({ stream }: { stream: { state: ChatStreamState; detail: string | null } }) {
  return (
    <span className={`badge badge-${stream.state}`} title={stream.detail ?? undefined}>
      {LABEL[stream.state]}
      {stream.state === "offline" && stream.detail ? `: ${stream.detail}` : ""}
    </span>
  );
}
