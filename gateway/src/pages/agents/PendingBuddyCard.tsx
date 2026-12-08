import { BUDDY_ICON_URL } from "@switch-console/chat-ui/model/switch-buddy";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { useNavigate } from "react-router";
import AgentPicture from "../../components/AgentPicture";
import { GET_STARTED } from "../get-started/paths";
import { useReadyProvider } from "../get-started/readyProvider";

/**
 * Where the pending buddy's button leads, and what it says: straight to
 * starting switch-buddy with the provider already signed in on the person's
 * Switch Cloud device, or, when none is (or that is not known yet), to Get
 * started to choose one.
 */
export function pendingBuddyAction(ready: ReturnType<typeof useReadyProvider>): { label: string; to: string } {
  if (ready.state === "ready" && ready.provider !== null) {
    return {
      label: `Start with ${ready.provider.label}`,
      to: `${GET_STARTED}?start=${encodeURIComponent(ready.provider.id)}`,
    };
  }
  return { label: "Set up", to: GET_STARTED };
}

/**
 * The person's own switch-buddy before it exists, as a card in the Agents
 * grid that looks like the others: the buddy's picture, the name it will have,
 * "Not set up yet", and a button that starts it. It is not an agent yet, so
 * the card opens nothing and has no actions menu; only its button acts.
 */
export function PendingBuddyCard({ name, note }: { name: string; note: string | null }) {
  const navigate = useNavigate();
  const action = pendingBuddyAction(useReadyProvider());
  return (
    <div
      role="group"
      aria-label={name}
      className="relative flex min-h-[184px] flex-col rounded-[11px] bg-[var(--surface-2)]"
    >
      <div className="flex flex-1 flex-col p-[14px]">
        <div className="flex flex-1 items-center justify-center py-3">
          <AgentPicture name={name} iconUrl={BUDDY_ICON_URL} size={66} thirdParty={null} />
        </div>
        <div className="min-w-0">
          <div className="truncate text-sm font-medium text-foreground">{name}</div>
          <div className="truncate text-xs text-foreground-muted">switch-buddy</div>
          {note && <div className="truncate text-xs text-foreground-tertiary-passive">{note}</div>}
        </div>
      </div>
      <div className="flex flex-col items-start gap-2 px-3.5 pb-3">
        <span className="flex items-center gap-1.5 text-xs text-foreground-muted">
          <span aria-hidden className="size-2 shrink-0 rounded-full bg-foreground-muted" />
          Not set up yet
        </span>
        <Button size="sm" className="w-full" onClick={() => navigate(action.to)}>
          {action.label}
        </Button>
      </div>
    </div>
  );
}
