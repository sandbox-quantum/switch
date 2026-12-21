import {
  type BuddySetupServices,
  BuddySetupCards,
} from "@switch-console/chat-ui/components/buddy-setup-cards";
import type { ChatSummary } from "@switch-console/switch-client/contracts/chats";
import { useChatHost } from "@switch-console/chat-ui/host";
import {
  type BuddyRefusal,
  REFUSAL_CODES,
  type RemoteBridge,
  buddyRestartedHandoffRequestId,
  buddyHandoffRequestId,
  buddyHandoffSpace,
} from "@switch-console/chat-ui/model/buddy-setup-step";
import { buddyChannelOpener } from "@switch-console/chat-ui/model/buddy-welcome-message";
import { webPageChannelLinks } from "@switch-console/chat-ui/model/channel-links";
import { useQuery } from "@tanstack/react-query";
import { observer } from "mobx-react-lite";
import { useCallback, useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { useAuth } from "../../data/AuthContext";
import type { BridgeDetail } from "@switch-console/switch-client/contracts/messaging";
import { messagingClient } from "../../data/clients";
import { roomsClient } from "../../data/clients";
import { openChannelLink } from "../../data/channelLinks";
import { useRereadWhileStarting } from "../collaborations/deviceLinkCalls";
import { ConnectMessagingAppContent } from "../collaborations/RegisterMessagingAppDialog";
import TeamsPlacementDialog from "../collaborations/TeamsPlacementDialog";
import { LinkAccountPanel } from "../messaging-apps/LinkAccountDialog";
import { LINKED_PARAM } from "../messaging-apps/linkReturn";
import { isListed } from "../../telemetry/events";
import { report } from "../../telemetry/report";
import { GatewayRequestError } from "@switch-console/switch-client/client/browser-gateway";
import { webChatsClient } from "./webChatClient";

const fetchMyIdentities = (...args: Parameters<typeof messagingClient.myIdentities>) => messagingClient.myIdentities(...args);

/** What the person says in the Welcome chat when they choose to stay in the dashboard's chat. */
export const WEB_BUDDY_STAY_MESSAGE = "I’ll stay here in Switch for now.";

function refusalOf(cause: unknown): BuddyRefusal | null {
  if (!(cause instanceof GatewayRequestError) || !cause.apiCode) return null;
  if (!REFUSAL_CODES.includes(cause.apiCode)) return null;
  return { code: cause.apiCode as BuddyRefusal["code"], message: cause.message };
}

function failureText(cause: unknown, fallback: string): string {
  return cause instanceof Error && cause.message ? cause.message : fallback;
}

/** The workspace's messaging-app connections, as the setup cards and the banner above New Room read them. */
export function useWorkspaceBridges() {
  const { session } = useAuth();
  return useQuery({
    queryKey: ["workspace-bridges", session?.tenant?.id ?? "none"],
    queryFn: async () => (await messagingClient.bridges()) ?? [],
  });
}

/**
 * Console's chat-app tiles under switch-buddy's Welcome chat, on the web:
 * one dialog walks the person from connecting an app, through linking their
 * account, to the private channel, made with the same chat call Console
 * makes. An install opens the platform's page in a tab of its own, and the
 * dialog moves on once the new connection shows up.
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
  const { user, session, canAdminTenant } = useAuth();
  const host = useChatHost();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  // Back here from linking an account in a messaging app (`?linked=<app>`,
  // `linkReturn.ts`): the walk-through opens on that app again. Taken from
  // the address, so a refresh or Back does not open it again.
  const [openOnBridgeId] = useState(() => params.get(LINKED_PARAM));
  useEffect(() => {
    if (!params.has(LINKED_PARAM)) return;
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.delete(LINKED_PARAM);
        return next;
      },
      { replace: true },
    );
  }, [params, setParams]);
  const scope = session?.tenant?.id ?? "none";
  const firstName = user?.name?.split(/\s+/)[0] || null;

  const bridgesQuery = useWorkspaceBridges();
  const rereadWhileStarting = useRereadWhileStarting(() => void bridgesQuery.refetch());
  // The connection whose Microsoft Teams teams are being managed, from the Teams step.
  const [teamsTarget, setTeamsTarget] = useState<BridgeDetail | null>(null);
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
        greeting: buddyChannelOpener(
          firstName,
          host.bridgePlatformLabel(bridge.type),
          buddyHandoffSpace(bridge.type),
        ),
        resumeOnly,
        announceRoomId: roomId,
      })
      .then((chat: ChatSummary) => {
        host.chats.add(serverId, chat);
        return chat;
      });

  const resumeOne = async (bridge: RemoteBridge, requestId: string) => {
    try {
      return await handOff(bridge, requestId, true);
    } catch (cause) {
      if (cause instanceof GatewayRequestError && cause.apiCode === "NO_SUCH_OPERATION") return null;
      throw cause;
    }
  };

  const services: BuddySetupServices = {
    scope,
    canConnect: canAdminTenant,
    useBridges: () => ({
      data:
        bridgesQuery.data?.map((bridge) => ({
          id: bridge.bridge_id,
          type: bridge.bridge_type,
          displayName: bridge.display_name,
          status: bridge.status,
          directorySearchSupported: bridge.directory_search_supported,
          channelCreationBlocker: bridge.channel_creation_blocker ?? null,
          teamPlacementSupported: bridge.team_placement_supported,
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
      const room = await roomsClient.get(id);
      return {
        channelName: room?.linked_channel_name ?? null,
        channelUrl: room?.external_channel_url ?? null,
        createdAt: room?.created_at ?? null,
      };
    },
    steps: {
      kind: "dialog",
      renderConnect: ({ platform, onConnected, onClose, setGuarded }) => (
        <ConnectMessagingAppContent
          platform={platform}
          onConnected={(app) => onConnected(app.bridgeId)}
          onClose={onClose}
          onLeftStarting={rereadWhileStarting}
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
    platformLabel: (bridgeType) => host.bridgePlatformLabel(bridgeType),
    manageTeams: canAdminTenant
      ? (bridge) => {
          const app = bridgesQuery.data?.find((each) => each.bridge_id === bridge.id);
          if (!app) throw new Error(`Messaging app ${bridge.id} is not one of this workspace's.`);
          setTeamsTarget(app);
        }
      : null,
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

  return (
    <>
      <BuddySetupCards
        services={services}
        agentId={agentId}
        agentName={agentName}
        openOnBridgeId={openOnBridgeId}
      />
      <TeamsPlacementDialog
        bridge={teamsTarget}
        onClose={() => setTeamsTarget(null)}
        onChanged={() => void bridgesQuery.refetch()}
      />
    </>
  );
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
      doneLabel="Continue"
      offerBuddy={false}
      onBusy={onBusy}
      onConfirming={() => {}}
      onLinked={() => {}}
      onDone={(outcome) => {
        if (outcome !== null) onLinked();
      }}
    />
  );
}
