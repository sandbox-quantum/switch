import "@switch-console/chat-ui/theme.css";
import appLevelTokensShot from "@switch-console/chat-ui/assets/slack-setup/app-level-tokens.png";
import installAppShot from "@switch-console/chat-ui/assets/slack-setup/install-app.png";
import {
  type ConnectedMessagingApp,
  ConnectMessagingAppDialog,
  type ConnectMessagingAppHost,
  type MessagingAppCreated,
  type MessagingAppWords,
  type NewMessagingApp,
  type OwnAppGuideProps,
  WebhookAddressStep,
} from "@switch-console/chat-ui/components/connect-messaging-app";
import { SignalOwnAppGuide } from "@switch-console/chat-ui/components/signal-own-app-guide";
import { SlackOwnAppGuide, type SlackSetupShot } from "@switch-console/chat-ui/components/slack-own-app-guide";
import { ZulipOwnAppGuide } from "@switch-console/chat-ui/components/zulip-own-app-guide";
import { bridgeConfigFields, privateAddress } from "@switch-console/chat-ui/model/connect-messaging-app";
import { Dialog, DialogContent } from "@switch-console/chat-ui/primitives/dialog";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useAuth } from "../../data/AuthContext";
import { openInstallTab } from "../../data/installTab";
import { messagingClient } from "../../data/clients";
import { ApiError } from "../../data/gatewayCall";
import { platformLabel } from "../../theme/format";
import { useWebBridgeIcons } from "../chats/WebChatHost";
import { describeError } from "./describeError";
import { LINK_CALLS } from "./deviceLinkCalls";
import { openExternal, WebConfirmButton } from "../../components/chatUiHost";

const beginAppInstall = (...args: Parameters<typeof messagingClient.beginAppInstall>) => messagingClient.beginAppInstall(...args);

const DOCS_URL = "https://docs.switchagents.ai/switch-rooms/deploy/messaging-apps";

const WORDS: MessagingAppWords = {
  thisServer: "Switch",
  yourServers: "Switch’s",
  currentDefault: "the current default",
  onTheServer: "in Switch’s configuration",
  connection: "messaging app",
  appName: "Switch",
};

const SHOTS: Record<SlackSetupShot, string> = {
  "install-app": installAppShot,
  "app-level-tokens": appLevelTokensShot,
};

const messagingAppsQueryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

interface Props {
  open: boolean;
  /** The messaging app to open on, as its bridge type; "" to let the person pick. */
  initialType: string;
  onClose: () => void;
  onSuccess: (app: ConnectedMessagingApp) => void;
  /** It closed while a linked phone's connection was still starting (`useRereadWhileStarting`). */
  onLeftStarting: () => void;
}

/** The platform's page opens in a tab of its own (`installTab.ts`); this one keeps watching for the new connection. */
function openWhenReady() {
  const tab = openInstallTab();
  return {
    open: (url: string) => {
      tab.open(url);
      return Promise.resolve(true);
    },
    cancel: tab.cancel,
  };
}

async function createApp(app: NewMessagingApp): Promise<MessagingAppCreated> {
  try {
    const bridge = await messagingClient.createBridge(
      app.bridgeType,
      app.displayName,
      app.connectionConfig,
      app.channelCreationEnabled,
      app.setAsDefault,
    );
    return {
      kind: "created",
      bridge: {
        id: bridge.bridge_id,
        displayName: bridge.display_name,
        receivesWebhooks: bridge.receives_webhooks,
        webhookUrl: bridge.webhook_url,
      },
    };
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    if (error.status === 401)
      return { kind: "refused", message: "Your session expired. Sign in again, then retry." };
    if (error.status === 403)
      return { kind: "refused", message: "Connecting a messaging app requires an admin of this workspace." };
    // Switch checked the details against the platform's own config, so its wording says what is wrong.
    if (error.status === 400 || error.status === 422)
      return { kind: "refused", message: `Switch rejected these details: ${error.message}` };
    throw error;
  }
}

async function messagingAppTypes() {
  return ((await messagingClient.bridgeTypes()) ?? []).map((type) => ({
    key: type.key,
    fields: bridgeConfigFields(type.config_schema),
    channelCreationSupported: type.channel_creation_supported,
    directorySearchSupported: type.directory_search_supported ?? true,
    receivesWebhooks: type.receives_webhooks,
    publicAddress: type.public_address ?? null,
    docsSlug: type.docs_slug ?? null,
  }));
}

/**
 * The shared own-app setup of each platform that has one, reaching Switch
 * through the dashboard's API: Slack's, whose pictures open full size in a tab
 * where Console expands them in place, and Zulip's.
 */
function OwnAppGuide({
  tenantId,
  docsUrl,
  platform,
  ...props
}: OwnAppGuideProps & { tenantId: string; docsUrl: (platform: string) => string }) {
  switch (platform) {
    case "slack":
      return (
        <SlackOwnAppGuide
          {...props}
          host={{
            scope: tenantId,
            thisServer: WORDS.thisServer,
            setup: async () => {
              const setup = await messagingClient.slackOwnAppSetup();
              return {
                createUrl: setup.create_url,
                manifestJson: setup.manifest ? JSON.stringify(setup.manifest, null, 2) : null,
              };
            },
            checkTokens: async ({ botToken, appToken }) => {
              const checked = await messagingClient.checkSlackTokens(botToken, appToken);
              return {
                workspaceId: checked.workspace_id,
                workspaceName: checked.workspace_name,
                botName: checked.bot_name,
              };
            },
            docsUrl: docsUrl("slack"),
            openExternal,
            describeError,
            // The picture opens full size in a tab, where Console expands it in place.
            renderShot: (shot, alt) => (
              <a href={SHOTS[shot]} target="_blank" rel="noopener noreferrer" className="block">
                <img src={SHOTS[shot]} alt={alt} className="w-full rounded-lg" />
              </a>
            ),
          }}
        />
      );
    case "signal":
      return (
        <SignalOwnAppGuide
          {...props}
          host={{
            scope: tenantId,
            platformLabel,
            describeError,
            ...LINK_CALLS,
            checkDaemon: (daemon) => messagingClient.checkSignalDaemon(daemon),
            docsUrl: docsUrl("signal"),
            openExternal,
          }}
        />
      );
    case "zulip":
      return (
        <ZulipOwnAppGuide
          {...props}
          host={{
            scope: tenantId,
            checkServer: (serverUrl) => messagingClient.checkZulipServer(serverUrl),
            checkAccount: (account) => messagingClient.checkZulipAccount(account),
            checkBot: (bot) => messagingClient.checkZulipBot(bot),
            docsUrl: docsUrl("zulip"),
            openExternal,
            describeError,
          }}
        />
      );
  }
}

/**
 * Console's Connect a messaging app dialog, on the web: Switch's own apps in
 * one click first, then your own app, with Slack's and Zulip's setup walked
 * through and checked as it goes, and Signal's daemon checked and a phone
 * linked to it. A click outside leaves it open, as
 * in Console; Escape closes it unless a connect is under way.
 */
export default function RegisterMessagingAppDialog({ open, initialType, onClose, onSuccess, onLeftStarting }: Props) {
  const [guarded, setGuarded] = useState(false);
  return (
    <Dialog
      open={open}
      onOpenChange={(next, details) => {
        if (next || details.reason === "outside-press" || (guarded && details.reason === "escape-key")) return;
        onClose();
      }}
    >
      <DialogContent>
        {open && (
          <QueryClientProvider client={messagingAppsQueryClient}>
            <ConnectApp
              platform={initialType || undefined}
              onConnected={(app) => {
                onSuccess(app);
                onClose();
              }}
              onClose={onClose}
              onLeftStarting={onLeftStarting}
              setGuarded={setGuarded}
            />
          </QueryClientProvider>
        )}
      </DialogContent>
    </Dialog>
  );
}

/** The dialog's content alone, for a dialog that goes on to further steps once the app is connected. */
export function ConnectMessagingAppContent(props: {
  platform: string;
  onConnected: (app: ConnectedMessagingApp) => void;
  onClose: () => void;
  onLeftStarting: () => void;
  setGuarded: (guarded: boolean) => void;
}) {
  return (
    <QueryClientProvider client={messagingAppsQueryClient}>
      <ConnectApp {...props} />
    </QueryClientProvider>
  );
}

function ConnectApp({
  platform,
  onConnected,
  onClose,
  onLeftStarting,
  setGuarded,
}: {
  platform: string | undefined;
  onConnected: (app: ConnectedMessagingApp) => void;
  onClose: () => void;
  onLeftStarting: () => void;
  setGuarded: (guarded: boolean) => void;
}) {
  const { session, canAdminTenant } = useAuth();
  const tenantId = session?.tenant?.id ?? "";
  const types = useQuery({ queryKey: ["messaging-app-types", tenantId], queryFn: messagingAppTypes });
  const offers = useQuery({
    queryKey: ["messaging-app-offers", tenantId],
    queryFn: async () => {
      const found = await messagingClient.installablePlatforms();
      return {
        installable: [...found],
        claimable: (found.claimable ?? []).map((each) => ({
          platform: each.platform,
          connected: each.connected,
          canAddChat: each.can_add_chat,
        })),
        linkable: found.linkable ?? [],
      };
    },
    enabled: canAdminTenant,
  });
  const bridgeIcons = useWebBridgeIcons();
  const docsUrl = (key: string) => {
    const slug = types.data?.find((type) => type.key === key)?.docsSlug;
    return slug ? `${DOCS_URL}/${slug}` : DOCS_URL;
  };

  const host: ConnectMessagingAppHost = {
    scope: tenantId,
    words: WORDS,
    serverName: session?.tenant?.name ?? null,
    hasWorkspace: session?.tenant != null,
    isAdmin: canAdminTenant,
    blocker: canAdminTenant
      ? null
      : "Connecting a messaging app requires an admin of this workspace. You are a member without admin rights, so Switch would refuse it.",
    types,
    offers,
    // Reached at a private address, Switch is most likely not reachable from the internet either.
    serverUnreachable: privateAddress(window.location.origin),
    platformLabel,
    docsUrl,
    icons: bridgeIcons,
    openExternal,
    openWhenReady,
    describeError,
    listBridges: async () =>
      ((await messagingClient.bridges()) ?? []).map((bridge) => ({
        id: bridge.bridge_id,
        type: bridge.bridge_type,
        displayName: bridge.display_name,
      })),
    beginInstall: beginAppInstall,
    // Install reports are Switch Console's usage data; the dashboard sends none.
    appInstalled: () => {},
    beginChatClaim: async (key) => {
      const claim = await messagingClient.beginChatClaim(key);
      return { url: claim.url, code: claim.code, botHandle: claim.bot_handle };
    },
    ...LINK_CALLS,
    leftWhileStarting: onLeftStarting,
    createBridge: createApp,
    setCloseGuard: setGuarded,
    renderOwnAppGuide: (props) => <OwnAppGuide {...props} tenantId={tenantId} docsUrl={docsUrl} />,
    renderWebhookStep: ({ platform: key, webhookUrl }) => (
      <WebhookAddressStep label={platformLabel(key)} webhookUrl={webhookUrl} words={WORDS} />
    ),
    ConfirmButton: WebConfirmButton,
  };

  return (
    <ConnectMessagingAppDialog
      host={host}
      platform={platform}
      onConnected={onConnected}
      onClose={onClose}
    />
  );
}
