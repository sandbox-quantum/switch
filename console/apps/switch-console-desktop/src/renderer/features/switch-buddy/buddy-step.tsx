import { GetStartedAlert } from '@switch-console/chat-ui/components/get-started';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { useEffect, useRef, useState } from 'react';
import { FirstRunBackdrop, FirstRunFrame } from '@renderer/features/onboarding/first-run-frame';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { buddyOffered } from './buddy-identity';
import { reportBuddyStep } from './buddy-telemetry';
import { MeetBuddyPage } from './meet-buddy-page';

/**
 * The first run's last step: meeting switch-buddy, on a server that offers it.
 *
 * The buddy is made from a template the server ships, behind its
 * `switch_buddy` flag (and agent management, which the buddy runs as). A
 * server that does not turn them on — an older one among them — is not asked
 * for a buddy it cannot make: the flow ends on the server as it did before.
 * The flags are read afresh here, after sign-in, rather than trusted from a
 * read made before there was an account; they also say whether the server
 * offers agents on Switch Cloud (`hosted_agents`), which decides where Meet
 * switch-buddy puts the buddy.
 */
export function BuddyStep({
  serverId,
  workspaceId,
  onCreated,
  onSkip,
  onHasBuddy,
  onSetupOpened,
  onNotOffered,
}: {
  serverId: string;
  workspaceId: string;
  onCreated: (agent: { agentId: string; name: string }) => void;
  onSkip: () => void;
  /** The person already has a buddy, made on the dashboard or before: there is nothing to meet. */
  onHasBuddy: () => void;
  /** The person chose to set up a provider other than those already signed in, for the flow to count. */
  onSetupOpened: () => void;
  onNotOffered: () => void;
}) {
  const [offered, setOffered] = useState<boolean | { error: string } | null>(null);
  const [cloudOffered, setCloudOffered] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let live = true;
    setOffered(null);
    void (async () => {
      try {
        await rpc.featureFlags.refresh();
        const { data } = await rpc.featureFlags.get(serverId);
        // Flags that could not be read are not an answer: off would skip the buddy on a guess.
        if (data.error !== null) throw new Error(data.error);
        if (!live) return;
        setCloudOffered(data.flags.hosted_agents);
        setOffered(buddyOffered(data.flags));
      } catch (cause) {
        if (!live) return;
        reportBuddyStep('flags_failed', null, serverId);
        setOffered({
          error: failureText(cause, 'Could not ask the server what it offers.'),
        });
      }
    })();
    return () => {
      live = false;
    };
  }, [serverId, attempt]);

  // Once: leaving the flow unmounts this page.
  const left = useRef(false);
  useEffect(() => {
    if (offered !== false || left.current) return;
    left.current = true;
    reportBuddyStep('not_offered', null, serverId);
    onNotOffered();
  }, [offered, onNotOffered, serverId]);

  // buddy's frame with nothing said yet while the server is asked, so it runs
  // straight on into the page it opens on.
  if (offered === null || offered === false) return <FirstRunBackdrop />;
  if (offered !== true)
    return (
      <FirstRunFrame
        intro={null}
        step="buddy-flags"
        title="Meet switch-buddy"
        lines={[]}
        actions={
          <>
            <Button
              variant="ghost"
              onClick={() => {
                reportBuddyStep('skip', null, serverId);
                onSkip();
              }}
            >
              Skip for now
            </Button>
            <Button
              onClick={() => {
                reportBuddyStep('flags_retry', null, serverId);
                setAttempt((n) => n + 1);
              }}
            >
              Try again
            </Button>
          </>
        }
      >
        <GetStartedAlert>{offered.error}</GetStartedAlert>
      </FirstRunFrame>
    );
  return (
    <MeetBuddyPage
      serverId={serverId}
      workspaceId={workspaceId}
      cloudOffered={cloudOffered}
      onCreated={onCreated}
      onSkip={onSkip}
      onHasBuddy={onHasBuddy}
      onSetupOpened={onSetupOpened}
    />
  );
}
