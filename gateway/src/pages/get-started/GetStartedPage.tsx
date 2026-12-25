import "@switch-console/chat-ui/theme.css";
import { BrowserSignInPanel } from "@switch-console/chat-ui/components/browser-sign-in";
import { BuddyStartCard } from "@switch-console/chat-ui/components/buddy-start-card";
import { buddyIntroLines } from "@switch-console/chat-ui/components/buddy-intro-lines";
import { introduceChat } from "@switch-console/chat-ui/components/chat-entrance";
import type { WizardExit } from "@switch-console/chat-ui/components/onboarding-surface";
import {
  ProviderActionPanel,
  ProviderChoiceCard,
} from "@switch-console/chat-ui/components/provider-choice";
import { SetupChecklist } from "@switch-console/chat-ui/components/setup-checklist";
import { WithCode } from "@switch-console/chat-ui/components/with-code";
import {
  browserSignInAccount,
  buddySetupLines,
  buddySetupStages,
  buddySignInTurn,
} from "@switch-console/chat-ui/model/buddy-setup";
import type { BrowserSignInState } from "@switch-console/chat-ui/contracts/machine-logins";
import { failureText } from "@switch-console/switch-client/model/failures";
import {
  OpenAiKeyMenu,
  OpenAiKeyPanel,
  RemoveOpenAiKeyDialog,
} from "@switch-console/chat-ui/components/openai-key-panel";
import { GiveMachineLogin } from "@switch-console/chat-ui/components/give-machine-login";
import {
  BedrockModelDefault,
  bedrockModelPlaceholder,
  ModelKeyDetails,
  type ModelKeyDraft,
  modelKeyDraft,
  modelKeyDraftReady,
  ModelKeyProvider,
} from "@switch-console/chat-ui/components/model-key-fields";
import { bedrockLoginCredential } from "@switch-console/chat-ui/model/bedrock-login";
import { type ModelKeySupport, modelKeyLoginCredential } from "@switch-console/chat-ui/model/model-key-login";
import { isOpenCodeKey, OpenCodeKeySteps } from "@switch-console/chat-ui/components/opencode-key-steps";
import {
  type LoginKind,
  type LoginKindOption,
  browserSignInOffer,
  cloudSupportOn,
  fixedVertexRegion,
  keptOffCloud,
  loginHint,
  machineProviderOptions,
  modelKeyOn,
  providerLoginKinds,
  providerReportSettled,
} from "@switch-console/chat-ui/model/provider-catalogue";
import { BuddyNamesTaken, BuddyTemplateRefused } from "@switch-console/chat-ui/model/create-buddy";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { type ProviderLogin, signInFileCredential } from "@switch-console/chat-ui/model/seal-login";
import {
  googleCredentialsAs,
  ownSignInWarning,
  VERTEX_DEFAULT_REGION,
  VERTEX_SOURCES,
  type VertexSource,
  vertexFrom,
  vertexLoginCredential,
} from "@switch-console/chat-ui/model/vertex-login";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { SegmentedControl } from "@switch-console/chat-ui/primitives/segmented-control";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@switch-console/chat-ui/primitives/select";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { Textarea } from "@switch-console/chat-ui/primitives/textarea";
import { QueryClientContext, QueryClientProvider } from "@tanstack/react-query";
import { ChevronLeft, CircleAlert, TriangleAlert } from "lucide-react";
import { type ReactNode, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { fetchAuthConfig } from "../../data/signIn";
import { useAuth } from "../../data/AuthContext";
import { providerSupport } from "../../data/management";
import type { Controller, ProviderInfo } from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";
import {
  PROVIDERS_KEY,
  browserSignInHost,
  providerLogin,
  providerReport,
  providersQueryClient,
} from "../ai-providers/DeviceProviders";
import AddMachineDialog from "../machines/AddMachineDialog";
import {
  LOGIN_NOT_TAKEN_UP,
  buddyOf,
  createBuddy,
  giveMachineLogin,
  loginOutcome,
  needsWaking,
  startOver,
  wakeCloudMachine,
  welcomeChat,
} from "./onboarding";
import type { BuddyFailure, BuddySource, DevicePath } from "../../telemetry/events";
import { failureReason, statusOf } from "../../telemetry/failure";
import {
  buddyFailure,
  givenLoginKind,
  loginKindOf,
  reportBuddyStep,
  reportDone,
  reportFailed,
  useOnboardingPage,
} from "../../telemetry/onboarding";
import { report } from "../../telemetry/report";
import { MANAGED_AGENTS_QUERY_KEY } from "./buddyPresence";
import { forgetGetStartedVisit } from "./CloudWarmUp";
import { connectOpenAiKey, removeOpenAiKey } from "./codex-key";
import { ConsoleHint } from "./ConsoleHint";
import { FROM_PENDING, noteSentToGetStarted } from "./paths";
import { ProviderIcon } from "./ProviderIcon";
import { signedIn } from "./readyProvider";
import BuddyFrame from "../onboarding/BuddyFrame";
import { type CloudSnapshot, deviceReady, useCloudDevice } from "./useCloudDevice";
import { type LocalDeviceSnapshot, useLocalDevice, localDeviceReady } from "./useLocalDevice";

/** Where Skip goes, so an AI provider can be connected later. */
const AI_PROVIDERS = "/settings/ai-providers";

/** How long setting up runs before the page says a long one is expected. */
const LONG_SETUP_MS = 30_000;

function message(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

/** The provider's name as Switch lists it. */
function providerName(providers: ProviderInfo[] | null, provider: string): string {
  return providers?.find((each) => each.id === provider)?.label ?? provider;
}

/** Why the device says the provider's login does not work, or null while it has not said. */
function loginProblem(controller: Controller | null, provider: string, name: string): string | null {
  const status = (controller?.status?.providers ?? []).find((each) => each.provider === provider);
  if (!status || status.auth_source !== "sealed" || status.auth === "ok") return null;
  if (status.auth !== "expired") return null;
  return status.auth_problem ?? `${name} did not sign in with that login.`;
}

/** A login setting up could not use: which provider it was for, and why. */
type LoginFailure = { provider: string; reason: string };

type Page =
  | { kind: "meet" }
  | { kind: "provider"; failure: LoginFailure | null }
  | { kind: "setting-up"; provider: string; login: GivenLogin };

/** What switch-buddy's provider is given: a login pasted or picked, a browser sign-in on the device, or nothing (it has one). */
type GivenLogin = ProviderLogin | "browser" | null;

/** The query parameter a pending switch-buddy entry opens Get started with: the provider to start it with. */
export const START_PARAM = "start";

/**
 * What `?start=<provider>` leads to, from what the page has read so far:
 * - `wait`: not known yet. The device has not been read, or has not reported
 *   its sign-ins (it may still be waking), or the providers are loading.
 * - `start`: the provider is signed in on the device and they have no buddy:
 *   straight to setting up with it.
 * - `open`: they already have a buddy: its chat opens.
 * - `as_today`: the provider is one Switch does not list, it is known not to
 *   be signed in, or the device or providers could not be read: Get started
 *   goes on as it does without the parameter, and says what went wrong.
 */
export type StartDecision = "wait" | "start" | "open" | "as_today";

export function startDecision(input: {
  asked: string;
  providers: ProviderInfo[] | null;
  providersError: string | null;
  cloud: { snapshot: CloudSnapshot | null; error: string | null };
  local: { snapshot: LocalDeviceSnapshot | null; error: string | null };
}): StartDecision {
  const { asked, providers, cloud, local } = input;
  if (input.providersError !== null) return "as_today";
  if (providers === null) return "wait";
  if (!providers.some((each) => each.id === asked)) return "as_today";
  if (cloud.snapshot === null) return cloud.error === null ? "wait" : "as_today";
  if (buddyOf(cloud.snapshot.agents) !== null) return "open";
  let controller: Controller | null;
  let readError: string | null;
  if (cloud.snapshot.available === false) {
    if (local.snapshot === null) return local.error === null ? "wait" : "as_today";
    // No device of their own online: Get started asks them to add one.
    if (local.snapshot.selected === null) return "as_today";
    controller = local.snapshot.selected;
    readError = local.error;
  } else {
    controller = cloud.snapshot.controller;
    readError = cloud.error;
  }
  if (controller === null || controller.status === null) return readError === null ? "wait" : "as_today";
  return signedIn(controller, asked) ? "start" : "as_today";
}

/** Where `?start=<provider>` stands: being decided, the existing buddy's chat opening, or done with (and why opening failed, if it did). */
type DeepStart = { kind: "deciding" } | { kind: "opening" } | { kind: "done"; openFailure: string | null };

/**
 * Getting started on Switch Cloud from the web: Console's first run, page for
 * page. Meet switch-buddy, pick the AI provider it runs on, and Switch sets it
 * up, then its Welcome chat opens.
 *
 * The person's cloud device is never asked about: it starts as they arrive,
 * and setting up waits for it. A login can only be sealed to the device once
 * it runs (it is sealed to the device's own key), so what is pasted is held
 * here, in this page's memory alone, until then.
 */
export default function GetStartedPage() {
  const { user, session, refresh: refreshSession } = useAuth();
  const tenantId = session?.tenant?.id ?? null;
  const navigate = useNavigate();
  const cloud = useCloudDevice();
  const local = useLocalDevice();
  const [page, setPage] = useState<Page>({ kind: "meet" });
  const firstName = user?.name?.split(/\s+/)[0] || null;
  useEffect(() => {
    if (user && tenantId) noteSentToGetStarted(user.id, tenantId);
  }, [user, tenantId]);
  const cloudBuddy = buddyOf(cloud.snapshot?.agents);
  const unavailable = cloud.snapshot?.available === false;
  const useLocal = unavailable;
  // How switch-buddy will run, once the server has said whether this
  // workspace has cloud devices.
  const path: DevicePath = cloud.snapshot === null ? "none" : unavailable ? "local" : "cloud";
  const pathKnown = cloud.snapshot !== null || cloud.error !== null;
  const snapshot = useLocal ? null : cloud.snapshot;
  const error = useLocal ? local.error : cloud.error;
  const refresh = useLocal ? local.refresh : cloud.refresh;
  const buddy = cloudBuddy;
  const queryClient = useContext(QueryClientContext);
  const [searchParams] = useSearchParams();
  // Read as the page opens: the start it asks for is acted on once, not again on coming back here.
  const [asked] = useState(() => searchParams.get(START_PARAM));
  const [fromPending] = useState(() => searchParams.get("from") === FROM_PENDING);
  const [deepStart, setDeepStart] = useState<DeepStart>(() =>
    asked === null ? { kind: "done", openFailure: null } : { kind: "deciding" },
  );
  const [testServer, setTestServer] = useState(false);
  // Leaving getting started half done is for trying it out on a test server.
  const exit: WizardExit | null = testServer
    ? {
        label: "Finish later",
        onExit: () => {
          reportDone("finish_later");
          navigate("/");
        },
      }
    : null;
  const [providers, setProviders] = useState<ProviderInfo[] | null>(null);
  const [providersError, setProvidersError] = useState<string | null>(null);
  useEffect(() => {
    managementClient.providers().then(setProviders, (caught: unknown) =>
      setProvidersError(message(caught, "The AI providers Switch runs could not be read.")),
    );
  }, []);
  useEffect(() => {
    fetchAuthConfig().then(
      (config) => setTestServer(config?.test_account_reset_enabled === true),
      () => setTestServer(false),
    );
  }, []);

  // Opens buddy's Welcome chat, once `shown` (what the page says before it goes) is over.
  const openChat = useCallback(
    async (agent: { agentId: string; name: string }, shown: Promise<void>) => {
      const [{ roomId, created }] = await Promise.all([
        welcomeChat({ agentId: agent.agentId, agentName: agent.name }),
        shown,
      ]);
      // A Welcome chat made just now brings buddy's welcome in a line at a time.
      if (created) introduceChat(roomId, "agent-typed");
      navigate(
        `/chats/agents/${encodeURIComponent(agent.agentId)}?chat=${encodeURIComponent(roomId)}`,
      );
      report("onboarding_page", { page: "welcome_chat", path });
    },
    [navigate, path],
  );
  const refused = useCallback(
    (provider: string, reason: string) => setPage({ kind: "provider", failure: { provider, reason } }),
    [],
  );
  const person = useMemo(
    () => ({ name: user?.name ?? null, email: user?.email ?? null }),
    [user?.name, user?.email],
  );
  // Opened from a pending switch-buddy entry, unless it named a provider Switch does not list.
  const source: BuddySource =
    fromPending || (asked !== null && (providers === null || providers.some((each) => each.id === asked)))
      ? "pending_entry"
      : "get_started";
  const decision =
    asked !== null && deepStart.kind === "deciding"
      ? startDecision({
          asked,
          providers,
          providersError,
          cloud: { snapshot: cloud.snapshot, error: cloud.error },
          local: { snapshot: local.snapshot, error: local.error },
        })
      : null;
  useEffect(() => {
    if (asked === null || decision === null || decision === "wait") return;
    if (decision === "as_today") {
      setDeepStart({ kind: "done", openFailure: null });
      return;
    }
    if (decision === "start") {
      reportBuddyStep("start", { provider: asked, path, source, loginKind: "already_signed_in" });
      setPage({ kind: "setting-up", provider: asked, login: null });
      setDeepStart({ kind: "done", openFailure: null });
      return;
    }
    if (buddy === null) return;
    setDeepStart({ kind: "opening" });
    openChat({ agentId: buddy.agent_id, name: buddy.name }, Promise.resolve()).then(
      () => reportBuddyStep("opened_existing", { path, source }),
      (caught: unknown) => {
        reportBuddyStep("opened_existing", { path, source, failure: buddyFailure(caught) });
        setDeepStart({
          kind: "done",
          openFailure: message(caught, "Your chat with switch-buddy could not be opened."),
        });
      },
    );
  }, [asked, decision, path, source, buddy, openChat]);
  // A buddy just made: Home, Agents and Chats read the person's agents again.
  const onCreated = useCallback(
    (agent: { agentId: string; name: string }, shown: Promise<void>) => {
      void queryClient?.invalidateQueries({ queryKey: MANAGED_AGENTS_QUERY_KEY });
      return openChat(agent, shown);
    },
    [queryClient, openChat],
  );
  // Where switch-buddy can be set up straight away, getting started opens on
  // choosing its AI provider; Meet switch-buddy is for everything else (a
  // buddy they already have, no device to run one on yet, no cloud box to be
  // had for them).
  const choosingFirst =
    page.kind === "meet" &&
    !buddy &&
    !unavailable &&
    !cloud.limited &&
    (!useLocal || (local.snapshot !== null && local.snapshot.controllers.length > 0));
  useOnboardingPage(
    !pathKnown || deepStart.kind !== "done"
      ? null
      : page.kind === "meet" && !choosingFirst
        ? "meet_buddy"
        : page.kind === "provider" || choosingFirst
          ? "provider_setup"
          : "setting_up",
    path,
  );

  return (
    <div className={SHARED_UI_CLASS} style={{ height: "100vh" }}>
      {deepStart.kind !== "done" ? (
        <StartingPage
          exit={exit}
          name={providerName(providers, asked ?? "")}
          opening={deepStart.kind === "opening"}
          onSetUpInstead={() => {
            reportBuddyStep("setup_opened", { path, source });
            setDeepStart({ kind: "done", openFailure: null });
          }}
        />
      ) : page.kind === "meet" && !choosingFirst ? (
        <MeetPage
          exit={exit}
          firstName={firstName}
          snapshot={snapshot}
          localDevice={useLocal ? local : null}
          readError={error ?? providersError}
          limited={!useLocal && cloud.limited}
          providers={providers}
          existing={buddy ? { agentId: buddy.agent_id, name: buddy.name } : null}
          openFailure={deepStart.openFailure}
          path={path}
          source={source}
          onOpen={(agent) => openChat(agent, Promise.resolve())}
          onStart={(provider) => {
            reportBuddyStep("start", { provider, path, source, loginKind: "already_signed_in" });
            setPage({ kind: "setting-up", provider, login: null });
          }}
          onSetUp={() => {
            reportBuddyStep("setup_opened", { path, source });
            setPage({ kind: "provider", failure: null });
          }}
          onSkip={() => {
            reportBuddyStep("skip", { path, source });
            navigate(AI_PROVIDERS);
          }}
          testServer={testServer}
          onStartOver={async () => {
            if (!user) return;
            let endSessionUrl: string | null;
            try {
              endSessionUrl = await startOver({
                buddyId: buddy?.agent_id ?? null,
                controller: snapshot?.controller ?? null,
                email: user.email,
              });
            } catch (caught) {
              reportFailed("start_over", failureReason(caught));
              throw caught;
            }
            reportDone("start_over");
            // Signed out by the server: signing in again starts from the beginning.
            if (tenantId) forgetGetStartedVisit(user.id, tenantId);
            if (endSessionUrl !== null) {
              // WorkOS ends the AuthKit session too, then sends the browser back to sign-in.
              window.location.assign(endSessionUrl);
              return;
            }
            await refreshSession();
          }}
        />
      ) : page.kind === "provider" || choosingFirst ? (
        <ProviderPage
          exit={exit}
          firstPage={choosingFirst}
          snapshot={snapshot}
          localDevice={useLocal ? local : null}
          providers={providers}
          readError={error}
          providersError={providersError}
          failure={page.kind === "provider" ? page.failure : null}
          path={path}
          source={source}
          refresh={refresh}
          onBack={() => {
            reportBuddyStep("back", { path, source });
            setPage({ kind: "meet" });
          }}
          onSkip={() => {
            reportBuddyStep("skip", { path, source });
            navigate(AI_PROVIDERS);
          }}
          onStart={(provider, login) => {
            reportBuddyStep("start", {
              provider,
              path,
              source,
              loginKind: givenLoginKind(login),
            });
            setPage({ kind: "setting-up", provider, login });
          }}
        />
      ) : page.kind === "setting-up" ? (
        <SettingUpPage
          exit={exit}
          snapshot={snapshot}
          localDevice={useLocal ? local : null}
          refresh={refresh}
          readError={error}
          provider={page.provider}
          name={providerName(providers, page.provider)}
          account={browserSignInAccount(
            providerSupport(providers ?? [], page.provider),
            providerName(providers, page.provider),
          )}
          login={page.login}
          person={person}
          path={path}
          source={source}
          onRefused={refused}
          onBack={() => setPage({ kind: "provider", failure: null })}
          onCreated={onCreated}
        />
      ) : null}
    </div>
  );
}

/**
 * The tab says it's setting up while the page waits, and "Ready" if the box
 * comes up while the tab is in the background.
 */
function useTabTitle(waiting: boolean) {
  const was = useRef<string | null>(null);
  useEffect(() => {
    if (waiting) {
      was.current ??= document.title;
      document.title = "Setting up… – Switch";
      return;
    }
    if (was.current === null) return;
    document.title = document.hidden ? "Ready – Switch" : was.current;
    const restore = () => {
      if (!document.hidden && was.current !== null) {
        document.title = was.current;
        was.current = null;
      }
    };
    document.addEventListener("visibilitychange", restore);
    return () => document.removeEventListener("visibilitychange", restore);
  }, [waiting]);
}

/** What buddy asks for, as its last line before the AI provider choices and over them on the next page. */
const PROVIDER_ASK = "To start things off, let’s set up an AI provider for me!";
/** How long buddy and its line take to move into place before the providers come in. */
const PROVIDERS_AFTER_S = 0.6;
/** The `layoutId` that carries that line from Meet switch-buddy on to the providers. */
const PROVIDER_ASK_ID = "buddy-provider-ask";

function Alert({ children }: { children: ReactNode }) {
  return (
    <p role="alert" className="flex items-start justify-center gap-2 text-sm text-destructive">
      <CircleAlert className="mt-0.5 size-4 shrink-0" />
      <span className="min-w-0 wrap-anywhere">{children}</span>
    </p>
  );
}

/**
 * While `?start=<provider>` is being decided: the device is read (and may be
 * waking) before Get started can say the provider is signed in there, or the
 * person's buddy's chat is opening. Setting up another way goes on as Get
 * started does without the parameter.
 */
function StartingPage({
  exit,
  name,
  opening,
  onSetUpInstead,
}: {
  exit: WizardExit | null;
  /** The provider's name as Switch lists it. */
  name: string;
  /** Their buddy exists, and its chat is opening. */
  opening: boolean;
  onSetUpInstead: () => void;
}) {
  return (
    <BuddyFrame
      intro={null}
      step="starting"
      title="Starting switch-buddy"
      lines={[opening ? "Opening our chat…" : `Let’s start with ${name}.`]}
      carriedLineId={null}
      lastLineId={null}
      cardDelay={0}
      exit={exit}
      actions={
        opening ? null : (
          <Button variant="ghost" onClick={onSetUpInstead}>
            Set up another way
          </Button>
        )
      }
      leaving={false}
    >
      <p role="status" className="flex items-center justify-center gap-2 text-sm text-foreground-muted">
        <Spinner className="size-3.5" />
        {opening ? "Opening switch-buddy…" : `Checking that ${name} is signed in on your device…`}
      </p>
    </BuddyFrame>
  );
}

/** Meet switch-buddy: who it is, in its own lines, and how to start it. */
function MeetPage({
  exit,
  firstName,
  snapshot,
  localDevice,
  readError,
  limited,
  providers,
  existing,
  openFailure,
  path,
  source,
  onOpen,
  onStart,
  onSetUp,
  onSkip,
  testServer,
  onStartOver,
}: {
  exit: WizardExit | null;
  firstName: string | null;
  snapshot: CloudSnapshot | null;
  localDevice: ReturnType<typeof useLocalDevice> | null;
  readError: string | null;
  /** `readError` is the per-person cloud box limit: said under its own title. */
  limited: boolean;
  /** The providers Switch runs; null while they load. */
  providers: ProviderInfo[] | null;
  existing: { agentId: string; name: string } | null;
  /** Why their buddy's chat, opened for them as the page did, could not be; null when it was not or could. */
  openFailure: string | null;
  path: DevicePath;
  source: BuddySource;
  onOpen: (agent: { agentId: string; name: string }) => Promise<void>;
  onStart: (provider: string) => void;
  onSetUp: () => void;
  onSkip: () => void;
  /** On a test server, getting started can be started over with the same account. */
  testServer: boolean;
  onStartOver: () => Promise<void>;
}) {
  const [confirming, setConfirming] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [resetError, setResetError] = useState<string | null>(null);
  const [opening, setOpening] = useState(false);
  const [openError, setOpenError] = useState<string | null>(openFailure);
  const [addingDevice, setAddingDevice] = useState(false);
  const unavailable = snapshot?.available === false;
  const useLocal = localDevice !== null;

  const open = (agent: { agentId: string; name: string }) => {
    setOpening(true);
    setOpenError(null);
    onOpen(agent).then(
      () => reportBuddyStep("opened_existing", { path, source }),
      (caught: unknown) => {
        reportBuddyStep("opened_existing", { path, source, failure: buddyFailure(caught) });
        setOpening(false);
        setOpenError(message(caught, "Your chat with switch-buddy could not be opened."));
      },
    );
  };

  const main = existing ? (
    <Button onClick={() => open(existing)} disabled={opening}>
      {opening && <Spinner className="size-3.5" />}
      Open switch-buddy
    </Button>
  ) : unavailable && !useLocal ? (
    <Button variant="outline" onClick={onSkip}>
      Continue
    </Button>
  ) : null;
  const resetNow = () => {
    setResetting(true);
    setResetError(null);
    onStartOver().then(
      () => {
        setResetting(false);
        setConfirming(false);
      },
      (caught: unknown) => {
        setResetting(false);
        setResetError(message(caught, "Getting started could not be started over."));
      },
    );
  };
  const footer =
    testServer ? (
      <>
        {main}
        <Button variant="ghost" onClick={() => setConfirming(true)} disabled={resetting}>
          Start over
        </Button>
      </>
    ) : (
      main
    );
  const activeController = useLocal ? localDevice.snapshot?.selected ?? null : snapshot?.controller ?? null;
  const signedInHere = (providers ?? [])
    .filter((each) => signedIn(activeController, each.id))
    .map((each) => ({ id: each.id, name: each.label }));
  const deviceName = useLocal && activeController ? activeController.name : "Switch Cloud";

  const intro = buddyIntroLines(firstName, "the dashboard");
  const showsUnavailable = unavailable && !existing && !useLocal;
  const offers = !existing && !(unavailable && !useLocal);
  const hasCard = offers || showsUnavailable || confirming || readError !== null || openError !== null;

  return (
    <BuddyFrame
      intro={null}
      step="meet"
      title="Meet switch-buddy"
      lines={intro}
      carriedLineId={null}
      lastLineId={PROVIDER_ASK_ID}
      cardDelay={0}
      exit={exit}
      actions={footer}
      leaving={false}
    >
      {hasCard ? (
        <div className="flex flex-col gap-4">
      {existing || (unavailable && !useLocal) ? null : (
                  <>
                    {useLocal && (!localDevice.snapshot || localDevice.snapshot.controllers.length === 0) && (
                      <div className="mx-auto max-w-[540px] rounded-xl border border-border bg-background p-4 text-center">
                        <p className="mb-3 text-sm text-foreground">
                          switch-buddy needs a device to run on. Add one to continue.
                        </p>
                        <Button
                          onClick={() => {
                            reportBuddyStep("add_device", { path, source });
                            setAddingDevice(true);
                          }}
                        >
                          Add a device
                        </Button>
                      </div>
                    )}
                    {useLocal && localDevice.snapshot && localDevice.snapshot.controllers.length > 0 && (
                      <>
                        {localDevice.snapshot.controllers.length > 1 && (
                          <div className="mx-auto max-w-[540px] text-center">
                            <div className="flex items-center justify-center gap-2">
                              <span className="text-sm text-foreground-muted">Device:</span>
                              <Select
                                value={localDevice.snapshot.selected?.id ?? ""}
                                onValueChange={(value) => {
                                  reportBuddyStep("device_picked", { path, source });
                                  localDevice.select(value);
                                }}
                              >
                                <SelectTrigger aria-label="Device">
                                  <SelectValue>{localDevice.snapshot.selected?.name}</SelectValue>
                                </SelectTrigger>
                                <SelectContent>
                                  {localDevice.snapshot.controllers.map((c) => (
                                    <SelectItem key={c.id} value={c.id}>
                                      {c.name}
                                    </SelectItem>
                                  ))}
                                </SelectContent>
                              </Select>
                            </div>
                          </div>
                        )}
                        <BuddyStartCard
                          heading={null}
                          checking={false}
                          ready={signedInHere}
                          starting={null}
                          onStart={onStart}
                          onSetUp={onSetUp}
                          onSkip={onSkip}
                          icon={(id, size) => <ProviderIcon provider={id} size={size} />}
                          readyTag={`Signed in on ${deviceName}`}
                          info={null}
                        />
                      </>
                    )}
                    {!useLocal && (
                      <>
                        <BuddyStartCard
                          heading={null}
                          checking={!readError && (snapshot === null || providers === null)}
                          ready={signedInHere}
                          starting={null}
                          onStart={onStart}
                          onSetUp={onSetUp}
                          onSkip={onSkip}
                          icon={(id, size) => <ProviderIcon provider={id} size={size} />}
                          readyTag="Signed in on Switch Cloud"
                          info={null}
                        />
                        <ConsoleHint
                          lead="switch-buddy runs on your Switch Cloud."
                          onOpen={() => reportBuddyStep("use_console", { path, source })}
                        />
                      </>
                    )}
                  </>
                )}
          {unavailable && !existing && !useLocal && (
            <p className="text-center text-sm text-foreground-muted">
              Switch has no cloud devices for this workspace, so switch-buddy needs a device of your
              own. Add one under Devices.
            </p>
          )}
          {confirming && (
            <div className="mx-auto flex max-w-[540px] flex-col items-center gap-3 rounded-xl border border-border bg-background p-4 text-center">
              <p className="text-sm text-foreground">
                Start getting started over? The workspaces only you are in are deleted, with
                switch-buddy, your agents and your Switch Cloud, and you are signed out. You keep your
                sign-in, so signing in again starts from the beginning. For testing only.
              </p>
              <p className="text-sm font-medium text-destructive">This can’t be undone.</p>
              {resetting && (
                <p className="text-xs text-foreground-muted">
                  Removing your Switch Cloud can take a few minutes.
                </p>
              )}
              <div className="flex gap-2">
                <Button variant="outline" onClick={() => setConfirming(false)} disabled={resetting}>
                  Cancel
                </Button>
                <Button variant="destructive" onClick={resetNow} disabled={resetting}>
                  {resetting && <Spinner className="size-3.5" />}
                  Yes, start over
                </Button>
              </div>
              {resetError && <Alert>{resetError}</Alert>}
            </div>
          )}
          {readError &&
            (limited ? (
              // A limit, not a failure: nothing here to retry or wait for.
              <p role="status" className="mx-auto max-w-[540px] text-center text-sm text-foreground">
                <strong className="block">You’ve reached your cloud box limit</strong>
                {readError}
              </p>
            ) : (
              <Alert>{readError}</Alert>
            ))}
          {openError && <Alert>{openError}</Alert>}
          {addingDevice && (
            <AddMachineDialog
              open={addingDevice}
              onClose={() => {
                setAddingDevice(false);
                localDevice?.refresh();
              }}
            />
          )}
        </div>
      ) : null}
    </BuddyFrame>
  );
}

/** A provider's card on the provider page: what it says, and whether it can be picked and given a login. */
type ProviderCard = {
  id: string;
  name: string;
  tag: string;
  tone: "ready" | "checking" | "plain";
  disabled: boolean;
  logins: LoginKindOption[];
  /** Why a browser sign-in is not among `logins` where an update to the device would add it; else null. */
  browserNote: string | null;
  /** Codex on Switch Cloud: an OpenAI API key goes through the key panel, which has the box check it first. */
  apiKeyOnly: boolean;
  /** Whose account its browser sign-in is with (`browserSignInAccount`). */
  account: string;
  /** How it takes a model provider key on this device (`modelKeyOn`), or null. */
  modelKey: ModelKeySupport | null;
  /** The one Vertex AI region its Vertex AI login may name on this device (`fixedVertexRegion`), or null. */
  vertexRegion: { region: string; why: string } | null;
};

/**
 * Whether the device's controller signs a provider in through a browser, as
 * it says in its status. A cloud device that has not reported yet runs
 * Switch's own current image, so it is taken to; any other is not.
 */
function signsInWithBrowser(controller: Controller | null, cloud: boolean): boolean {
  if (controller === null || controller.status === null) return cloud;
  return controller.browser_sign_in;
}

/** Codex on a cloud box: a ChatGPT sign-in in a browser, or an OpenAI API key the box checks before it is saved. */
function codexOnCloud(id: string, cloud: boolean): boolean {
  return cloud && id === "codex";
}

/** Whether the provider's login on the device is one given through Switch. */
function givenThroughSwitch(controller: Controller | null, provider: string): boolean {
  return (controller?.status?.providers ?? []).some(
    (each) => each.provider === provider && each.auth_source === "sealed",
  );
}

/**
 * Every provider Switch runs, as a card saying where it stands on the device:
 * signed in, ready for a login given here, or why it cannot be picked. Until
 * a cloud device has checked a provider, it can be picked if every cloud
 * device installs it; otherwise it waits for the device to start (`started`)
 * and then for its check. One the device left out of a settled report is not
 * available there.
 */
function providerCards(
  providers: ProviderInfo[],
  controller: Controller | null,
  deviceName: string,
  cloud: boolean,
  started: boolean,
): ProviderCard[] {
  const reports = (controller?.status?.providers ?? []).map(providerReport);
  const options = machineProviderOptions(
    providers.map((each) => ({ id: each.id, name: each.label })),
    reports,
    providerReportSettled(
      controller?.connection?.connected_at ?? null,
      controller?.status?.observed_at ?? null,
    ),
  );
  // Switch Cloud leaves out the providers no cloud box runs: a card for one could never be picked.
  const offered = cloud
    ? options.filter((option) => option.ready || !keptOffCloud(providerSupport(providers, option.id)))
    : options;
  return offered.map(({ id, name, ready, problem }) => {
    const support = cloudSupportOn(providerSupport(providers, id), {
      antigravityVertex: controller?.antigravity_vertex,
    });
    const { kind: browser, note: browserNote } = browserSignInOffer(
      support,
      cloud,
      signsInWithBrowser(controller, cloud),
    );
    const pasted = providerLoginKinds(support, false, cloud);
    const logins = browser ? [browser, ...pasted] : pasted;
    const apiKeyOnly = codexOnCloud(id, cloud);
    const card = {
      id,
      name,
      logins,
      browserNote,
      apiKeyOnly,
      account: browserSignInAccount(support, name),
      modelKey: modelKeyOn(support, cloud),
      vertexRegion: fixedVertexRegion(id, cloud),
    };
    if (ready && apiKeyOnly && givenThroughSwitch(controller, id))
      return { ...card, tag: "Connected", tone: "ready", disabled: false };
    if (ready) return { ...card, tag: `Signed in on ${deviceName}`, tone: "ready", disabled: false };
    if (cloud && (problem === "not installed" || problem === "not available"))
      return { ...card, tag: "Coming soon", tone: "plain", disabled: true };
    if (problem === "not installed")
      return { ...card, tag: `Not installed on ${deviceName}`, tone: "plain", disabled: true };
    if (problem === "not available")
      return { ...card, tag: `Not available on ${deviceName}`, tone: "plain", disabled: true };
    // Every Switch Cloud device installs the providers a box runs, so those can be picked before it reports.
    if (problem === "not checked yet" && !(cloud && support.cloud !== null))
      return started
        ? { ...card, tag: `Checking ${deviceName}…`, tone: "checking", disabled: true }
        : { ...card, tag: `Available once ${deviceName} has started`, tone: "plain", disabled: true };
    if (logins.length === 0)
      return {
        ...card,
        tag: browserNote ?? `Sign in to it on ${deviceName} itself`,
        tone: "plain",
        disabled: true,
      };
    return {
      ...card,
      tag: apiKeyOnly ? "ChatGPT or an OpenAI API key" : "Not signed in",
      tone: "plain",
      disabled: false,
    };
  });
}

/** Pick the AI provider switch-buddy runs on, and give its login. */
function ProviderPage({
  exit,
  firstPage,
  snapshot,
  localDevice,
  providers,
  readError,
  providersError,
  failure,
  path,
  source,
  refresh,
  onBack,
  onSkip,
  onStart,
}: {
  exit: WizardExit | null;
  /** Getting started opened here, rather than on Meet switch-buddy: buddy asks
   * afresh, and there is nowhere to go back to. */
  firstPage: boolean;
  snapshot: CloudSnapshot | null;
  localDevice: ReturnType<typeof useLocalDevice> | null;
  /** The providers Switch runs; null while they load. */
  providers: ProviderInfo[] | null;
  /** Why the device could not be read or claimed just now, if it could not. */
  readError: string | null;
  /** Why the AI providers Switch runs could not be listed, if they could not. */
  providersError: string | null;
  /** The login setting up could not use, if it just could not. */
  failure: LoginFailure | null;
  path: DevicePath;
  source: BuddySource;
  /** Reads the device again now. */
  refresh: () => void;
  onBack: () => void;
  onSkip: () => void;
  onStart: (provider: string, login: GivenLogin) => void;
}) {
  const controller = localDevice?.snapshot?.selected ?? snapshot?.controller ?? null;
  // Back from a login setting up could not use, that provider is open again, with why.
  const [selectedId, setSelectedId] = useState<string | null>(failure?.provider ?? null);
  const [failed, setFailed] = useState(failure);
  const deviceName = localDevice?.snapshot?.selected?.name ?? "Switch Cloud";
  const cloud = localDevice === null;
  const machine = snapshot?.machine ?? null;
  const cloudError = machine?.stopped_by_admin
    ? "A Switch administrator stopped Switch Cloud. Contact them to have it released."
    : machine?.state === "error"
      ? (machine.error ?? "Switch Cloud did not start.")
      : null;
  const started = !cloud || deviceReady(snapshot);
  const cards = providerCards(providers ?? [], controller, deviceName, cloud, started);
  const selected = cards.find((card) => card.id === selectedId && !card.disabled) ?? null;
  // Codex's key: being replaced, being removed, or connected and waiting for the device to say so.
  const [replacing, setReplacing] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [keySaved, setKeySaved] = useState(false);
  // Codex on Switch Cloud's tabs: its ChatGPT sign-in in a browser first, or an OpenAI API key.
  const [codexLogin, setCodexLogin] = useState<LoginKind>("browser");
  const [startOnceReady, setStartOnceReady] = useState<string | null>(null);
  const [notShown, setNotShown] = useState<string | null>(null);
  // Picking one that needs a login leaves it alone above its login, so the login is in view.
  const signingIn = selected !== null && (!signedIn(controller, selected.id) || replacing);
  // The tab shown: the one picked, or the first left where the device can't sign in through a browser.
  const codexTab =
    selected === null || selected.logins.some((each) => each.value === codexLogin)
      ? codexLogin
      : (selected.logins[0]?.value ?? codexLogin);
  const shown = signingIn ? [selected] : cards;
  useOnboardingPage(signingIn ? "provider_login" : null, path);
  const select = (id: string) => {
    if (id !== selectedId) reportBuddyStep("provider_selected", { provider: id, path, source });
    if (id !== failed?.provider) setFailed(null);
    setSelectedId(id);
  };
  const chooseAnother = () => {
    reportBuddyStep("choose_another", { provider: selectedId, path, source });
    setFailed(null);
    setSelectedId(null);
  };
  // Said with its provider, or under them all when that provider can't be picked now.
  const failedHere = failed !== null && selected?.id === failed.provider ? failed.reason : null;
  const failedAbove = failed !== null && selected === null ? failed.reason : null;

  // A key the device accepted: setting up goes on once its report says so, as after any sign-in.
  useEffect(() => {
    if (startOnceReady !== null && signedIn(controller, startOnceReady)) {
      setStartOnceReady(null);
      onStart(startOnceReady, null);
    }
  }, [startOnceReady, controller, onStart]);
  // Until then the device is read more often, for 30 seconds from the key being accepted. Kept
  // apart from the check above, whose inputs change with every report: the timer would start over
  // with each one and never run out.
  const refreshNow = useRef(refresh);
  refreshNow.current = refresh;
  useEffect(() => {
    if (startOnceReady === null) return;
    const poll = setInterval(() => refreshNow.current(), 1500);
    const giveUp = setTimeout(() => {
      setStartOnceReady(null);
      setNotShown("We couldn’t check the key just now. Try again in a moment.");
    }, 30_000);
    return () => {
      clearInterval(poll);
      clearTimeout(giveUp);
    };
  }, [startOnceReady]);
  return (
    <BuddyFrame
      intro={null}
      step="providers"
      title="Set up an AI provider"
      lines={[PROVIDER_ASK]}
      carriedLineId={firstPage ? null : PROVIDER_ASK_ID}
      lastLineId={null}
      // Once buddy and its line have moved into place from Meet switch-buddy.
      cardDelay={firstPage ? 0 : PROVIDERS_AFTER_S}
      exit={exit}
      actions={
        <>
          {!firstPage && (
            <Button variant="outline" onClick={onBack}>
              Back
            </Button>
          )}
          <Button variant="ghost" onClick={onSkip}>
            Skip for now
          </Button>
        </>
      }
      leaving={false}
    >
      <div className="flex flex-col gap-4">
        {localDevice !== null && (
          <p className="text-sm text-foreground-muted">Pick an AI provider to power switch-buddy:</p>
        )}
        {localDevice === null && snapshot?.boxElsewhere && (
          <p className="text-sm text-foreground-muted">
            Each workspace has its own cloud box, so sign in to your AI provider once here.
          </p>
        )}
        {signingIn && !replacing && (
          <Button variant="outline" size="sm" className="self-start" onClick={chooseAnother}>
            <ChevronLeft aria-hidden className="size-4" />
            All providers
          </Button>
        )}
        <ul className="grid gap-3 sm:grid-cols-3">
          {shown.map((card) => (
            <ProviderChoiceCard
              key={card.id}
              icon={<ProviderIcon provider={card.id} size={28} />}
              name={card.name}
              tag={card.tag}
              tone={card.tone}
              selected={selected?.id === card.id}
              disabled={card.disabled}
              // The provider being signed in to, picked again, goes back to them all.
              onSelect={() => {
                if (signingIn && !replacing) {
                  chooseAnother();
                  return;
                }
                select(card.id);
                setKeySaved(false);
                setCodexLogin("browser");
              }}
              signIn={
                card.disabled || card.tone === "ready" || signingIn
                  ? null
                  : () => {
                      select(card.id);
                      setCodexLogin("browser");
                    }
              }
              menu={
                card.apiKeyOnly && card.tone === "ready" && !signingIn && controller ? (
                  <OpenAiKeyMenu
                    onReplace={() => {
                      setSelectedId(card.id);
                      setKeySaved(false);
                      setCodexLogin("browser");
                      setReplacing(true);
                    }}
                    onRemove={() => setRemoving(true)}
                  />
                ) : null
              }
            />
          ))}
        </ul>
        {controller && (
          <RemoveOpenAiKeyDialog
            open={removing}
            remove={async () => {
              await removeOpenAiKey(controller);
              setSelectedId(null);
              refresh();
            }}
            onClose={() => setRemoving(false)}
          />
        )}
        {(readError || cloudError) && <Alert>{readError ?? cloudError}</Alert>}
        {providers === null && !providersError && (
          <p className="flex items-center gap-2 text-xs text-foreground-muted">
            <Spinner className="size-3" />
            Listing the AI providers Switch runs…
          </p>
        )}
        {selected && (
          <ProviderActionPanel providerId={selected.id}>
            {selected.apiKeyOnly && controller && (replacing || !signedIn(controller, selected.id)) ? (
              <>
                {selected.logins.length > 1 && (
                  <SegmentedControl
                    value={codexTab}
                    onChange={setCodexLogin}
                    ariaLabel="How it signs in"
                    className="self-start"
                    options={selected.logins}
                  />
                )}
                {selected.browserNote && (
                  <p role="note" className="text-xs text-foreground-muted">
                    {selected.browserNote}
                  </p>
                )}
                {codexTab === "browser" ? (
                  replacing ? (
                    // Already signed in: setting up would keep the login it has, so the new sign-in runs here.
                    <QueryClientProvider client={providersQueryClient}>
                      <GiveMachineLogin
                        machineName={deviceName}
                        provider={selected.id}
                        providerName={selected.name}
                        account={selected.account}
                        kinds={selected.logins.filter((each) => each.value === "browser")}
                        modelKey={null}
                        thisComputer={false}
                        browser={browserSignInHost(controller, selected.id)}
                        browserNote={null}
                        queryKey={PROVIDERS_KEY}
                        give={(login) => giveMachineLogin(controller, selected.id, providerLogin(login))}
                        outcome={(operationId) => loginOutcome(controller.id, operationId)}
                        withdraw={() => managementClient.removeProviderLogin(controller.id, selected.id)}
                        failureText={failureText}
                        sealing={null}
                        onClose={() => {
                          setReplacing(false);
                          refresh();
                        }}
                      />
                    </QueryClientProvider>
                  ) : (
                    <LoginForm
                      key="browser"
                      provider={selected.id}
                      name={selected.name}
                      account={selected.account}
                      kinds={selected.logins.filter((each) => each.value === "browser")}
                      onStart={(login) => onStart(selected.id, login)}
                      onUnusable={(kind) =>
                        reportBuddyStep("login_failed", {
                          provider: selected.id,
                          path,
                          source,
                          loginKind: loginKindOf(kind),
                          failure: "invalid_login",
                        })
                      }
                    />
                  )
                ) : (
                  <OpenAiKeyPanel
                    key={replacing ? "replace" : "add"}
                    mode={replacing ? "replace" : "add"}
                    connect={(key) => {
                      setNotShown(null);
                      return connectOpenAiKey(controller, key, { replacing });
                    }}
                    onConnected={() => {
                      refresh();
                      reportBuddyStep("login_given", { provider: selected.id, path, source, loginKind: "api_key" });
                      if (replacing) {
                        setReplacing(false);
                        setKeySaved(true);
                      } else setStartOnceReady(selected.id);
                    }}
                    onCancel={() => {
                      if (replacing) setReplacing(false);
                      else setSelectedId(null);
                    }}
                  />
                )}
              </>
            ) : signedIn(controller, selected.id) ? (
              <>
                <div className="space-y-1">
                  <p className="text-sm font-medium text-foreground">
                    Use the {selected.name} sign-in it already has
                  </p>
                  <p className="text-xs text-foreground-muted">
                    switch-buddy runs on {deviceName} with the {selected.name} login given to it
                    before.
                  </p>
                </div>
                <div>
                  <Button onClick={() => onStart(selected.id, null)}>
                    Start with {selected.name}
                  </Button>
                </div>
              </>
            ) : (
              <>
                {selected.browserNote && (
                  <p role="note" className="text-xs text-foreground-muted">
                    {selected.browserNote}
                  </p>
                )}
                <LoginForm
                  key={selected.id}
                  provider={selected.id}
                  name={selected.name}
                  account={selected.account}
                  kinds={selected.logins}
                  modelKey={selected.modelKey}
                  vertexRegion={selected.vertexRegion}
                  onStart={(login) => onStart(selected.id, login)}
                  onUnusable={(kind) =>
                    reportBuddyStep("login_failed", {
                      provider: selected.id,
                      path,
                      source,
                      loginKind: loginKindOf(kind),
                      failure: "invalid_login",
                    })
                  }
                />
              </>
            )}
            {keySaved && (
              <p role="status" className="text-xs text-foreground-muted">
                New key saved.
              </p>
            )}
            {startOnceReady && (
              <p role="status" className="flex items-center gap-2 text-xs text-foreground-muted">
                <Spinner className="size-3" />
                Connected. Setting up switch-buddy…
              </p>
            )}
            {notShown && <Alert>{notShown}</Alert>}
            {failedHere && <Alert>{failedHere}</Alert>}
          </ProviderActionPanel>
        )}
        {failedAbove && <Alert>{failedAbove}</Alert>}
        {providersError && <Alert>{providersError}</Alert>}
        {/* Meet switch-buddy says this where getting started opens there. */}
        {firstPage && localDevice === null && (
          <ConsoleHint
            lead="switch-buddy runs on your Switch Cloud."
            onOpen={() => reportBuddyStep("use_console", { path, source })}
          />
        )}
      </div>
    </BuddyFrame>
  );
}

const INPUT_CLASS =
  "h-9 w-full rounded-md border border-border bg-background px-3 text-sm text-foreground outline-none focus:border-foreground";

/** A key or token pasted here, as a login; a kind that is not pasted is refused. */
function typedLogin(kind: "setup-token" | "api-key" | null, credential: string): ProviderLogin {
  if (kind === null) throw new Error("That login cannot be pasted here.");
  return { kind, credential: credential.trim() };
}

/** The login to give the provider: what is pasted or picked here, checked before anything is sent. */
function LoginForm({
  provider,
  name,
  account,
  kinds,
  modelKey = null,
  vertexRegion = null,
  onStart,
  onUnusable,
}: {
  provider: string;
  name: string;
  /** Whose account its browser sign-in is with (`browserSignInAccount`). */
  account: string;
  /** The logins it can be given here, the first picked at first. */
  kinds: LoginKindOption[];
  /** How it takes a model provider key here, where `kinds` offers one. */
  modelKey?: ModelKeySupport | null;
  /** The one Vertex AI region a Vertex AI login may name here, and why; null where it may name any. */
  vertexRegion?: { region: string; why: string } | null;
  onStart: (login: ProviderLogin | "browser") => void;
  /** What was given cannot be used, which is checked here before anything is sent. */
  onUnusable: (kind: LoginKindOption["value"]) => void;
}) {
  const [kind, setKind] = useState(kinds[0]!.value);
  const shown = kinds.find((each) => each.value === kind) ?? kinds[0]!;
  const [credential, setCredential] = useState("");
  const [vertexSource, setVertexSource] = useState<VertexSource>("key");
  const [project, setProject] = useState("");
  const [typedRegion, setRegion] = useState(VERTEX_DEFAULT_REGION);
  const region = vertexRegion ? vertexRegion.region : typedRegion;
  const [file, setFile] = useState<{ name: string; text: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const picker = useRef<HTMLInputElement>(null);
  const browser = shown.value === "browser";
  const vertex = shown.value === "vertex";
  const ownSignIn = vertex && vertexSource === "own";
  const googleName = ownSignIn ? "Google sign-in" : "Service account key";
  const signInFile = shown.value === "auth-json";
  const typed = shown.value === "setup-token" || shown.value === "api-key" ? shown.value : null;
  const modelKeyed = shown.value === "model-key" && modelKey !== null;
  const bedrocked = shown.value === "bedrock";
  const [bedrock, setBedrock] = useState({ region: "", model: "" });
  const [draft, setDraft] = useState<ModelKeyDraft | null>(() => (modelKey ? modelKeyDraft(modelKey) : null));
  const ready = browser
    ? true
    : modelKeyed
    ? credential.trim() !== "" && draft !== null && modelKeyDraftReady(modelKey, draft)
    : bedrocked
    ? credential.trim() !== "" && bedrock.region.trim() !== ""
    : vertex
    ? credential.trim() !== "" && project.trim() !== "" && region.trim() !== ""
    : signInFile
      ? file !== null
      : credential.trim() !== "";

  const start = () => {
    setError(null);
    if (browser) {
      onStart("browser");
      return;
    }
    try {
      onStart(
        vertex
          ? { kind: "vertex", credential: vertexCredential() }
          : signInFile
            ? { kind: "auth-json", credential: signInFileCredential(file?.text ?? "") }
            : modelKeyed && draft
              ? { kind: "model-key", credential: modelKeyLoginCredential({ ...draft, key: credential }) }
              : bedrocked
                ? { kind: "bedrock", credential: bedrockLoginCredential({ ...bedrock, key: credential }) }
                : typedLogin(typed, credential),
      );
    } catch (caught) {
      onUnusable(shown.value);
      setError(message(caught, "That login cannot be used."));
    }
  };

  const vertexCredential = () => {
    const given = vertexLoginCredential({ project, region, googleCredentials: credential });
    googleCredentialsAs(credential, vertexSource);
    return given;
  };

  const chooseKind = (next: LoginKindOption["value"]) => {
    setKind(next);
    setCredential("");
    setFile(null);
    setError(null);
  };

  const chooseVertexSource = (next: VertexSource) => {
    setVertexSource(next);
    setCredential("");
    setFile(null);
    setError(null);
  };

  const filePicker = (
    <div className="flex items-center gap-2">
      <Button variant="outline" autoFocus={signInFile} onClick={() => picker.current?.click()}>
        Choose JSON file
      </Button>
      <input
        ref={picker}
        hidden
        type="file"
        accept="application/json,.json"
        aria-label={vertex ? `${googleName} file` : `${name} sign-in file`}
        onChange={(event) => {
          const picked = event.target.files?.[0];
          event.target.value = "";
          if (!picked) return;
          void picked.text().then(
            (text) => {
              setFile({ name: picked.name, text });
              if (vertex) setCredential(text);
            },
            () => {
              onUnusable(shown.value);
              setError(`${picked.name} could not be read.`);
            },
          );
        }}
      />
      <span className="truncate text-xs text-foreground-muted">{file?.name ?? "No file chosen"}</span>
    </div>
  );

  return (
    <>
      {kinds.length > 1 && (
        <SegmentedControl
          value={shown.value}
          onChange={chooseKind}
          ariaLabel="How it signs in"
          className="self-start"
          options={kinds}
        />
      )}
      {vertex && (
        <SegmentedControl
          value={vertexSource}
          onChange={chooseVertexSource}
          ariaLabel="Google credential"
          className="self-start"
          options={VERTEX_SOURCES}
        />
      )}
      {isOpenCodeKey(provider, shown.value) ? (
        <OpenCodeKeySteps />
      ) : (
        <p className="text-xs text-foreground-muted">
          <WithCode
            text={
              browser
                ? `Sign in with your ${account} account`
                : loginHint(provider, name, shown.value, vertexFrom(vertexSource, false), modelKey?.baseUrl === true)
            }
          />
        </p>
      )}
      {ownSignIn && (
        <p className="flex items-start gap-2 text-xs" role="note">
          <TriangleAlert className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
          {ownSignInWarning("the device")}
        </p>
      )}
      {browser ? null : vertex ? (
        <>
          <div className="flex gap-2">
            <label className="flex-1 space-y-1 text-xs text-foreground-muted">
              <span>Google Cloud project</span>
              <input
                aria-label="Google Cloud project"
                autoFocus
                placeholder="my-gcp-project"
                className={INPUT_CLASS}
                value={project}
                onChange={(event) => setProject(event.target.value)}
              />
            </label>
            <label className="w-32 space-y-1 text-xs text-foreground-muted">
              <span>Region</span>
              <input
                aria-label="Region"
                className={INPUT_CLASS}
                value={region}
                disabled={vertexRegion !== null}
                onChange={(event) => setRegion(event.target.value)}
              />
            </label>
          </div>
          {vertexRegion && <p className="text-xs text-foreground-muted">{vertexRegion.why}</p>}
          <Textarea
            aria-label={googleName}
            autoComplete="off"
            spellCheck={false}
            placeholder={ownSignIn ? '{"type": "authorized_user", …}' : '{"type": "service_account", …}'}
            className="max-h-32 font-mono text-xs [-webkit-text-security:disc]"
            value={credential}
            onChange={(event) => {
              setCredential(event.target.value);
              setFile(null);
            }}
          />
          {filePicker}
        </>
      ) : signInFile ? (
        filePicker
      ) : (
        <>
          {modelKeyed && draft && (
            <ModelKeyProvider support={modelKey} draft={draft} disabled={false} onChange={setDraft} />
          )}
        <input
          type="password"
          aria-label={modelKeyed ? "API key" : bedrocked ? "Bedrock API key" : shown.label}
          autoFocus
          placeholder={isOpenCodeKey(provider, shown.value) ? "oc_sk_…" : shown.label}
          autoComplete="off"
          className={INPUT_CLASS}
          value={credential}
          onChange={(event) => setCredential(event.target.value)}
        />
          {modelKeyed && draft && (
            <ModelKeyDetails cli={provider} support={modelKey} draft={draft} disabled={false} onChange={setDraft} />
          )}
          {bedrocked && (
            <div className="flex flex-wrap gap-2">
              <label className="min-w-40 flex-1 space-y-1 text-xs text-foreground-muted">
                <span>Model (optional)</span>
                <input
                  aria-label="Model"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder={bedrockModelPlaceholder(bedrock.region)}
                  className={INPUT_CLASS}
                  value={bedrock.model}
                  onChange={(event) => setBedrock({ ...bedrock, model: event.target.value })}
                />
                <BedrockModelDefault model={bedrock.model} region={bedrock.region} />
              </label>
              <label className="w-36 space-y-1 text-xs text-foreground-muted">
                <span>AWS region</span>
                <input
                  aria-label="AWS region"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder="eu-central-1"
                  className={INPUT_CLASS}
                  value={bedrock.region}
                  onChange={(event) => setBedrock({ ...bedrock, region: event.target.value })}
                />
              </label>
            </div>
          )}
        </>
      )}
      {!browser && (
        <p className="text-xs text-foreground-muted">
          It is encrypted here, in your browser, for your device alone: Switch only passes it on.
        </p>
      )}
      {error && <Alert>{error}</Alert>}
      <div>
        <Button onClick={start} disabled={!ready}>
          {browser ? `Sign in with ${account}` : `Start with ${name}`}
        </Button>
      </div>
    </>
  );
}

/** Why switch-buddy could not be created: every name taken, the template run
 * refused, or the call failing. */
function createFailure(caught: unknown): BuddyFailure {
  if (caught instanceof BuddyNamesTaken) return "name_taken";
  if (caught instanceof BuddyTemplateRefused || statusOf(caught) === 409) return "template_refused";
  return buddyFailure(caught);
}

/**
 * Switch sets switch-buddy up while the person waits: the device comes up,
 * takes the login, and switch-buddy is made on it. A login the device turns
 * down goes back to the provider page with its reason.
 */
/** How long buddy's "Everything is set up" stays before the page fades, and how long that takes. */
const READY_SHOWN_MS = 1400;
const LEAVING_MS = 300;

function pause(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function SettingUpPage({
  exit,
  snapshot,
  localDevice,
  refresh,
  readError,
  provider,
  name,
  account,
  login,
  person,
  path,
  source,
  onRefused,
  onBack,
  onCreated,
}: {
  exit: WizardExit | null;
  snapshot: CloudSnapshot | null;
  localDevice: ReturnType<typeof useLocalDevice> | null;
  refresh: () => void;
  /** Why the device could not be read just now, if it could not. */
  readError: string | null;
  provider: string;
  /** The provider's name as Switch lists it. */
  name: string;
  /** Whose account its browser sign-in is with (`browserSignInAccount`). */
  account: string;
  /** What was given; null to use the sign-in the device already has. */
  login: GivenLogin;
  person: { name: string | null; email: string | null };
  path: DevicePath;
  source: BuddySource;
  onRefused: (provider: string, reason: string) => void;
  /** Back to the AI providers, to pick another. */
  onBack: () => void;
  /** Opens buddy's chat once `shown`, the page's goodbye, is over. */
  onCreated: (agent: { agentId: string; name: string }, shown: Promise<void>) => Promise<void>;
}) {
  const useLocal = localDevice !== null;
  const loginKind = givenLoginKind(login);
  const step = useCallback(
    (action: Parameters<typeof reportBuddyStep>[0], failure?: BuddyFailure) =>
      reportBuddyStep(action, { provider, path, source, loginKind, failure }),
    [provider, path, source, loginKind],
  );
  const refuse = useCallback((reason: string) => onRefused(provider, reason), [onRefused, provider]);
  const controller = localDevice?.snapshot?.selected ?? snapshot?.controller ?? null;
  const machine = snapshot?.machine ?? null;
  const up = useLocal ? localDeviceReady(controller) : deviceReady(snapshot);
  useTabTitle(!up);
  const providerReady = signedIn(controller, provider);
  const deviceName = controller?.name ?? "Switch Cloud";
  const [operation, setOperation] = useState<string | null>(null);
  const [signInId, setSignInId] = useState<string | null>(null);
  const [signInState, setSignInState] = useState<BrowserSignInState>({ state: "starting" });
  const [given, setGiven] = useState(false);
  const [creating, setCreating] = useState(false);
  const [done, setDone] = useState(false);
  const [leaving, setLeaving] = useState(false);
  // buddy's chat opens next: what it needs fetched now, it opens without a wait.
  useEffect(() => {
    void import("../chats/ChatsPage");
  }, []);
  const [error, setError] = useState<string | null>(null);
  const [long, setLong] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const woken = useRef(false);
  const giving = useRef(false);
  const created = useRef(false);

  useEffect(() => {
    const timer = setTimeout(() => setLong(true), LONG_SETUP_MS);
    return () => clearTimeout(timer);
  }, []);
  const reported = useRef({ ready: false, long: false, given: false, deviceError: null as string | null });
  useEffect(() => {
    if (long && !reported.current.long) {
      reported.current.long = true;
      step("long_setup");
    }
  }, [long, step]);

  // A cloud device that is asleep, that its owner stopped, or that was put
  // away, is started again. A start the server refuses shows its reason; Try
  // again asks again.
  useEffect(() => {
    if (useLocal || !machine || woken.current) return;
    const putAway = machine.desired_state === "retained" && !machine.stopped_by_admin;
    if (!needsWaking(machine) && !putAway) return;
    woken.current = true;
    (putAway
      ? managementClient.cloudMachineLifecycle(machine.machine_id, "start", machine.revision)
      : wakeCloudMachine(machine)
    )
      .then(() => refresh())
      .catch((caught: unknown) => {
        step("device_failed", buddyFailure(caught));
        setError(message(caught, `${deviceName} could not be started.`));
      });
  }, [useLocal, machine, refresh, deviceName, attempt, step]);

  useEffect(() => {
    if (!up || reported.current.ready) return;
    reported.current.ready = true;
    step("device_ready");
  }, [up, step]);

  // Once it runs, it is given the login, sealed to its own key here.
  useEffect(() => {
    if (!up || !controller || providerReady || given || giving.current) return;
    if (login === null) {
      step("login_failed", "login_expired");
      refuse(`${name} is no longer signed in on ${deviceName}. Sign in again.`);
      return;
    }
    giving.current = true;
    if (login === "browser") {
      browserSignInHost(controller, provider)
        .start()
        .then((id) => {
          setSignInId(id);
          setGiven(true);
        })
        .catch((caught: unknown) =>
          refuse(message(caught, `${name} could not be signed in on ${deviceName}.`)),
        )
        .finally(() => {
          giving.current = false;
        });
      return;
    }
    giveMachineLogin(controller, provider, login)
      .then((id) => {
        setOperation(id);
        setGiven(true);
      })
      .catch((caught: unknown) => {
        step(
          "login_failed",
          !window.isSecureContext
            ? "https_required"
            : !controller.public_key
              ? "device_not_ready"
              : buddyFailure(caught),
        );
        refuse(message(caught, `${name} could not be given to ${deviceName}.`));
      })
      .finally(() => {
        giving.current = false;
      });
  }, [up, controller, providerReady, given, login, provider, name, deviceName, refuse, step]);

  // How the device took the login up.
  useEffect(() => {
    if (operation === null || !controller) return;
    let stopped = false;
    const timer = setInterval(() => {
      void loginOutcome(controller.id, operation).then(
        (outcome) => {
          if (stopped || outcome.state === "pending") return;
          setOperation(null);
          if (outcome.state === "failed") {
            step(
              "login_failed",
              outcome.message === LOGIN_NOT_TAKEN_UP ? "login_timeout" : "login_refused",
            );
            refuse(outcome.message);
          } else refresh();
        },
        () => {},
      );
    }, 1500);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [operation, controller, refuse, refresh, step]);

  // Where the browser sign-in on the device stands, until it ends.
  useEffect(() => {
    if (signInId === null || !controller) return;
    const host = browserSignInHost(controller, provider);
    let stopped = false;
    const timer = setInterval(() => {
      void host.read(signInId).then(
        (state) => {
          if (stopped) return;
          setSignInState(state);
          if (state.state === "failed") {
            setSignInId(null);
            refuse(state.message);
          } else if (state.state === "succeeded") {
            setSignInId(null);
            refresh();
          }
        },
        () => {},
      );
    }, 1500);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [signInId, controller, provider, refuse, refresh]);

  // A login it took but cannot sign in with.
  const problem = given && operation === null ? loginProblem(controller, provider, name) : null;
  useEffect(() => {
    if (!problem) return;
    step("login_failed", "login_expired");
    refuse(problem);
  }, [problem, refuse, step]);

  // The login it was given now signs it in.
  useEffect(() => {
    if (!given || !providerReady || reported.current.given) return;
    reported.current.given = true;
    step("login_given");
  }, [given, providerReady, step]);

  // Signed in: switch-buddy is made there, and its Welcome chat opens.
  useEffect(() => {
    if (!up || !providerReady || !controller || created.current) return;
    created.current = true;
    setCreating(true);
    setError(null);
    createBuddy({ controllerId: controller.id, provider, person })
      // Made: buddy says it is ready, then the page leaves for its chat.
      .then(async (agent) => {
        step("created");
        setDone(true);
        // Its chat is made meanwhile, and opens once buddy has said so and the page has faded.
        await onCreated(
          agent,
          pause(READY_SHOWN_MS)
            .then(() => setLeaving(true))
            .then(() => pause(LEAVING_MS)),
        );
      })
      .catch((caught: unknown) => {
        step("create_failed", createFailure(caught));
        created.current = false;
        setCreating(false);
        setDone(false);
        setLeaving(false);
        setError(message(caught, "switch-buddy could not be created."));
      });
    // `attempt` lets Try again run it once more.
  }, [up, providerReady, controller, provider, person, onCreated, attempt, step]);

  const stage = !up ? 0 : !providerReady ? 1 : 2;
  const stoppedByAdmin = !useLocal && machine?.stopped_by_admin === true;
  const deviceError = stoppedByAdmin
    ? `A Switch administrator stopped ${deviceName}. Contact them to have it released.`
    : !useLocal && machine?.state === "error"
      ? (machine.error ?? `${deviceName} did not start.`)
      : null;
  const stageLabel = useLocal ? "Getting your device ready" : `Getting ${deviceName} ready`;
  useEffect(() => {
    if (deviceError === reported.current.deviceError) return;
    reported.current.deviceError = deviceError;
    if (deviceError !== null)
      step("device_failed", stoppedByAdmin ? "device_stopped_by_admin" : "device_error");
  }, [deviceError, stoppedByAdmin, step]);

  const waitingToStart = !deviceError && !error && !readError && login === "browser" && !up;
  const takingLong = !deviceError && !error && !readError && !waitingToStart && long;
  const signInTurn = buddySignInTurn(signInId === null ? null : signInState);
  const lines = buddySetupLines({
    done,
    deviceName,
    providerName: name,
    account,
    signIn: signInTurn,
    waitingToStart,
    takingLong,
  });

  return (
    <BuddyFrame
      intro={null}
      step={done ? "ready" : "setup"}
      title="Setting up switch-buddy"
      lines={lines}
      carriedLineId={null}
      lastLineId={null}
      cardDelay={0}
      exit={exit}
      actions={
        <>
          {!creating && !done && (
            <Button
              variant="outline"
              onClick={() => {
                step("back");
                onBack();
              }}
            >
              Back
            </Button>
          )}
          {deviceError && !stoppedByAdmin ? (
            <Button
              onClick={() => {
                step("device_retry");
                setError(null);
                managementClient.cloudMachineLifecycle(machine!.machine_id, "retry", machine!.revision)
                  .then(() => refresh())
                  .catch((caught: unknown) =>
                    setError(message(caught, `${deviceName} could not be started again.`)),
                  );
              }}
            >
              Try again
            </Button>
          ) : error && !creating ? (
            <Button
              onClick={() => {
                step("try_again");
                woken.current = false;
                setError(null);
                setAttempt((count) => count + 1);
              }}
            >
              Try again
            </Button>
          ) : null}
        </>
      }
      leaving={leaving}
    >
      {done ? null : (
        <div className="flex flex-col gap-5">
          <SetupChecklist
            title="Setting up switch-buddy…"
            showTitle={false}
            stages={buddySetupStages({
              deviceLabel: stageLabel,
              providerName: name,
              stage,
              yourTurn: signInTurn === "copy-code" || signInTurn === "sign-in",
            })}
            note={null}
          />
          {signInId !== null && (
            <div className="border-t border-black/10 pt-5 dark:border-white/10">
              <QueryClientProvider client={providersQueryClient}>
                <BrowserSignInPanel
                  key={signInId}
                  machineName={deviceName}
                  provider={provider}
                  providerName={name}
                  account={account}
                  state={signInState}
                  sendCode={(code) => managementClient.sendSignInCode(signInId, code)}
                  openPage={null}
                  failureText={failureText}
                  centered
                />
              </QueryClientProvider>
            </div>
          )}
          {deviceError && <Alert>{deviceError}</Alert>}
          {error && <Alert>{error}</Alert>}
          {readError && !deviceError && !error && <Alert>{readError}</Alert>}
        </div>
      )}
    </BuddyFrame>
  );
}
