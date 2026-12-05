import { Dialog, DialogClose, DialogContent } from '@switch-console/chat-ui/primitives/dialog';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Check, X } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { useEffect, useId } from 'react';
import blobRound from '@/assets/images/free-beta/blob-round.svg';
import blobSquare from '@/assets/images/free-beta/blob-square.svg';
import blobTriangle from '@/assets/images/free-beta/blob-triangle.svg';
import sky from '@/assets/images/free-beta/sky.webp';
import { useManagedAgents } from '@renderer/features/managed-agents/use-managed-agents';
import { onboardingStore } from '@renderer/features/onboarding/onboarding-store';
import { buddyOffered } from '@renderer/features/switch-buddy/buddy-identity';
import { buddyIntroStore } from '@renderer/features/switch-buddy/buddy-intro-store';
import { useBuddyPending } from '@renderer/features/switch-buddy/buddy-pending';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { rpc } from '@renderer/lib/ipc';
import { useCurrentViewId } from '@renderer/lib/layout/navigation-provider';
import { freeBetaDue, freeBetaPersonKey, freeBetaSeenKey, freeBetaStore } from './free-beta';

const PERKS = [
  'A free cloud device to host your agents',
  'Unlimited rooms',
  'Free until 9 Mar 2027',
  'Self-hosting version is open source',
];

/** One of the hero's characters: its art centred in a box and turned, as the dashboard draws them. */
const CHARACTERS = [
  { src: blobRound, box: [106.687, 105.008], at: [81, 95], art: [83, 80], turn: -21.69 },
  { src: blobTriangle, box: [83.394, 83.394], at: [198, 43], art: [73, 73], turn: -8.88 },
  { src: blobSquare, box: [103.729, 82.512], at: [267, 136], art: [91.027, 61], turn: 15.02 },
] as const;

// The sky fades into the card along an eased curve rather than a straight
// ramp, so its top edge can't be seen.
const FADE = `linear-gradient(to top, ${[
  [100, 0],
  [100, 25],
  [96, 38],
  [86, 50],
  [70, 61],
  [50, 72],
  [30, 82],
  [14, 90],
  [4, 96],
  [0, 100],
]
  .map(([mix, at]) => `color-mix(in oklch, var(--background) ${mix}%, transparent) ${at}%`)
  .join(', ')})`;

/**
 * Switch Cloud's Free Beta, shown once by itself, as the dashboard shows it:
 * on Switch Cloud, after first run, in a workspace, and after the switch-buddy
 * pop-up rather than over it. Opening it records on the server that it was
 * shown, so it opens neither again here nor in the dashboard. A server too old
 * to keep that record never shows it.
 */
export const FreeBetaDialog = observer(function FreeBetaDialog() {
  const queryClient = useQueryClient();
  const titleId = useId();
  const serverId = switchServersStore.activeServerId;
  const workspaceId = workspacesStore.idOnServerInScope(serverId);
  const flags = useFeatureFlags(serverId);
  const signedIn = serverId !== null && switchServersStore.isConnected(serverId);
  const userId =
    serverId === null ? null : (switchServersStore.statusFor(serverId)?.user?.id ?? null);
  const onboardingInProgress = onboardingStore.inProgress;
  const asking = signedIn && userId !== null && flags.switch_cloud && !onboardingInProgress;
  const seen = useQuery({
    queryKey: freeBetaSeenKey(serverId, userId),
    queryFn: () => rpc.switchServers.freeBetaSeen(serverId!),
    enabled: asking,
    staleTime: Infinity,
    retry: false,
  });
  const buddyIntroAhead = useBuddyIntroAhead(serverId, workspaceId);
  const key = serverId === null || userId === null ? null : freeBetaPersonKey(serverId, userId);
  const due =
    key !== null &&
    !freeBetaStore.hasShown(key) &&
    freeBetaDue({
      serverId,
      workspaceId,
      onboardingInProgress,
      switchCloud: flags.switch_cloud,
      signedIn,
      userId,
      seen: asking ? seen.data : undefined,
      buddyIntroAhead,
    });

  useEffect(() => {
    if (!due || key === null || serverId === null) return;
    freeBetaStore.open(key, serverId, () =>
      queryClient.setQueryData(freeBetaSeenKey(serverId, userId), true)
    );
  }, [due, key, serverId, userId, queryClient]);

  if (freeBetaStore.openFor === null) return null;
  return (
    <Dialog open onOpenChange={(open) => !open && freeBetaStore.close()}>
      <DialogContent aria-labelledby={titleId} className="w-[480px] sm:max-w-[480px]">
        <div className="relative overflow-y-auto">
          <FreeBetaContent titleId={titleId} />
          <DialogClose
            aria-label="Close"
            className="absolute top-4 right-4 flex size-8 items-center justify-center rounded-full bg-background/80 text-foreground hover:bg-background"
          >
            <X className="size-[18px]" />
          </DialogClose>
        </div>
      </DialogContent>
    </Dialog>
  );
});

/**
 * Whether the switch-buddy pop-up is open, or may open once the agents list
 * is in: read as that pop-up reads it, so the notice is never drawn on top of
 * it and waits rather than racing it while the list is still being read.
 */
function useBuddyIntroAhead(serverId: string | null, workspaceId: string | null): boolean {
  const flags = useFeatureFlags(serverId);
  const agents = useManagedAgents(serverId);
  const pending = useBuddyPending(serverId);
  const onBuddyPage = useCurrentViewId() === 'switchBuddy';
  if (!buddyOffered(flags)) return false;
  if (agents.isPending) return true;
  return (
    pending &&
    !onBuddyPage &&
    !buddyIntroStore.skippedThisSession &&
    workspaceId !== null &&
    !buddyIntroStore.isAnswered(workspaceId)
  );
}

/** The Free Beta's sky, characters and copy, as the dashboard has them. */
export function FreeBetaContent({ titleId }: { titleId: string }) {
  return (
    <>
      <Hero />
      <div className="flex flex-col gap-6 px-10 pb-10">
        <div className="flex flex-col items-start gap-4">
          <span className="rounded-full border border-border-info bg-background-info px-2 py-0.5 text-xs font-medium text-foreground-info">
            Free Beta for Switch Cloud
          </span>
          <h2 id={titleId} className="text-[23px] leading-tight font-medium tracking-tight">
            Build your human-agent hybrid team now.
          </h2>
          <p className="text-[13px] leading-[18px] text-foreground">
            To accelerate your AI-native transformation, you can host your agents on Switch Cloud
            for free now.
          </p>
        </div>
        <ul className="m-0 flex list-none flex-col gap-4 p-0">
          {PERKS.map((perk) => (
            <li key={perk} className="flex items-center gap-2">
              <Check aria-hidden className="size-4 shrink-0 text-foreground-success" />
              <span className="text-[13px] leading-[18px] text-foreground">{perk}</span>
            </li>
          ))}
        </ul>
      </div>
    </>
  );
}

function Hero() {
  return (
    <div aria-hidden className="relative h-60 overflow-hidden">
      <img
        src={sky}
        alt=""
        className="absolute max-w-none object-cover opacity-80 blur-[6px]"
        // The top half of the artwork: the hero never shows more.
        style={{ left: -11, top: -24, width: 557, height: 538.5 }}
      />
      <div className="absolute inset-x-0 bottom-0 h-[200px]" style={{ background: FADE }} />
      {CHARACTERS.map(({ src, box, at, art, turn }) => (
        <div
          key={src}
          className="absolute flex items-center justify-center"
          style={{ left: at[0], top: at[1], width: box[0], height: box[1] }}
        >
          <img
            src={src}
            alt=""
            className="shrink-0"
            style={{ width: art[0], height: art[1], transform: `rotate(${turn}deg)` }}
          />
        </div>
      ))}
    </div>
  );
}
