import appLevelTokensShot from '@switch-console/chat-ui/assets/slack-setup/app-level-tokens.png';
import installAppShot from '@switch-console/chat-ui/assets/slack-setup/install-app.png';
import type { OwnAppGuideProps } from '@switch-console/chat-ui/components/connect-messaging-app';
import { SignalOwnAppGuide } from '@switch-console/chat-ui/components/signal-own-app-guide';
import {
  SlackOwnAppGuide,
  type SlackSetupShot,
} from '@switch-console/chat-ui/components/slack-own-app-guide';
import { ZulipOwnAppGuide } from '@switch-console/chat-ui/components/zulip-own-app-guide';
import { bridgePlatformLabel, bridgeSetupDocsUrl } from '@renderer/lib/components/bridge-platform';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { openExternalUrl } from '@renderer/lib/open-external';
import { ExpandableImage } from '@renderer/lib/ui/expandable-image';
import { linkCalls } from './device-link-calls';

const SHOTS: Record<SlackSetupShot, string> = {
  'install-app': installAppShot,
  'app-level-tokens': appLevelTokensShot,
};

/**
 * The shared own-app setup of each platform that has one, reaching the server
 * through Console's IPC: Slack's, with its pictures expandable to full size,
 * Zulip's, and Signal's, which checks the workspace's daemon and can link a
 * phone to it. Discord has no way to pre-fill an app, so it keeps the setup
 * guide alone.
 */
export function OwnAppGuide({
  workspaceId,
  platform,
  ...props
}: OwnAppGuideProps & { workspaceId: string }) {
  switch (platform) {
    case 'slack':
      return (
        <SlackOwnAppGuide
          {...props}
          host={{
            scope: workspaceId,
            thisServer: 'this server',
            setup: () => rpc.workspaces.slackOwnAppSetup(workspaceId),
            checkTokens: (tokens) => rpc.workspaces.checkSlackTokens({ workspaceId, ...tokens }),
            docsUrl: bridgeSetupDocsUrl('slack'),
            openExternal: openExternalUrl,
            describeError: failureText,
            renderShot: (shot, alt) => (
              <ExpandableImage
                src={SHOTS[shot]}
                alt={alt}
                containerClassName="block"
                className="w-full rounded-lg"
              />
            ),
          }}
        />
      );
    case 'signal':
      return (
        <SignalOwnAppGuide
          {...props}
          host={{
            scope: workspaceId,
            platformLabel: bridgePlatformLabel,
            describeError: failureText,
            ...linkCalls(workspaceId),
            checkDaemon: (daemon) => rpc.workspaces.checkSignalDaemon({ workspaceId, ...daemon }),
            docsUrl: bridgeSetupDocsUrl('signal'),
            openExternal: openExternalUrl,
          }}
        />
      );
    case 'zulip':
      return (
        <ZulipOwnAppGuide
          {...props}
          host={{
            scope: workspaceId,
            checkServer: (serverUrl) => rpc.workspaces.checkZulipServer({ workspaceId, serverUrl }),
            checkAccount: (account) =>
              rpc.workspaces.checkZulipAccount({ workspaceId, ...account }),
            checkBot: (bot) => rpc.workspaces.checkZulipBot({ workspaceId, ...bot }),
            docsUrl: bridgeSetupDocsUrl('zulip'),
            openExternal: openExternalUrl,
            describeError: failureText,
          }}
        />
      );
  }
}
