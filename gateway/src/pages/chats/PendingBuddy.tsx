import { Button, Stack, Typography } from "@mui/material";
import { AgentAvatar } from "@switch-console/chat-ui/host";
import { BUDDY_ICON_URL } from "@switch-console/chat-ui/model/switch-buddy";
import { SidebarMenuRow } from "@switch-console/chat-ui/primitives/sidebar";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { Link as RouterLink } from "react-router";
import { useAuth } from "../../data/AuthContext";
import { buddySetupOffered } from "../../data/capabilities";
import { fetchManagedAgents } from "../../data/management";
import { pendingBuddyPath } from "../get-started/paths";
import { MANAGED_AGENTS_QUERY_KEY } from "../get-started/buddyPresence";
import { type ReadyProvider, useReadyProvider } from "../get-started/readyProvider";
import { WEB_SERVER_ID } from "./webServer";

/** The Chats address that shows the switch-buddy not set up yet: `/chats?buddy=setup`. */
export const PENDING_BUDDY_PARAM = "buddy";
export const PENDING_BUDDY_VALUE = "setup";
export const PENDING_BUDDY_PATH = `/chats?${PENDING_BUDDY_PARAM}=${PENDING_BUDDY_VALUE}`;

/**
 * Where starting switch-buddy leads: straight into setting it up with the
 * provider already signed in on the person's device, or to Get started to
 * choose one. Never names a provider on a guess (`unknown`, `loading`).
 */
export function buddyStart(ready: ReadyProvider): { label: string; to: string } {
  if (ready.state === "ready" && ready.provider !== null)
    return {
      label: `Start switch-buddy with ${ready.provider.label}`,
      to: pendingBuddyPath(ready.provider.id),
    };
  return { label: "Set up switch-buddy", to: pendingBuddyPath(null) };
}

/** switch-buddy's picture, greyed while it is not set up. */
function PendingBuddyAvatar({ name, size }: { name: string; size: number }) {
  return (
    <span className="flex shrink-0 opacity-60 grayscale">
      <AgentAvatar name={name} iconUrl={BUDDY_ICON_URL} serverId={WEB_SERVER_ID} size={size} />
    </span>
  );
}

/** The first row of Chats → Agents while the person's switch-buddy is not set up. */
export function PendingBuddyRow({
  name,
  active,
  onOpen,
}: {
  name: string;
  active: boolean;
  onOpen: () => void;
}) {
  return (
    <SidebarMenuRow
      isActive={active}
      title={name}
      onClick={onOpen}
      className="h-[34px] py-0 text-[13.5px]"
    >
      <span className="relative flex size-[20px] shrink-0 items-center justify-center">
        <PendingBuddyAvatar name={name} size={20} />
      </span>
      <span className="min-w-0 flex-1 truncate">{name}</span>
      <span className="shrink-0 text-[11.5px] text-foreground-muted">Not set up</span>
    </SidebarMenuRow>
  );
}

/** What Chats shows for the switch-buddy not set up yet, in place of a chat: what it is, and how to start it. */
export function PendingBuddyPane({ name }: { name: string }) {
  const ready = useReadyProvider();
  const start = buddyStart(ready);
  return (
    <Stack
      aria-label={`${name}, not set up yet`}
      sx={{ flex: 1, alignItems: "center", justifyContent: "center", gap: 1.5, p: 4 }}
    >
      <PendingBuddyAvatar name={name} size={64} />
      <Typography variant="h6">{name}</Typography>
      <Typography sx={{ fontWeight: 600 }}>Not set up yet</Typography>
      <Typography
        sx={{
          color: "text.secondary",
          maxWidth: 440,
          textAlign: "center"
        }}>
        switch-buddy is your assistant for everything in Switch: it sets up rooms and agents with you, and
        answers your questions about how Switch works.
      </Typography>
      <Typography
        sx={{
          color: "text.secondary",
          maxWidth: 440,
          textAlign: "center"
        }}>
        {ready.state === "ready" && ready.provider !== null
          ? `${ready.provider.label} is already signed in on your Switch Cloud device, so it can start right away.`
          : "Pick the AI provider it runs on, and Switch sets it up for you."}
      </Typography>
      <Button variant="contained" component={RouterLink} to={start.to} disabled={ready.state === "loading"}>
        {start.label}
      </Button>
    </Stack>
  );
}

/**
 * Keeps the person's own managed agents, which say whether their switch-buddy
 * exists yet, as fresh as Chats keeps its lists: read again on coming back to
 * the tab, now and then while the page is open, and whenever the agents Chats
 * lists change (`agentIds`, by id), so a buddy made elsewhere replaces the
 * pending entry without a reload.
 */
export function useFreshOwnManagedAgents(
  keepFresh: { refetchInterval: number; refetchOnWindowFocus: boolean },
  agentIds: readonly string[] | undefined,
) {
  const { capabilities } = useAuth();
  const offered = buddySetupOffered(capabilities);
  const queryClient = useQueryClient();
  useQuery({
    queryKey: MANAGED_AGENTS_QUERY_KEY,
    queryFn: fetchManagedAgents,
    enabled: offered,
    ...keepFresh,
  });
  const listed = agentIds === undefined ? null : [...agentIds].sort().join("\n");
  const seen = useRef<string | null>(null);
  useEffect(() => {
    if (!offered || listed === null) return;
    const before = seen.current;
    seen.current = listed;
    if (before !== null && before !== listed)
      void queryClient.invalidateQueries({ queryKey: MANAGED_AGENTS_QUERY_KEY });
  }, [offered, listed, queryClient]);
}
