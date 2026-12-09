import { EntranceHeld } from '@switch-console/chat-ui/components/chat-entrance';
import { Dialog, DialogContent } from '@switch-console/chat-ui/primitives/dialog';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { observer } from 'mobx-react-lite';
import { type ReactNode, useEffect, useId, useLayoutEffect } from 'react';
import { onboardingStore } from '@renderer/features/onboarding/onboarding-store';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { useFeatureFlags, useFeatureFlagsKnown } from '@renderer/lib/hooks/useFeatureFlags';
import { log } from '@renderer/utils/logger';
import { cloudInviteStore } from './cloud-invite';
import { CloudInviteDialog } from './cloud-invite-dialog';
import {
  type FreeBetaMoment,
  type FreeBetaRecordKeeper,
  freeBetaDue,
  freeBetaMayOpen,
  freeBetaPersonKey,
  freeBetaSeenKey,
  freeBetaSeenQuery,
  freeBetaShownByInvite,
  freeBetaShownHere,
  freeBetaStore,
} from './free-beta';
import { FreeBetaClose, FreeBetaContent, useBuddyIntroAhead } from './free-beta-content';

/**
 * Switch Cloud's Free Beta, shown once by itself, as the dashboard shows it:
 * on Switch Cloud, after first run, in a workspace, and after the switch-buddy
 * pop-up rather than over it. Opening it records on the server that it was
 * shown, so it opens neither again here nor in the dashboard; a server too old
 * to keep that record has this computer remember it instead, per person.
 *
 * Wraps the window: while the notice may open by itself, or is open, chats
 * hold back the first messages they bring in (`EntranceHeld`), so
 * switch-buddy's welcome is said once it is closed rather than under it.
 * `mayOpen` is false while something else holds the window (a frozen server,
 * the usage-data notice): nothing opens or is held then. The Switch Cloud
 * invite, which carries the same notice, is drawn from here so it can wait
 * for this one rather than open beside it.
 */
export const FreeBetaProvider = observer(function FreeBetaProvider({
  mayOpen,
  children,
}: {
  mayOpen: boolean;
  children: ReactNode;
}) {
  const queryClient = useQueryClient();
  const titleId = useId();
  const serverId = switchServersStore.activeServerId;
  const workspaceId = workspacesStore.idOnServerInScope(serverId);
  const flags = useFeatureFlags(serverId);
  const flagsKnown = useFeatureFlagsKnown(serverId);
  const signedIn = serverId !== null && switchServersStore.isConnected(serverId);
  const userId =
    serverId === null ? null : (switchServersStore.statusFor(serverId)?.user?.id ?? null);
  const onboardingInProgress = onboardingStore.inProgress;
  const asking = signedIn && userId !== null && flags.switch_cloud && !onboardingInProgress;
  const seen = useQuery({ ...freeBetaSeenQuery(serverId, userId), enabled: asking });
  useEffect(() => {
    if (seen.isError)
      log.warn('free beta: could not ask the server whether it was shown; not opening it', {
        serverId,
        error: seen.error,
      });
  }, [seen.isError, seen.error, serverId]);
  const buddyIntroAhead = useBuddyIntroAhead(serverId, workspaceId);
  const key = serverId === null || userId === null ? null : freeBetaPersonKey(serverId, userId);
  const moment: FreeBetaMoment = {
    serverId,
    workspaceId,
    onboardingInProgress,
    switchCloud: flags.switch_cloud,
    flagsKnown,
    signedIn,
    userId,
    // A marker that could not be read keeps the notice shut, as shown: it
    // would otherwise open on every launch the read fails.
    seen: !asking ? undefined : seen.isError ? true : seen.data,
    shownOnThisComputer:
      serverId !== null && userId !== null && freeBetaShownHere(serverId, userId),
    buddyIntroAhead,
    inviteShownThisLaunch: cloudInviteStore.shownThisLaunch,
  };
  const fresh = mayOpen && key !== null && !freeBetaStore.hasShown(key);
  const due = fresh && freeBetaDue(moment);
  const shownByInvite = fresh && freeBetaShownByInvite(moment);
  const pending = fresh && freeBetaMayOpen(moment);
  const keeper: FreeBetaRecordKeeper = moment.seen === null ? 'computer' : 'server';

  // Before paint: a window that lands with the notice owed (its marker read
  // on the way, `readFreeBetaBeforeLanding`) is first drawn with it open.
  useLayoutEffect(() => {
    if ((!due && !shownByInvite) || serverId === null || userId === null) return;
    const onRecorded = () => queryClient.setQueryData(freeBetaSeenKey(serverId, userId), true);
    if (due) freeBetaStore.open({ serverId, userId }, keeper, onRecorded);
    else freeBetaStore.record({ serverId, userId }, keeper, onRecorded);
  }, [due, shownByInvite, keeper, serverId, userId, queryClient]);

  const open = freeBetaStore.openFor !== null;
  const held = mayOpen && (open || pending);

  return (
    <EntranceHeld.Provider value={held}>
      {children}
      {open && (
        <Dialog open onOpenChange={(next) => !next && freeBetaStore.close()}>
          <DialogContent aria-labelledby={titleId} className="w-[480px] sm:max-w-[480px]">
            <div className="relative overflow-y-auto">
              <FreeBetaContent titleId={titleId} footer={null} />
              <FreeBetaClose />
            </div>
          </DialogContent>
        </Dialog>
      )}
      {mayOpen && <CloudInviteDialog freeBetaMayOpen={held} />}
    </EntranceHeld.Provider>
  );
});
