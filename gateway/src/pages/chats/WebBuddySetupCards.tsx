import {
  type BuddyInstallReturn,
  type BuddySetupServices,
  BuddySetupCards,
} from "@switch-console/chat-ui/components/buddy-setup-cards";
import type { ChatSummary } from "@switch-console/chat-ui/contracts/chats";
import { useChatHost } from "@switch-console/chat-ui/host";
import {
  type BuddyPlatform,
  type BuddyRefusal,
  REFUSAL_CODES,
  type RemoteBridge,
  buddyRestartedHandoffRequestId,
  buddyHandoffRequestId,
} from "@switch-console/chat-ui/model/buddy-setup-step";
import { buddyChannelOpener } from "@switch-console/chat-ui/model/buddy-welcome-message";
import { webPageChannelLinks } from "@switch-console/chat-ui/model/channel-links";
import { useQuery } from "@tanstack/react-query";
import { observer } from "mobx-react-lite";
import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router";
import { useAuth } from "../../data/AuthContext";
import { type BridgeDetail, fetchBridges, fetchMyIdentities, fetchRoom } from "../../data/api";
import { openChannelLink } from "../../data/channelLinks";
import type { InstallReturn } from "../../data/installReturn";
import { ConnectMessagingAppContent } from "../collaborations/RegisterMessagingAppDialog";
import { LinkAccountPanel } from "../messaging-apps/LinkAccountDialog";
import { useInstallReturn } from "../messaging-apps/useInstallReturn";
import { isListed } from "../../telemetry/events";
import { report } from "../../telemetry/report";
import { ChatRequestError, webChatsClient } from "./webChatClient";

/** What the person says in the Welcome chat when they choose to stay in the dashboard's chat. */
export const WEB_BUDDY_STAY_MESSAGE = "I’ll stay here in Switch for now.";

function refusalOf(cause: unknown): BuddyRefusal | null {
  if (!(cause instanceof ChatRequestError) || !cause.apiCode) return null;
  if (!REFUSAL_CODES.includes(cause.apiCode)) return null;
  return { code: cause.apiCode as BuddyRefusal["code"], message: cause.message };
}

function failureText(cause: unknown, fallback: string): string {
  return cause instanceof Error && cause.message ? cause.message : fallback;
}

const BUDDY_PLATFORMS: readonly string[] = ["slack", "teams", "discord", "telegram"];

/** An install that came back, for the cards: only for an app they offer. */
function buddyInstallReturn(outcome: InstallReturn | null): BuddyInstallReturn | null {
  if (outcome === null || !BUDDY_PLATFORMS.includes(outcome.platform)) return null;
  const platform = outcome.platform as BuddyPlatform;
  switch (outcome.kind) {
    case "connected":
      return { kind: "connected", platform, bridgeId: outcome.bridgeId };
    case "cancelled":
      return { kind: "cancelled", platform };
    case "failed":
      return { kind: "failed", platform, message: outcome.message };
  }
}

/**
 * Console's chat-app tiles under switch-buddy's Welcome chat, on the web:
 * one dialog walks the person from connecting an app, through linking their
 * account, to the private channel, made with the same chat call Console
 * makes. An install leaves for the platform's page in this tab and comes back
 * here, where the dialog opens again on the next step.
 */
export const WebBuddySetupCards = observer(function WebBuddySetupCards({
  serverId,
  roomId,
  agentId,
  agentName,
}: {
  serverId: string;
  roomId: string;
  agentId: string;
  agentName: string;
}) {
  const { user, session } = useAuth();
  const host = useChatHost();
  const navigate = useNavigate();
  const [installReturn, forgetInstallReturn] = useInstallReturn();
  const buddyReturn = useMemo(() => buddyInstallReturn(installReturn), [installReturn]);
  const scope = session?.tenant?.id ?? "none";
  const firstName = user?.name?.split(/\s+/)[0] || null;

  const bridgesQuery = useQuery({
    queryKey: ["buddy-setup-bridges", scope],
    queryFn: async () => (await fetchBridges()) ?? [],
  });
  const identitiesQuery = useQuery({
    queryKey: ["buddy-setup-identities", scope],
    queryFn: fetchMyIdentities,
  });

  const timeline = host.chats.timelines.get(serverId, roomId);
  const stayed =
    timeline.messages.some(
      (message) => message.sender.kind === "human" && message.body === WEB_BUDDY_STAY_MESSAGE,
    ) || timeline.pending.some((send) => send.body === WEB_BUDDY_STAY_MESSAGE);

  const handOff = (bridge: RemoteBridge, requestId: string, resumeOnly: boolean) =>
    webChatsClient
      .createChat({
        agentIds: [agentId],
        name: null,
        bridgeId: bridge.id,
        requestId,
        greeting: buddyChannelOpener(firstName, host.bridgePlatformLabel(bridge.type)),
        resumeOnly,
      })
      .then((chat: ChatSummary) => {
        host.chats.add(serverId, chat);
        return chat;
      });

  const resumeOne = async (bridge: RemoteBridge, requestId: string) => {
    try {
      return await handOff(bridge, requestId, true);
    } catch (cause) {
      if (cause instanceof ChatRequestError && cause.apiCode === "NO_SUCH_OPERATION") return null;
      throw cause;
    }
  };

  const services: BuddySetupServices = {
    scope,
    useBridges: () => ({
      data:
        bridgesQuery.data?.map((bridge) => ({
          id: bridge.bridge_id,
          type: bridge.bridge_type,
          displayName: bridge.display_name,
          status: bridge.status,
          directorySearchSupported: bridge.directory_search_supported,
        })) ?? null,
      isError: bridgesQuery.isError,
      refetch: bridgesQuery.refetch,
    }),
    useIdentities: () => ({
      identities:
        identitiesQuery.data?.map((identity) => ({
          bridgeId: identity.bridge_id,
          externalUserId: identity.external_user_id,
        })) ?? null,
      error: identitiesQuery.error,
      refresh: () => void identitiesQuery.refetch(),
    }),
    // A first hand-off made for an account no longer linked gives way to the one
    // started again for the account linked now, as Console's does.
    resume: async (bridge, accountIds) => {
      try {
        return await resumeOne(bridge, buddyHandoffRequestId(agentId, bridge.id));
      } catch (cause) {
        const only = accountIds.length === 1 ? accountIds[0] : undefined;
        if (refusalOf(cause)?.code !== "LINKED_ACCOUNT_CHANGED" || only === undefined) throw cause;
        const restarted = await resumeOne(
          bridge,
          buddyRestartedHandoffRequestId(agentId, bridge.id, only),
        );
        if (restarted === null) throw cause;
        return restarted;
      }
    },
    handOff: (bridge, requestId) => handOff(bridge, requestId, false),
    refusalOf,
    failureText,
    roomChannel: async (id) => {
      const room = await fetchRoom(id);
      return {
        channelName: room?.linked_channel_name ?? null,
        channelUrl: room?.external_channel_url ?? null,
        createdAt: room?.created_at ?? null,
      };
    },
    steps: {
      kind: "dialog",
      renderConnect: ({ platform, notice, onConnected, onClose, setGuarded }) => (
        <ConnectMessagingAppContent
          platform={platform}
          notice={notice}
          onConnected={(app) => onConnected(app.bridgeId)}
          onClose={onClose}
          setGuarded={setGuarded}
        />
      ),
      renderLinkAccount: ({ bridge, onLinked, setGuarded }) => {
        const app = bridgesQuery.data?.find((each) => each.bridge_id === bridge.id);
        if (!app) return null;
        return (
          <LinkAccountStep
            key={bridge.id}
            app={app}
            currentUserId={user?.id ?? null}
            setGuarded={setGuarded}
            onLinked={() => {
              void identitiesQuery.refetch();
              onLinked();
            }}
          />
        );
      },
      installReturn: buddyReturn,
      onInstallReturnSeen: forgetInstallReturn,
    },
    manageLinkedAccounts: () => navigate("/settings/messaging-apps"),
    openChannel: (url) => openChannelLink(url),
    channelInBrowser: (url) => webPageChannelLinks(url).browser,
    stay: {
      icon: (
        <>
          <img src="/switch_logo_dark.svg" alt="" width={28} height={28} className="dark:hidden" />
          <img
            src="/switch_logo_light.svg"
            alt=""
            width={28}
            height={28}
            className="hidden dark:block"
          />
        </>
      ),
      name: "Switch",
      message: WEB_BUDDY_STAY_MESSAGE,
    },
    stayed,
    onStay: () =>
      timeline.send({
        body: WEB_BUDDY_STAY_MESSAGE,
        threadRootId: null,
        mentionAgentIds: [],
        mentionUserIds: [],
        mentionSpans: [],
        files: [],
        requestId: null,
      }),
    bridgeIcon: (bridgeType, size) => <host.BridgeIcon bridgeType={bridgeType} size={size} />,
    inviteCommand: (bridge, name) => (
      <code className="rounded bg-background px-2 py-1 font-mono text-sm select-all">
        {bridge.type === "telegram" ? "/invite_agent" : "!invite-agent"} @{name}
      </code>
    ),
    // The step-by-step list for Telegram is Console's; here it is the plain link card.
    checklist: () => null,
    // Whether they are talking to the buddy there is read by Console alone for now.
    useTalking: () => ({ inGroup: false, inChannel: false }),
    info: null,
    createdSince: () => null,
    report: (action, step, platform) =>
      report("buddy_setup_card", {
        action,
        step: isListed("buddy_setup_card", "step", step) ? step : "unknown",
        platform: platform && isListed("buddy_setup_card", "platform", platform) ? platform : "none",
      }),
  };

  return <BuddySetupCards services={services} agentId={agentId} agentName={agentName} />;
});

/**
 * The link step inside the walk-through dialog. Requests in flight are
 * counted, as the link dialog counts them, so one from a screen already left
 * behind does not release the dialog while another is still running.
 */
function LinkAccountStep({
  app,
  currentUserId,
  setGuarded,
  onLinked,
}: {
  app: BridgeDetail;
  currentUserId: string | null;
  setGuarded: (guarded: boolean) => void;
  onLinked: () => void;
}) {
  const [inFlight, setInFlight] = useState(0);
  const onBusy = useCallback((busy: boolean) => setInFlight((n) => n + (busy ? 1 : -1)), []);
  useEffect(() => {
    setGuarded(inFlight > 0);
  }, [inFlight, setGuarded]);
  return (
    <LinkAccountPanel
      open={{ app, confirm: null }}
      currentUserId={currentUserId}
      onBusy={onBusy}
      onConfirming={() => {}}
      onDone={(outcome) => {
        if (outcome !== null) onLinked();
      }}
    />
  );
}
