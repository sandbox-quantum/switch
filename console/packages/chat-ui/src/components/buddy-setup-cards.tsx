import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowRight, CheckCircle2 } from 'lucide-react';
import { type ReactNode, useEffect, useRef, useState } from 'react';
import type { ChatSummary } from '../contracts/chats';
import {
  type BuddyHandoffSpace,
  type BuddyPlatform,
  type BuddyRefusal,
  type BuddyResume,
  type BuddySetupStep,
  type BuddyTiles,
  buddyHandedOffPlatform,
  buddyHandoffRequestId,
  buddyHandoffSpace,
  buddyPlatform,
  buddyPlatforms,
  buddyRestartedHandoffRequestId,
  buddyResumeBridges,
  buddySetupStep,
  buddyTiles,
  type LinkedIdentity,
  type RemoteBridge,
} from '../model/buddy-setup-step';
import { cn } from '../model/cn';
import { wordList } from '../model/word-list';
import { Alert, AlertAction, AlertDescription } from '../primitives/alert';
import { Button } from '../primitives/button';
import {
  Dialog,
  DialogContent,
  DialogContentArea,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../primitives/dialog';
import { Spinner } from '../primitives/spinner';

/**
 * What the setup cards need from the app drawing them: its reads of the
 * person's chat-app connections and linked accounts, the hand-off itself, and
 * where its own pages for connecting an app and linking an account are.
 * Console and the web dashboard each give their own.
 */
export type BuddySetupServices<B extends RemoteBridge = RemoteBridge> = {
  /** Keys the cards' cached reads, so two workspaces never share them. */
  scope: string;
  /**
   * Whether the person may connect a chat app to the workspace, as the server
   * decides it: an admin of it, or the operator running the server. Anyone
   * else is offered only the apps already connected.
   */
  canConnect: boolean;
  /** The workspace's chat-app connections; `refetch` reads them again. */
  useBridges: () => {
    data: B[] | null;
    isError: boolean;
    refetch: () => Promise<unknown>;
  };
  /**
   * The keys of the platforms the server can connect, from its own list; null
   * while unread, or where it could not be read. An app only some servers have
   * (Google Chat) is offered from it.
   */
  useServerPlatforms: () => readonly string[] | null;
  /** The person's linked accounts; `refresh` reads them again. */
  useIdentities: () => {
    identities: LinkedIdentity[] | null;
    error: unknown;
    refresh: () => void;
  };
  /**
   * The buddy's channel (on Teams, chat) on `bridge` when a hand-off was
   * started there, finished; null when none was.
   */
  resume: (bridge: B, accountIds: string[]) => Promise<ChatSummary | null>;
  /**
   * Makes the person's private channel with the buddy on `bridge`; on Teams,
   * opens their chat with the Switch app.
   */
  handOff: (bridge: B, requestId: string) => Promise<ChatSummary>;
  /** The linked-account refusal in a failed hand-off, else null. */
  refusalOf: (cause: unknown) => BuddyRefusal | null;
  /** A failure, in words for the person. */
  failureText: (cause: unknown, fallback: string) => string;
  /** The hand-off room's channel: its name and a link to open it in the chat app. */
  roomChannel: (roomId: string) => Promise<{
    channelName: string | null;
    channelUrl: string | null;
    createdAt: string | null;
  }>;
  /** How connecting an app and linking an account are shown. */
  steps: BuddySetupSteps<B>;
  /** Opens where the person manages their linked accounts. */
  manageLinkedAccounts: () => void;
  /** Opens the hand-off channel in its chat app, `label` naming the app. */
  openChannel: (url: string, label: string) => void;
  /**
   * The web address offered beside Open, for an app that cannot tell whether
   * the chat app is installed and so opens its desktop app; null where Open
   * picks the desktop app or the web page itself.
   */
  channelInBrowser: (url: string) => string | null;
  /** The tile for staying in this app's own chat, and what choosing it says in the chat. */
  stay: { icon: ReactNode; name: string; message: string };
  /** Whether the person already said they stay here. */
  stayed: boolean;
  /** Says it in the chat, for the buddy to pick up. */
  onStay: () => void;
  /** A chat app's icon, drawn as the app draws it. */
  bridgeIcon: (bridgeType: string, size: number) => ReactNode;
  /** A chat app's name, as the app names it, for one with no setup tile (Mattermost). */
  platformLabel: (bridgeType: string) => string;
  /** Beside the heading: what a messaging app is, where the app explains it. */
  info: ReactNode;
  /** The command to invite the buddy into a chat on `bridge`, ready to copy. */
  inviteCommand: (bridge: B, agentName: string) => ReactNode;
  /**
   * Opens where an admin chooses which Microsoft Teams teams Switch is in;
   * null when the person may not, who is told to ask an admin instead.
   */
  manageTeams: ((bridge: B) => void) | null;
  /**
   * The app's step-by-step list for a chat app with no directory (Telegram),
   * from saying hello to the bot to talking to the buddy; null where the app
   * has none, which shows the plain link card instead.
   */
  checklist: (bridge: B, label: string, identities: LinkedIdentity[]) => ReactNode;
  /**
   * Whether the person is already talking to the buddy on the chat app: in a
   * group they invited it to (`groupBridge`), or in the hand-off channel
   * (`channelRoomId`). Then the cards fold into one line.
   */
  useTalking: (args: { groupBridge: B | null; linked: boolean; channelRoomId: string | null }) => {
    inGroup: boolean;
    inChannel: boolean;
  };
  /** What the buddy set up since the hand-off, where the app can list it; null for nothing. */
  createdSince: (since: string) => ReactNode;
  /**
   * Hears what the person does with the cards, and each card shown (`step`),
   * for an app that reports usage; `platform` is the app picked, if any.
   * Never anything they typed.
   */
  report?: (
    action: BuddySetupAction,
    step: BuddySetupStep['kind'],
    platform: BuddyPlatform | null
  ) => void;
};

/**
 * Either each step opens the app's own modal and closes back to the cards
 * (`modals`), or one dialog walks the person from connecting the app to their
 * channel, drawing the app's connect and link screens inside it (`dialog`).
 */
export type BuddySetupSteps<B extends RemoteBridge = RemoteBridge> =
  | {
      kind: 'modals';
      /** Opens the app's own way to connect `platform`, calling `onClosed` when the person is back. */
      connect: (platform: BuddyPlatform, onClosed: () => void) => void;
      /** Opens the app's own way to link an account on `bridge`. */
      linkAccount: (bridge: B) => void;
    }
  | {
      kind: 'dialog';
      /** The app's connect screen for `platform`, as dialog content. */
      renderConnect: (args: {
        platform: BuddyPlatform;
        onConnected: (bridgeId: string) => void;
        onClose: () => void;
        /** Holds the dialog open while a connect is under way. */
        setGuarded: (guarded: boolean) => void;
      }) => ReactNode;
      /** The app's link-an-account screen for `bridge`, without a frame of its own. */
      renderLinkAccount: (args: {
        bridge: B;
        onLinked: () => void;
        setGuarded: (guarded: boolean) => void;
      }) => ReactNode;
    };

/** What `BuddySetupServices.report` hears. */
export type BuddySetupAction =
  | 'shown'
  | 'platform_chosen'
  | 'stayed_in_switch'
  | 'connect_opened'
  | 'link_opened'
  | 'chat_created'
  | 'retry'
  | 'refused'
  | 'opened_app'
  | 'connect_another';

/**
 * The setup cards under the greeting in the buddy's Welcome chat: pick a chat
 * app, connect it, link your account, then continue with the buddy there — in
 * a private channel made for them on Slack or Discord, their chat with the
 * Switch app on Teams, by their own invite elsewhere. Or stay in this app's
 * chat, which says so in the chat for the buddy to pick up.
 */
export function BuddySetupCards<B extends RemoteBridge>({
  services,
  agentId,
  agentName,
  openOnBridgeId,
}: {
  services: BuddySetupServices<B>;
  agentId: string;
  agentName: string;
  /**
   * A connection the person just linked their account on elsewhere and came
   * back from: in `dialog` mode the walk-through opens on it once the link
   * shows, as it would have had they linked in place. Null for none.
   */
  openOnBridgeId: string | null;
}) {
  const queryClient = useQueryClient();
  const [picked, setPicked] = useState<BuddyPlatform | null>(null);
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  // A refusal from creating the hand-off answers for that connection, as a resume's would.
  const [createRefusal, setCreateRefusal] = useState<{
    bridgeId: string;
    refusal: BuddyRefusal;
  } | null>(null);
  const [notConnected, setNotConnected] = useState<BuddyPlatform | null>(null);
  const [chosenBridgeId, setChosenBridgeId] = useState<string | null>(null);
  // The app the walk-through dialog is open on, in `dialog` mode.
  const [walking, setWalking] = useState<BuddyPlatform | null>(null);
  const [walkGuarded, setWalkGuarded] = useState(false);
  // Between a connect finishing and the re-read that moves the dialog on.
  const [advancing, setAdvancing] = useState(false);

  const bridgesQuery = services.useBridges();
  const platforms = buddyPlatforms(services.useServerPlatforms(), bridgesQuery.data);
  const ids = services.useIdentities();

  const resumeBridges = buddyResumeBridges(bridgesQuery.data, ids.identities);
  const accountIds = (bridgeId: string) =>
    (ids.identities ?? [])
      .filter((identity) => identity.bridgeId === bridgeId)
      .map((identity) => identity.externalUserId);
  const resumeQueries = useQueries({
    queries: resumeBridges.map((bridge) => ({
      // Keyed by the linked accounts too, so linking or unlinking one reads it again.
      queryKey: [
        'buddy-handoff',
        buddyHandoffRequestId(agentId, bridge.id),
        ...accountIds(bridge.id),
      ],
      queryFn: () => services.resume(bridge, accountIds(bridge.id)),
      retry: false,
      staleTime: Infinity,
    })),
  });
  const resumes: Record<string, BuddyResume> = {};
  resumeBridges.forEach((bridge, index) => {
    const query = resumeQueries[index];
    if (query?.isError) resumes[bridge.id] = services.refusalOf(query.error) ?? 'failed';
    else if (query?.isSuccess) resumes[bridge.id] = query.data;
  });
  if (createRefusal && resumes[createRefusal.bridgeId] === null)
    resumes[createRefusal.bridgeId] = createRefusal.refusal;
  // With nothing picked, open on the app a hand-off was already made in, once every app has answered.
  const handedOff = buddyHandedOffPlatform(resumeBridges, resumes);
  const waiting = picked === null && handedOff === undefined;
  const platform = waiting
    ? null
    : buddyPlatform(picked ?? handedOff ?? null, bridgesQuery.data, services.canConnect, platforms);
  const label = platform ? PLATFORM_NAMES[platform] : '';
  const words = handoffWords(buddyHandoffSpace(platform ?? ''), label);
  const failed = bridgesQuery.isError || ids.error != null;
  // A hand-off that failed again as it was resumed says why: on Teams, say,
  // that Switch is in no team the person is in.
  const resumeFailure = resumeQueries.find(
    (query, index) =>
      resumeBridges[index]?.type === platform &&
      query.isError &&
      services.refusalOf(query.error) === null
  );
  const unknownReason = resumeFailure
    ? services.failureText(resumeFailure.error, 'Switch did not answer.')
    : 'Switch did not answer.';
  const step: BuddySetupStep<B> =
    waiting && !failed
      ? { kind: 'resuming' }
      : buddySetupStep({
          platform,
          bridges: bridgesQuery.data,
          identities: ids.identities,
          resumes,
          chosenBridgeId,
          failed,
          canConnect: services.canConnect,
        });
  // Null until the connections are read: an unread list is never "nothing connected".
  const tiles = bridgesQuery.data
    ? buddyTiles(bridgesQuery.data, services.canConnect, platforms)
    : null;
  // Every connected one of the app is a choice, linked or not; the cards follow the one chosen.
  const connectedBridges = (bridgesQuery.data ?? []).filter(
    (bridge) => bridge.type === platform && bridge.status === 'active'
  );
  const told = (action: BuddySetupAction) => services.report?.(action, step.kind, platform);
  const manageTeams = services.manageTeams;
  const shown = useRef<string | null>(null);
  useEffect(() => {
    const card = `${step.kind}:${platform ?? ''}`;
    if (services.stayed || shown.current === card) return;
    shown.current = card;
    services.report?.('shown', step.kind, platform);
  }, [step.kind, platform, services]);
  const retry = () => {
    told('retry');
    setCreateRefusal(null);
    void bridgesQuery.refetch();
    ids.refresh();
    for (const query of resumeQueries) if (query.isError) void query.refetch();
  };

  // Set up and talking to the buddy there: the cards fold into one line, and
  // open again for connecting another app.
  // A guide step (Teams with no default team, say) is an invite the person
  // sends, the same way, so it folds too.
  const checklistBridge = step.kind === 'checklist' || step.kind === 'guide' ? step.bridge : null;
  const [connectAnother, setConnectAnother] = useState(false);
  const doneRoomId = step.kind === 'done' ? step.chat.roomId : null;
  const talking = services.useTalking({
    groupBridge: checklistBridge,
    linked: (ids.identities ?? []).some((identity) => identity.bridgeId === checklistBridge?.id),
    channelRoomId: doneRoomId,
  });
  // Someone who may not connect an app can only move to another one already connected.
  const anotherConnected = tiles !== null && tiles.connected.some((app) => app !== platform);
  const settled =
    !connectAnother &&
    ((checklistBridge !== null && talking.inGroup) || (doneRoomId !== null && talking.inChannel));
  const roomQuery = useQuery({
    queryKey: ['buddy-handoff-room', services.scope, doneRoomId],
    queryFn: () => services.roomChannel(doneRoomId as string),
    enabled: doneRoomId !== null,
  });
  const channelUrl = roomQuery.data?.channelUrl ?? null;

  const create = async (bridge: B, requestId: string) => {
    setCreating(true);
    setCreateError(null);
    try {
      await services.handOff(bridge, requestId);
      told('chat_created');
      setCreateRefusal(null);
      await queryClient.invalidateQueries({
        queryKey: ['buddy-handoff', buddyHandoffRequestId(agentId, bridge.id)],
      });
    } catch (cause) {
      const refusal = services.refusalOf(cause);
      if (refusal) {
        told('refused');
        setCreateRefusal({ bridgeId: bridge.id, refusal });
      } else setCreateError(services.failureText(cause, 'Switch did not answer.'));
    } finally {
      setCreating(false);
    }
  };

  const walk = (app: BuddyPlatform) => setWalking(app);
  const openedOn = useRef<string | null>(null);
  useEffect(() => {
    if (openOnBridgeId === null || openedOn.current === openOnBridgeId) return;
    if (services.steps.kind !== 'dialog') return;
    const bridge = bridgesQuery.data?.find((each) => each.id === openOnBridgeId);
    if (!bridge || !platforms.includes(bridge.type as BuddyPlatform)) return;
    if (!ids.identities?.some((identity) => identity.bridgeId === bridge.id)) return;
    openedOn.current = openOnBridgeId;
    const app = bridge.type as BuddyPlatform;
    setPicked(app);
    setChosenBridgeId(bridge.id);
    setWalking(app);
  }, [openOnBridgeId, services.steps.kind, bridgesQuery.data, ids.identities, platforms]);
  const openLink = (bridge: B) => {
    if (services.steps.kind === 'dialog') walk(bridge.type as BuddyPlatform);
    else services.steps.linkAccount(bridge);
  };
  const closeWalk = () => {
    setWalking(null);
    setWalkGuarded(false);
    ids.refresh();
    void bridgesQuery.refetch();
  };
  const connected = async (bridgeId: string) => {
    setChosenBridgeId(bridgeId);
    setAdvancing(true);
    ids.refresh();
    try {
      await bridgesQuery.refetch();
    } finally {
      setAdvancing(false);
    }
  };

  // First in each of the layouts below, so it stays mounted as they change.
  const walkThrough =
    services.steps.kind === 'dialog' && walking !== null && walking === platform ? (
      <Dialog
        open
        onOpenChange={(next, details) => {
          if (next || details.reason === 'outside-press') return;
          if (walkGuarded && details.reason === 'escape-key') return;
          closeWalk();
        }}
      >
        <DialogContent>
          <WalkThroughStep
            steps={services.steps}
            step={advancing ? { kind: 'resuming' } : step}
            label={label}
            words={words}
            agentName={agentName}
            services={services}
            connectedBridges={connectedBridges}
            creating={creating}
            createError={createError}
            channel={{
              name: roomQuery.data?.channelName ?? null,
              url: channelUrl,
              pending: roomQuery.isPending,
            }}
            onChooseBridge={setChosenBridgeId}
            onConnected={(bridgeId) => void connected(bridgeId)}
            onLinked={() => ids.refresh()}
            onCreate={(bridge) => void create(bridge, buddyHandoffRequestId(agentId, bridge.id))}
            onOpenChannel={(url) => {
              told('opened_app');
              services.openChannel(url, label);
            }}
            onOpenChannelInBrowser={() => told('opened_app')}
            onRetry={retry}
            unknownReason={unknownReason}
            setGuarded={setWalkGuarded}
            onClose={closeWalk}
          />
        </DialogContent>
      </Dialog>
    ) : null;

  if (services.stayed) return null;

  const pressed = (app: BuddyPlatform) =>
    platform === app && (picked !== null || (step.kind !== 'loading' && step.kind !== 'unknown'));

  // Before anything is picked, the picker waits for the reads, so a channel
  // already made never shows it on the way.
  if (picked === null && !connectAnother && (step.kind === 'loading' || step.kind === 'resuming'))
    return (
      <div className="mt-4 flex flex-col gap-3" data-testid="buddy-setup-cards">
        {walkThrough}
        <StatusRow>
          <Spinner size="sm" />
          {step.kind === 'resuming' ? 'Finishing setup…' : 'Checking your messaging apps…'}
        </StatusRow>
      </div>
    );

  // The channel made, or talking to the buddy there: the picker and cards
  // fold into one line, and open again for connecting another app.
  if (settled || (doneRoomId !== null && !connectAnother))
    return (
      <div className="mt-4 flex flex-col gap-3" data-testid="buddy-setup-cards">
        {walkThrough}
        <StatusRow>
          <CheckCircle2 className="size-4 shrink-0 text-foreground-success" />
          {settled ? (
            <span className="min-w-0 flex-1">
              <span className="font-semibold">{label} is set up.</span> You’re talking to{' '}
              {agentName} there.
            </span>
          ) : (
            <span className="min-w-0 flex-1 truncate text-foreground-success">
              {roomQuery.data?.channelName ?? words.unnamed} ready
            </span>
          )}
          {doneRoomId && channelUrl ? (
            <OpenChannel
              size="sm"
              label={label}
              browserUrl={services.channelInBrowser(channelUrl)}
              onOpen={() => {
                told('opened_app');
                services.openChannel(channelUrl, label);
              }}
              onOpenInBrowser={() => told('opened_app')}
            />
          ) : doneRoomId && !settled ? (
            <span className="text-foreground-muted">
              {roomQuery.isPending ? words.lookingUp : words.noLink}
            </span>
          ) : null}
          {(services.canConnect || anotherConnected) && (
            <Button
              size="sm"
              variant="outline"
              onClick={() => {
                told('connect_another');
                setConnectAnother(true);
                setPicked(null);
              }}
            >
              {services.canConnect ? 'Connect another app' : 'Use another app'}
            </Button>
          )}
        </StatusRow>
        {doneRoomId && !settled && (
          <div className="self-start rounded-full border bg-background-1 px-3 py-1 text-sm text-foreground-muted">
            💡 <span className="font-semibold text-foreground">{words.tipLead}</span> —{' '}
            {words.tip(agentName)}
          </div>
        )}
        {doneRoomId && roomQuery.data?.createdAt && services.createdSince(roomQuery.data.createdAt)}
      </div>
    );

  const tile = (app: BuddyPlatform) => (
    <button
      key={app}
      type="button"
      aria-pressed={pressed(app)}
      onClick={() => {
        services.report?.('platform_chosen', step.kind, app);
        setPicked(app);
      }}
      className={cn(
        TILE_CLASS,
        pressed(app) && 'border-foreground/40 shadow-sm ring-1 ring-foreground/20'
      )}
    >
      {services.bridgeIcon(app, 28)}
      <TileText name={TILES[app].name} subtitle={TILES[app].subtitle} />
    </button>
  );
  // The apps connected come first, beside staying here; the rest follow on a
  // row of their own, or make the first row when none is connected yet.
  const firstRow =
    tiles === null ? [] : tiles.connected.length > 0 ? tiles.connected : tiles.toConnect;
  const secondRow = tiles !== null && tiles.connected.length > 0 ? tiles.toConnect : [];
  const tilesNote =
    tiles === null
      ? null
      : nothingOnTiles(tiles, platforms, services.canConnect, agentName, services.platformLabel);

  return (
    <div className="@container mt-4 flex flex-col gap-3" data-testid="buddy-setup-cards">
      {walkThrough}
      <div className="flex items-center gap-2 font-semibold">
        Where does your team chat?
        {services.info}
      </div>
      {(tiles !== null || bridgesQuery.isError) && (
        <div className={TILE_GRID_CLASS}>
          {firstRow.map(tile)}
          <button
            type="button"
            onClick={() => {
              told('stayed_in_switch');
              services.onStay();
            }}
            className={TILE_CLASS}
          >
            {services.stay.icon}
            <TileText
              name={services.stay.name}
              subtitle={services.canConnect ? 'Connect an app later' : 'Use an app later'}
            />
          </button>
        </div>
      )}
      {secondRow.length > 0 && (
        <>
          <div className="text-sm text-foreground-muted">Or connect another app</div>
          <div className={TILE_GRID_CLASS}>{secondRow.map(tile)}</div>
        </>
      )}
      {tilesNote && <p className="text-sm text-foreground-muted">{tilesNote}</p>}

      {step.kind === 'loading' && (
        <StatusRow>
          <Spinner size="sm" />
          Checking {label || 'your messaging apps'}…
        </StatusRow>
      )}

      {step.kind === 'unknown' && (
        <StatusRow className="border-border-destructive text-foreground-destructive">
          <div className="min-w-0 flex-1">
            <div className="font-semibold">Couldn’t check {label || 'your messaging apps'}</div>
            <div>{unknownReason}</div>
          </div>
          <Button size="sm" variant="outline" onClick={retry}>
            Retry
          </Button>
        </StatusRow>
      )}

      {step.kind === 'refused' && (
        <PlatformCard
          icon={services.bridgeIcon(step.bridge.type, 20)}
          title={
            step.refusal.code === 'ACCOUNTS_AMBIGUOUS'
              ? `More than one ${label} account is linked`
              : step.refusal.code === 'CHAT_IN_USE'
                ? `Your ${label} chat with the Switch app is already a room`
                : `Your linked ${label} account changed`
          }
          description={
            step.refusal.code === 'ACCOUNTS_AMBIGUOUS'
              ? `Unlink the ${label} account you no longer use, then retry.`
              : step.refusal.code === 'CHAT_IN_USE'
                ? 'Continue there as it says, then retry.'
                : words.restart
          }
          error={step.refusal.message}
          footer={
            <div className="flex flex-wrap items-center gap-3">
              {step.refusal.code === 'CHAT_IN_USE' ? (
                <Button variant="outline" onClick={retry}>
                  Retry
                </Button>
              ) : step.refusal.code === 'ACCOUNTS_AMBIGUOUS' ? (
                <>
                  <Button onClick={services.manageLinkedAccounts}>Manage linked accounts</Button>
                  <Button variant="outline" onClick={retry}>
                    Retry
                  </Button>
                </>
              ) : (
                <RestartButton
                  making={words.making}
                  creating={creating}
                  accountIds={accountIds(step.bridge.id)}
                  onRestart={(accountId) =>
                    void create(
                      step.bridge,
                      buddyRestartedHandoffRequestId(agentId, step.bridge.id, accountId)
                    )
                  }
                />
              )}
              {createError && (
                <span className="text-sm text-foreground-destructive">{createError}</span>
              )}
            </div>
          }
        />
      )}

      {step.kind === 'connect' && (
        <PlatformCard
          icon={services.bridgeIcon(step.platform, 20)}
          title={`Connect ${label}`}
          description={`Add ${label} to your Switch workspace.`}
          footer={
            <div className="flex flex-wrap items-center gap-3">
              <Button
                onClick={() => {
                  told('connect_opened');
                  setNotConnected(null);
                  if (services.steps.kind === 'dialog') {
                    walk(step.platform);
                    return;
                  }
                  services.steps.connect(step.platform, () => {
                    ids.refresh();
                    // Said only once the re-read is in, so a connection just made never flashes it.
                    void bridgesQuery.refetch().then(() => setNotConnected(step.platform));
                  });
                }}
              >
                Connect {label}
              </Button>
              {notConnected === step.platform && (
                <span className="text-sm text-foreground-muted">
                  {label} isn’t connected yet. Try again when you’re ready.
                </span>
              )}
            </div>
          }
        />
      )}

      {step.kind === 'link' && (
        <>
          <div className="flex items-center gap-2 text-sm text-foreground-success">
            <CheckCircle2 className="size-4" />
            {label} connected
          </div>
          <PlatformCard
            icon={services.bridgeIcon(step.bridge.type, 20)}
            title={`Link your ${label} account`}
            description={linkDescription(
              step.bridge.type,
              label,
              'I recognise you',
              step.bridge.displayName
            )}
            footer={
              <div className="flex flex-col items-start gap-3">
                <BridgeChoice
                  platform={step.bridge.type}
                  bridges={connectedBridges}
                  chosenId={step.bridge.id}
                  disabled={false}
                  onChoose={setChosenBridgeId}
                />
                <div className="flex flex-wrap items-center gap-3">
                  <Button
                    onClick={() => {
                      told('link_opened');
                      openLink(step.bridge);
                    }}
                  >
                    Link account
                  </Button>
                </div>
              </div>
            }
          />
        </>
      )}

      {step.kind === 'checklist' && (
        <div className="flex flex-col gap-3">
          {connectedBridges.length > 1 && (
            <BridgeChoice
              platform={step.bridge.type}
              bridges={connectedBridges}
              chosenId={step.bridge.id}
              disabled={false}
              onChoose={setChosenBridgeId}
            />
          )}
          {services.checklist(step.bridge, label, ids.identities ?? []) ?? (
            <PlatformCard
              icon={services.bridgeIcon(step.bridge.type, 20)}
              title={`Link your ${label} account`}
              description={`So I recognise you in ${step.bridge.displayName}.`}
              footer={
                <Button
                  onClick={() => {
                    told('link_opened');
                    openLink(step.bridge);
                  }}
                >
                  Link account
                </Button>
              }
            />
          )}
        </div>
      )}

      {step.kind === 'create' && (
        <>
          <div className="flex items-center gap-2 rounded-lg bg-background-success px-3 py-2 text-sm text-foreground-success">
            <CheckCircle2 className="size-4 shrink-0" />
            <span className="min-w-0 flex-1">
              <span className="font-semibold">{label} ready</span> — {label} connected · account
              linked
            </span>
            {services.bridgeIcon(step.bridge.type, 16)}
          </div>
          <PlatformCard
            icon={services.bridgeIcon(step.bridge.type, 20)}
            title={words.title}
            description={words.offer}
            error={createError}
            footer={
              <div className="flex flex-col items-start gap-3">
                <BridgeChoice
                  platform={step.bridge.type}
                  bridges={connectedBridges}
                  chosenId={step.bridge.id}
                  disabled={creating}
                  onChoose={setChosenBridgeId}
                />
                <Button
                  disabled={creating}
                  onClick={() =>
                    void create(step.bridge, buddyHandoffRequestId(agentId, step.bridge.id))
                  }
                >
                  {creating ? (
                    <>
                      <Spinner size="sm" />
                      {words.making}
                    </>
                  ) : createError ? (
                    'Try again'
                  ) : (
                    <>
                      {words.make}
                      <ArrowRight />
                    </>
                  )}
                </Button>
              </div>
            }
          />
        </>
      )}

      {step.kind === 'guide' && (
        <>
          <div className="flex items-center gap-2 rounded-lg bg-background-success px-3 py-2 text-sm text-foreground-success">
            <CheckCircle2 className="size-4 shrink-0" />
            <span className="min-w-0 flex-1">
              <span className="font-semibold">{label} ready</span>
            </span>
            {services.bridgeIcon(step.bridge.type, 16)}
          </div>
          <PlatformCard
            icon={services.bridgeIcon(step.bridge.type, 20)}
            title={`Continue in ${label}`}
            description={guideDescription(step.bridge.type, label, agentName)}
            footer={
              <div className="flex flex-col items-start gap-3">
                <BridgeChoice
                  platform={step.bridge.type}
                  bridges={connectedBridges}
                  chosenId={step.bridge.id}
                  disabled={false}
                  onChoose={setChosenBridgeId}
                />
                <TeamPlacementNotice
                  bridge={step.bridge}
                  manage={manageTeams === null ? null : () => manageTeams(step.bridge)}
                />
                {services.inviteCommand(step.bridge, agentName)}
              </div>
            }
          />
        </>
      )}

      {step.kind === 'resuming' && (
        <StatusRow>
          <Spinner size="sm" />
          Finishing setup…
        </StatusRow>
      )}

      {doneRoomId && (
        <>
          <StatusRow>
            <CheckCircle2 className="size-4 shrink-0 text-foreground-success" />
            <span className="min-w-0 flex-1 truncate text-foreground-success">
              {roomQuery.data?.channelName ?? words.unnamed} ready
            </span>
            {channelUrl ? (
              <OpenChannel
                size="sm"
                label={label}
                browserUrl={services.channelInBrowser(channelUrl)}
                onOpen={() => {
                  told('opened_app');
                  services.openChannel(channelUrl, label);
                }}
                onOpenInBrowser={() => told('opened_app')}
              />
            ) : (
              <span className="text-foreground-muted">
                {roomQuery.isPending ? words.lookingUp : words.noLink}
              </span>
            )}
          </StatusRow>
          <div className="self-start rounded-full border bg-background-1 px-3 py-1 text-sm text-foreground-muted">
            💡 <span className="font-semibold text-foreground">{words.tipLead}</span> —{' '}
            {words.tip('buddy')}
          </div>
          {roomQuery.data?.createdAt && services.createdSince(roomQuery.data.createdAt)}
        </>
      )}
    </div>
  );
}

/** Starts a new hand-off for the one account linked now; with none or several there is no one to start it for. */
function RestartButton({
  making,
  creating,
  accountIds,
  onRestart,
}: {
  making: string;
  creating: boolean;
  accountIds: string[];
  onRestart: (accountId: string) => void;
}) {
  const only = accountIds.length === 1 ? accountIds[0] : undefined;
  if (only === undefined) return null;
  return (
    <Button disabled={creating} onClick={() => onRestart(only)}>
      {creating ? (
        <>
          <Spinner size="sm" />
          {making}
        </>
      ) : (
        <>
          Start again with your new account
          <ArrowRight />
        </>
      )}
    </Button>
  );
}

const PLATFORM_NAMES: Record<BuddyPlatform, string> = {
  slack: 'Slack',
  teams: 'Microsoft Teams',
  discord: 'Discord',
  telegram: 'Telegram',
  google_chat: 'Google Chat',
};

/**
 * How the cards speak of what the hand-off opens in the app called `label`: a
 * private channel, or (Teams) the person's chat with the Switch app.
 */
type HandoffWords = {
  title: string;
  offer: string;
  /** The same offer, after saying the app is connected and the account linked. */
  offerLinked: string;
  making: string;
  make: string;
  /** Its name until the app gives one. */
  unnamed: string;
  /** The walk-through's title once it is made, when it has no name. */
  ready: string;
  lookingUp: string;
  noLink: string;
  tipLead: string;
  tip: (who: string) => string;
  /** The walk-through's line once it is made. */
  readyNote: (who: string) => string;
  restart: string;
};

/**
 * What the link step says it is for. Google Chat lets an app write only to
 * someone who has opened a chat with it, and finds only people it has seen, so
 * there the direct chat comes first.
 */
function linkDescription(platform: string, label: string, who: string, where: string): string {
  const why = `So ${who} in ${where}.`;
  if (platform === 'google_chat')
    return `${why} First open a direct chat with the Switch app in ${label} (New chat, then find the app by its name) and send it any message, so Switch can find you and confirm the link there.`;
  return why;
}

/**
 * What the invite step says to do. On Teams a group chat, and a channel Switch
 * does not read in full, hands Switch only messages that mention its app, so
 * the command and the note after it both mention the app. On Google Chat
 * Switch opens no chat, so the person's direct chat with the Switch app is
 * where the buddy is brought in; a space hands over only what mentions the app.
 */
function guideDescription(platform: string, label: string, agentName: string): string {
  if (platform === 'google_chat')
    return `Send this in your direct chat with the Switch app in ${label}. Then mention ${agentName} there with a short note on what you work on. To use a space instead, add the Switch app to it (Add apps) and mention the Switch app in every message there, this one included: in a space, ${label} hands Switch only messages that mention it.`;
  if (platform === 'teams')
    return `Add the Switch app to a ${label} chat or channel, then send this there with the Switch app @mentioned first (in a group chat, ${label} hands Switch only messages that mention it). Then mention the Switch app and ${agentName} together, with a short note on what you work on.`;
  return `Add the Switch app to a ${label} chat or channel and send this there. Then mention ${agentName} with a short note on what you work on.`;
}

function handoffWords(space: BuddyHandoffSpace, label: string): HandoffWords {
  if (space === 'chat')
    return {
      title: `Continue in a ${label} chat`,
      offer: `I’ll open a chat with you in ${label}, through the Switch app, and continue there.`,
      offerLinked: `${label} is connected and your account is linked. I’ll open a chat with you there, through the Switch app, and continue there.`,
      making: 'Opening chat…',
      make: 'Open chat and continue',
      unnamed: `${label} chat`,
      ready: `Your ${label} chat`,
      lookingUp: `Looking up the ${label} chat…`,
      noLink: `Couldn’t get a link to the ${label} chat. Find it with the Switch app in your ${label} chats.`,
      tipLead: 'Chat with the Switch app',
      tip: (who) => `only you and ${who} are in it. Just reply, no @ needed.`,
      readyNote: (who) =>
        `It’s your chat with the Switch app, where only you and ${who} are. Just reply there, no @ needed.`,
      restart: `Your first chat was opened for the account linked before. I can start again in a chat with the account linked now.`,
    };
  return {
    title: `Continue in a private ${label} channel`,
    offer: 'I’ll create a private channel just for us and continue there.',
    offerLinked: `${label} is connected and your account is linked. I’ll create a private channel just for us and continue there.`,
    making: 'Creating channel…',
    make: 'Create channel and continue',
    unnamed: `Private ${label} channel`,
    ready: `Your private ${label} channel`,
    lookingUp: `Looking up the ${label} channel…`,
    noLink: `Couldn’t get a link to the ${label} channel. Find it in ${label}.`,
    tipLead: 'Private channel',
    tip: (who) => `only you and ${who} can see it. Just reply, no @ needed.`,
    readyNote: (who) => `Only you and ${who} can see it. Just reply there, no @ needed.`,
    restart: `Your first channel was made for the account linked before. I can start again in a new channel with the account linked now.`,
  };
}

/**
 * What the tiles leave unsaid when none of them is an app connected and
 * working: for someone who may not connect one, why, and who can change it;
 * for anyone, that an app with no tile (Mattermost) is connected all the
 * same. Null when there is nothing to add, as for an admin with nothing
 * connected, whose tiles are every app to connect.
 */
function nothingOnTiles(
  tiles: BuddyTiles,
  platforms: readonly BuddyPlatform[],
  canConnect: boolean,
  agentName: string,
  platformLabel: (bridgeType: string) => string
): string | null {
  if (tiles.connected.length > 0) return null;
  if (!canConnect && tiles.inactive.length > 0) {
    const names = wordList(
      tiles.inactive.map((app) => PLATFORM_NAMES[app]),
      'and'
    );
    return tiles.inactive.length === 1
      ? `${names} is connected to this workspace but isn’t working right now. Ask a workspace admin to check it.`
      : `${names} are connected to this workspace but aren’t working right now. Ask a workspace admin to check them.`;
  }
  if (tiles.outsideSetup.length > 0) {
    const names = wordList(tiles.outsideSetup.map(platformLabel), 'and');
    const covered = wordList(
      platforms.map((app) => PLATFORM_NAMES[app]),
      'and'
    );
    const connected = `${names} ${tiles.outsideSetup.length === 1 ? 'is' : 'are'} connected to this workspace, but ${agentName}’s setup here covers ${covered}.`;
    return canConnect ? connected : `${connected} Ask a workspace admin to connect one of those.`;
  }
  return canConnect
    ? null
    : 'No messaging app is connected to this workspace yet. Ask a workspace admin to connect one.';
}

const TILE_CLASS =
  'flex flex-col items-start gap-3 rounded-lg border bg-background p-3 text-left transition-colors hover:bg-background-1 focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none';

const TILE_GRID_CLASS = 'grid grid-cols-2 gap-3 @md:grid-cols-3 @2xl:grid-cols-5';

const TILES: Record<BuddyPlatform, { name: string; subtitle: string }> = {
  slack: { name: 'Slack', subtitle: 'Channels & DMs' },
  teams: { name: 'Microsoft Teams', subtitle: 'Teams & chats' },
  discord: { name: 'Discord', subtitle: 'Servers & channels' },
  telegram: { name: 'Telegram', subtitle: 'Groups & chats' },
  google_chat: { name: 'Google Chat', subtitle: 'Spaces & direct chats' },
};

/** Which of the app's connections, when there is more than one to choose from. */
function BridgeChoice({
  platform,
  bridges,
  chosenId,
  disabled,
  onChoose,
}: {
  platform: string;
  bridges: RemoteBridge[];
  chosenId: string;
  disabled: boolean;
  onChoose: (bridgeId: string) => void;
}) {
  if (bridges.length < 2) return null;
  const label = PLATFORM_NAMES[platform as BuddyPlatform];
  const unit = platform === 'discord' ? 'server' : 'workspace';
  return (
    <div
      role="group"
      aria-label={`${label} ${unit}`}
      className="flex flex-wrap items-center gap-2 text-sm"
    >
      <span className="text-foreground-muted">Which {unit}?</span>
      {bridges.map((bridge) => (
        <Button
          key={bridge.id}
          size="sm"
          variant={bridge.id === chosenId ? 'default' : 'outline'}
          aria-pressed={bridge.id === chosenId}
          disabled={disabled}
          onClick={() => onChoose(bridge.id)}
        >
          {bridge.displayName}
        </Button>
      ))}
    </div>
  );
}

function TileText({ name, subtitle }: { name: string; subtitle: string }) {
  return (
    <div>
      <div className="font-semibold">{name}</div>
      <div className="text-sm text-foreground-muted">{subtitle}</div>
    </div>
  );
}

function StatusRow({ className, children }: { className?: string; children: ReactNode }) {
  return (
    <div
      className={cn(
        'flex items-center gap-2 rounded-lg border bg-background px-3 py-2 text-sm',
        className
      )}
    >
      {children}
    </div>
  );
}

/** Open, and the web address beside it when Open launches a desktop app that may be missing. */
function OpenChannel({
  size,
  className,
  label,
  browserUrl,
  onOpen,
  onOpenInBrowser,
}: {
  size: 'sm' | 'default';
  className?: string;
  label: string;
  browserUrl: string | null;
  onOpen: () => void;
  onOpenInBrowser: () => void;
}) {
  return (
    <span className={cn('flex shrink-0 items-center gap-2', className)}>
      <Button size={size} onClick={onOpen}>
        Open {label}
        <ArrowRight />
      </Button>
      {browserUrl && (
        <a
          href={browserUrl}
          target="_blank"
          rel="noopener noreferrer"
          onClick={onOpenInBrowser}
          className="text-xs text-foreground-muted underline underline-offset-2 hover:text-foreground"
        >
          or open in browser
        </a>
      )}
    </span>
  );
}

/**
 * Why Switch cannot make channels on a Teams connection yet (it is in no
 * team), with the way to fix it for an admin and who to ask for anyone else.
 * Nothing while there is nothing to say.
 */
function TeamPlacementNotice({
  bridge,
  manage,
}: {
  bridge: RemoteBridge;
  manage: (() => void) | null;
}) {
  if (!bridge.teamPlacementSupported || bridge.channelCreationBlocker === null) return null;
  return (
    <Alert variant="info">
      <AlertDescription className="text-foreground">
        <p>{bridge.channelCreationBlocker}</p>
        {manage === null && <p>Ask a workspace admin to add Switch to a team.</p>}
      </AlertDescription>
      {manage !== null && (
        <AlertAction>
          <Button size="sm" variant="outline" onClick={manage}>
            Manage Microsoft Teams…
          </Button>
        </AlertAction>
      )}
    </Alert>
  );
}

function PlatformCard({
  icon,
  title,
  description,
  error,
  footer,
}: {
  icon: ReactNode;
  title: string;
  description: string;
  error?: string | null;
  footer: ReactNode;
}) {
  return (
    <div className="overflow-hidden rounded-xl border bg-background">
      <div className="flex items-start gap-3 p-4">
        <div className="flex size-10 shrink-0 items-center justify-center rounded-lg border">
          {icon}
        </div>
        <div className="min-w-0">
          <div className="font-semibold">{title}</div>
          <div className="text-sm text-foreground-muted">{description}</div>
          {error && <div className="mt-1 text-sm text-foreground-destructive">{error}</div>}
        </div>
      </div>
      <div className="border-t bg-background-1 px-4 py-3">{footer}</div>
    </div>
  );
}

/**
 * The walk-through dialog's screen for where setup is: the app's own connect
 * and link screens, then the channel, each replacing the last in place so the
 * person never lands back on the cards between steps.
 */
function WalkThroughStep<B extends RemoteBridge>({
  steps,
  step,
  label,
  words,
  agentName,
  services,
  connectedBridges,
  creating,
  createError,
  channel,
  onChooseBridge,
  onConnected,
  onLinked,
  onCreate,
  onOpenChannel,
  onOpenChannelInBrowser,
  onRetry,
  unknownReason,
  setGuarded,
  onClose,
}: {
  steps: Extract<BuddySetupSteps<B>, { kind: 'dialog' }>;
  step: BuddySetupStep<B>;
  label: string;
  words: HandoffWords;
  agentName: string;
  services: BuddySetupServices<B>;
  connectedBridges: B[];
  creating: boolean;
  createError: string | null;
  channel: { name: string | null; url: string | null; pending: boolean };
  onChooseBridge: (bridgeId: string) => void;
  onConnected: (bridgeId: string) => void;
  onLinked: () => void;
  onCreate: (bridge: B) => void;
  onOpenChannel: (url: string) => void;
  onOpenChannelInBrowser: () => void;
  onRetry: () => void;
  unknownReason: string;
  setGuarded: (guarded: boolean) => void;
  onClose: () => void;
}) {
  const manageTeams = services.manageTeams;
  switch (step.kind) {
    case 'connect':
      return steps.renderConnect({
        platform: step.platform,
        onConnected,
        onClose,
        setGuarded,
      });
    case 'link':
      return (
        <WalkThroughFrame
          title={`Link your ${label} account`}
          description={linkDescription(
            step.bridge.type,
            label,
            `${agentName} recognises you`,
            step.bridge.displayName
          )}
          closeLabel="Not now"
          onClose={onClose}
        >
          <BridgeChoice
            platform={step.bridge.type}
            bridges={connectedBridges}
            chosenId={step.bridge.id}
            disabled={false}
            onChoose={onChooseBridge}
          />
          {steps.renderLinkAccount({ bridge: step.bridge, onLinked, setGuarded })}
        </WalkThroughFrame>
      );
    case 'checklist':
      return (
        <WalkThroughFrame
          title={`Link your ${label} account`}
          description={`So ${agentName} recognises you in ${step.bridge.displayName}.`}
          closeLabel="Done"
          onClose={onClose}
        >
          {services.checklist(step.bridge, label, []) ??
            steps.renderLinkAccount({ bridge: step.bridge, onLinked, setGuarded })}
        </WalkThroughFrame>
      );
    case 'create':
      return (
        <WalkThroughFrame
          title={words.title}
          description={words.offerLinked}
          closeLabel="Not now"
          onClose={onClose}
        >
          <BridgeChoice
            platform={step.bridge.type}
            bridges={connectedBridges}
            chosenId={step.bridge.id}
            disabled={creating}
            onChoose={onChooseBridge}
          />
          {createError && <p className="text-sm text-foreground-destructive">{createError}</p>}
          <Button className="self-start" disabled={creating} onClick={() => onCreate(step.bridge)}>
            {creating ? (
              <>
                <Spinner size="sm" />
                {words.making}
              </>
            ) : createError ? (
              'Try again'
            ) : (
              <>
                {words.make}
                <ArrowRight />
              </>
            )}
          </Button>
        </WalkThroughFrame>
      );
    case 'guide':
      return (
        <WalkThroughFrame
          title={`Continue in ${label}`}
          description={guideDescription(step.bridge.type, label, agentName)}
          closeLabel="Done"
          onClose={onClose}
        >
          <BridgeChoice
            platform={step.bridge.type}
            bridges={connectedBridges}
            chosenId={step.bridge.id}
            disabled={false}
            onChoose={onChooseBridge}
          />
          <TeamPlacementNotice
            bridge={step.bridge}
            manage={
              manageTeams === null
                ? null
                : () => {
                    // One dialog at a time: the app's own opens once this one is gone.
                    onClose();
                    manageTeams(step.bridge);
                  }
            }
          />
          {services.inviteCommand(step.bridge, agentName)}
        </WalkThroughFrame>
      );
    case 'done':
      return (
        <WalkThroughFrame
          title={`${channel.name ?? words.ready} is ready`}
          description={words.readyNote(agentName)}
          closeLabel="Close"
          onClose={onClose}
        >
          {channel.url ? (
            <OpenChannel
              size="default"
              className="self-start"
              label={label}
              browserUrl={services.channelInBrowser(channel.url)}
              onOpen={() => onOpenChannel(channel.url as string)}
              onOpenInBrowser={onOpenChannelInBrowser}
            />
          ) : (
            <p className="text-sm text-foreground-muted">
              {channel.pending ? words.lookingUp : words.noLink}
            </p>
          )}
        </WalkThroughFrame>
      );
    case 'refused':
      return (
        <WalkThroughFrame
          title={`Your linked ${label} account needs attention`}
          description={step.refusal.message}
          closeLabel="Close"
          onClose={onClose}
        >
          <p className="text-sm text-foreground-muted">
            Close this to sort it out from the setup card in the chat.
          </p>
        </WalkThroughFrame>
      );
    case 'unknown':
      return (
        <WalkThroughFrame
          title={`Couldn’t check ${label}`}
          description={unknownReason}
          closeLabel="Close"
          onClose={onClose}
        >
          <Button className="self-start" variant="outline" onClick={onRetry}>
            Retry
          </Button>
        </WalkThroughFrame>
      );
    case 'choose':
    case 'loading':
    case 'resuming':
      return (
        <WalkThroughFrame
          title={`Setting up ${label}`}
          description={null}
          closeLabel="Close"
          onClose={onClose}
        >
          <p className="flex items-center gap-2 text-sm">
            <Spinner size="sm" />
            Finishing setup…
          </p>
        </WalkThroughFrame>
      );
  }
}

function WalkThroughFrame({
  title,
  description,
  closeLabel,
  onClose,
  children,
}: {
  title: string;
  description: string | null;
  closeLabel: string;
  onClose: () => void;
  children: ReactNode;
}) {
  return (
    <>
      <DialogHeader>
        <DialogTitle>{title}</DialogTitle>
      </DialogHeader>
      <DialogContentArea className="gap-4 pt-0">
        {description && <DialogDescription>{description}</DialogDescription>}
        {children}
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" onClick={onClose}>
          {closeLabel}
        </Button>
      </DialogFooter>
    </>
  );
}
