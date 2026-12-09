import { Button } from '@switch-console/chat-ui/primitives/button';
import { Dialog, DialogContent } from '@switch-console/chat-ui/primitives/dialog';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { observer } from 'mobx-react-lite';
import { useEffect, useId, useRef, useState } from 'react';
import { onboardingStore } from '@renderer/features/onboarding/onboarding-store';
import { startCloudOnboarding } from '@renderer/features/onboarding/start-cloud-onboarding';
import { buddyIntroStore } from '@renderer/features/switch-buddy/buddy-intro-store';
import { managedServerState } from '@renderer/features/switch-servers/managed-server-state';
import { cloudEntry } from '@renderer/features/switch-servers/switch-cloud-origin';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { useSwitchCloud } from '@renderer/features/switch-servers/use-switch-cloud';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { BUILD_FEATURE_FLAGS } from '@shared/core/feature-flags/feature-flags';
import { cloudInviteDue, cloudInviteStore } from './cloud-invite';
import { freeBetaStore } from './free-beta';
import { FreeBetaClose, FreeBetaContent, useBuddyIntroAhead } from './free-beta-content';

/**
 * Switch Cloud, offered once to someone who set Switch up before it: the Free
 * Beta's sky and copy, with "Try Switch Cloud", which opens the first-run
 * pages for the Cloud from signing in, and "Not now". Drawn by the Free Beta's
 * host, which says whether that notice may still open (`freeBetaMayOpen`): the
 * two never open together, nor in one launch.
 */
export const CloudInviteDialog = observer(function CloudInviteDialog({
  freeBetaMayOpen,
}: {
  freeBetaMayOpen: boolean;
}) {
  const titleId = useId();
  const tryRef = useRef<HTMLButtonElement>(null);
  const cloud = useSwitchCloud();
  const serverId = switchServersStore.activeServerId;
  const workspaceId = workspacesStore.idOnServerInScope(serverId);
  const buddyIntroAhead = useBuddyIntroAhead(serverId, workspaceId);
  const [attempt, setAttempt] = useState<{ connecting: boolean; error: string | null }>({
    connecting: false,
    error: null,
  });
  const due = cloudInviteDue({
    onboardingBuilt: BUILD_FEATURE_FLAGS.onboarding,
    cloud: cloud.kind,
    serverCount: switchServersStore.loaded ? switchServersStore.servers.length : null,
    cloudEntry: cloudEntry(),
    onboardingInProgress: onboardingStore.inProgress,
    managedServerBusy: switchServersStore.servers.some((server) => {
      const reason = managedServerState(server)?.reason;
      return reason === 'starting' || reason === 'updating';
    }),
    shownBefore: cloudInviteStore.shownBefore,
    anotherNoticeThisLaunch: freeBetaStore.shownThisLaunch || buddyIntroStore.answeredThisSession,
    buddyIntroAhead,
    freeBetaMayOpen,
  });

  useEffect(() => {
    if (due) cloudInviteStore.show();
  }, [due]);

  if (!cloudInviteStore.open) return null;

  const tryCloud = () => {
    setAttempt({ connecting: true, error: null });
    startCloudOnboarding().then(
      () => {
        setAttempt({ connecting: false, error: null });
        cloudInviteStore.close();
      },
      (cause: unknown) =>
        setAttempt({
          connecting: false,
          error: failureText(cause, 'Could not connect to Switch Cloud.'),
        })
    );
  };

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !attempt.connecting) cloudInviteStore.close();
      }}
    >
      <DialogContent
        aria-labelledby={titleId}
        initialFocus={tryRef}
        className="w-[480px] sm:max-w-[480px]"
      >
        <div className="relative overflow-y-auto">
          <FreeBetaContent
            titleId={titleId}
            footer={
              <div className="flex flex-col gap-3">
                {attempt.error && (
                  <p role="alert" className="text-xs text-destructive">
                    {attempt.error}
                  </p>
                )}
                <div className="flex justify-end gap-2">
                  <Button
                    variant="ghost"
                    disabled={attempt.connecting}
                    onClick={() => cloudInviteStore.close()}
                  >
                    Not now
                  </Button>
                  <Button ref={tryRef} disabled={attempt.connecting} onClick={tryCloud}>
                    {attempt.connecting && <Spinner size="sm" className="mr-2" />}
                    Try Switch Cloud
                  </Button>
                </div>
              </div>
            }
          />
          <FreeBetaClose />
        </div>
      </DialogContent>
    </Dialog>
  );
});
