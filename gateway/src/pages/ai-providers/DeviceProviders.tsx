import "@switch-console/chat-ui/theme.css";
import { BoxModelLoginsSection, GiveBoxModelLogin } from "@switch-console/chat-ui/components/box-model-logins";
import { GiveMachineLogin } from "@switch-console/chat-ui/components/give-machine-login";
import {
  type MachineProviderRow,
  type MachineProvidersAccess,
  type MachineProvidersHost,
  MachineProvidersTable,
} from "@switch-console/chat-ui/components/machine-providers";
import { providerAccess } from "@switch-console/chat-ui/model/cloud-machine-state";
import type { BrowserSignInHost, MachineLoginInput } from "@switch-console/chat-ui/contracts/machine-logins";
import { bedrockLoginCredential } from "@switch-console/chat-ui/model/bedrock-login";
import {
  type BoxLoginReport,
  type BoxModelLogin,
  boxLoginInUse,
  boxLoginSource,
  boxLoginTakeover,
  boxModelLogins,
  boxModelLoginsOffered,
  boxModelLoginNote,
  boxModelProviders,
  fittingBoxLogins,
  modelLoginId,
  ownLogins,
} from "@switch-console/chat-ui/model/box-model-logins";
import { browserSignInAccount } from "@switch-console/chat-ui/model/buddy-setup";
import {
  browserSignInKind,
  browserSignInOffer,
  cloudSupportOn,
  fixedVertexRegion,
  keptOnCloudDevice,
  modelKeyOn,
  type ProviderSupport,
  providerLoginKinds,
} from "@switch-console/chat-ui/model/provider-catalogue";
import { failureText } from "@switch-console/switch-client/model/failures";
import { localSignInDetail } from "@switch-console/chat-ui/components/remove-provider-login";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import type { ProviderLogin } from "@switch-console/chat-ui/model/seal-login";
import type { Tone } from "@switch-console/chat-ui/primitives/tone-pill";
import { modelKeyLoginCredential } from "@switch-console/chat-ui/model/model-key-login";
import { vertexLoginCredential } from "@switch-console/chat-ui/model/vertex-login";
import { QueryClient, useQuery, useQueryClient } from "@tanstack/react-query";
import { browserSignIn, fetchListedLogins, operationOutcome } from "../../data/management";
import type { Controller, ProviderStatus } from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";
import { absoluteTitle, formatRelative } from "../../theme/format";
import { fetchHostedMachines, giveMachineLogin } from "../get-started/onboarding";
import { ProviderIcon } from "../get-started/ProviderIcon";

const sendSignInCode = (operationId: string, code: string) => managementClient.sendSignInCode(operationId, code);

/** The queries of the AI providers views; the person's own devices are under `[...PROVIDERS_KEY, "devices"]`. */
export const PROVIDERS_KEY = ["ai-providers"] as const;

/** The AI providers views' own queries: the dashboard has no app-wide query client. */
export const providersQueryClient = new QueryClient({ defaultOptions: { queries: { retry: 1 } } });

/** How often the person's devices are read again while a view of them is open. */
export const REFRESH_MS = 5_000;

/** The person's own devices, as they last reported, removed ones left out. */
export function useOwnDevices() {
  return useQuery({
    queryKey: [...PROVIDERS_KEY, "devices"],
    queryFn: async () => (await managementClient.controllers()).filter((device) => device.state !== "revoked"),
    refetchInterval: REFRESH_MS,
  });
}

/** A device's name as people know it: Switch names a cloud device for the product. */
export function deviceName(device: Controller): string {
  return device.kind === "ec2" ? "Switch Cloud" : device.name;
}

/** The login a device is given, from what was pasted or picked in the form. */
export function providerLogin(login: MachineLoginInput): ProviderLogin {
  if (login.source === "typed") return { kind: login.kind, credential: login.credential };
  if (login.source === "model-key") return { kind: "model-key", credential: modelKeyLoginCredential(login) };
  if (login.source === "bedrock") return { kind: "bedrock", credential: bedrockLoginCredential(login) };
  if (login.source === "vertex" && login.credentials.from === "key")
    return {
      kind: "vertex",
      credential: vertexLoginCredential({
        project: login.project,
        region: login.region,
        googleCredentials: login.credentials.json,
      }),
    };
  throw new Error("A browser can't read this computer's sign-ins. Paste a key or token instead.");
}

function signIn(
  report: ProviderStatus,
  signedInWarnings: boolean,
): { tone: Tone; label: string; detail: string | null } {
  const detail = report.auth_problem ?? null;
  // A signed-in provider's is a warning about the login it uses (Kiro's stored login over its key):
  // shown only where the experimental providers that say one are on (`signedInWarnings`), so a GA
  // provider's row reads as before without them.
  if (report.auth === "ok") return { tone: "ok", label: "Signed in", detail: signedInWarnings ? detail : null };
  // A login Switch gave the device that its provider turned down.
  if (report.auth === "missing" && report.auth_source === "sealed")
    return { tone: "warning", label: "Login not accepted", detail };
  if (report.auth === "missing") return { tone: "warning", label: "Not signed in", detail };
  if (report.auth === "expired") return { tone: "warning", label: "Sign-in expired", detail };
  if (report.auth === "unconfirmed") return { tone: "warning", label: "Sign-in not confirmed", detail };
  if (detail) return { tone: "warning", label: "Sign-in could not be checked", detail };
  return { tone: "idle", label: "Checking sign-in…", detail: null };
}

/**
 * Each provider the device reported, as the table shows it. A login can be
 * given to a provider it has installed that isn't signed in and holds no
 * login from Switch: one is never replaced from here, but removed first, so
 * a new login needs no check before it takes the old one's place. `given`
 * lists the providers Switch holds a login for, which can be removed; a cloud
 * device's own Cursor or Antigravity sign-in can be too, signed out there.
 * Giving one needs the device to keep a key to seal it to. Whether the device
 * can be reached now is the table's `access`. `signedInWarnings`: a signed-in
 * provider's row also says what the device said of the login it uses, as it
 * does with the `additional_agent_providers` flag on. `boxLogins`: a Switch
 * Cloud box's model logins, where it is offered them: a provider with no
 * login of its own that one fits says it uses it, and can still be given
 * its own, which comes first.
 */
export function providerRows(
  device: Controller,
  label: (provider: string) => string,
  support: (provider: string) => ProviderSupport,
  given: readonly string[] = [],
  signedInWarnings = false,
  boxLogins: readonly BoxModelLogin[] = [],
): MachineProviderRow[] {
  const cloud = device.kind === "ec2";
  return (device.status?.providers ?? []).map((report) => {
    const can = support(report.provider);
    // Cursor's or Antigravity's sign-in a cloud device keeps itself: removed by signing it out there.
    // Not a box model login it runs on, which signing out there leaves in place.
    const keptOnDevice = cloud && keptOnCloudDevice(can) && report.auth === "ok" && report.auth_source === "local";
    // The box login the device reported it runs on, past one it refused; the first that fits until it has.
    const boxLogin = cloud
      ? boxLoginInUse(fittingBoxLogins(can, boxLogins, given.includes(report.provider)), null, boxLoginReport(report))
      : null;
    const onBoxLogin =
      boxLogin !== null && report.installed && report.auth === "ok" && report.auth_source !== "local";
    return {
      provider: report.provider,
      name: label(report.provider),
      icon: <ProviderIcon provider={report.provider} size={14} />,
      installed: report.installed,
      version: report.version,
      signIn: signIn(report, signedInWarnings),
      source:
        report.installed && report.auth === "ok" && report.auth_source
          ? report.auth_source === "sealed"
            ? "Given through Switch"
            : "On the device"
          : null,
      ...(report.installed && report.auth === "ok" && report.auth_source === "local" && !keptOnDevice
        ? { sourceDetail: localSignInDetail(deviceName(device)) }
        : {}),
      ...(onBoxLogin ? boxLoginSource(boxLogin) : {}),
      checked: report.checked_at
        ? {
            label: formatRelative(report.checked_at),
            title: absoluteTitle(report.checked_at),
            at: report.checked_at,
          }
        : null,
      canGive:
        report.installed &&
        (report.auth !== "ok" || onBoxLogin) &&
        !given.includes(report.provider) &&
        Boolean(device.public_key) &&
        (browserSignInOffer(can, cloud, device.browser_sign_in).kind !== null ||
          providerLoginKinds(can, false, cloud).length > 0),
      givesOwnLogin: onBoxLogin,
      // Not installed too: a CLI installed since is found at once rather than at the next check.
      canRecheck: true,
      canRemove: given.includes(report.provider) || (report.installed && keptOnDevice),
      // Its own login removed, a box login that fits takes over.
      takeover: cloud ? boxLoginTakeover(can, boxLogins) : null,
      removesGivenOnly: given.includes(report.provider) && keptOnDevice,
    };
  });
}

/** What a device reported of a provider, as far as box model logins go. */
export function boxLoginReport(report: ProviderStatus): BoxLoginReport {
  return {
    signedIn: report.installed && report.auth === "ok",
    installed: report.installed,
    boxModelLogin: report.box_model_login,
  };
}

/** Whether this page can give `provider` a login: a browser sign-in, or what can be pasted or picked here, that the device takes. */
export function loginOffered(provider: ProviderSupport, cloud = false): boolean {
  return browserSignInKind(provider, cloud) !== null || providerLoginKinds(provider, false, cloud).length > 0;
}

/** A provider as a device last reported it: ready, or why not, in a few words. */
export function providerReport(report: ProviderStatus) {
  const problem = !report.installed
    ? "not installed"
    : report.auth === "ok"
      ? null
      : report.auth === "missing"
        ? "not signed in"
        : report.auth === "expired"
          ? "sign-in expired"
          : report.auth === "unconfirmed"
            ? "sign-in not confirmed"
            : report.auth_problem
            ? "sign-in could not be checked"
            : "sign-in not checked yet";
  return {
    provider: report.provider,
    ready: problem === null,
    problem,
    ...(report.box_model_login ? { boxModelLogin: report.box_model_login } : {}),
  };
}

/** Runs a browser sign-in for `provider` on the device: started there, followed and finished here. */
export function browserSignInHost(device: Controller, provider: string): BrowserSignInHost {
  const name = deviceName(device);
  return {
    start: async (options) => (await managementClient.startBrowserSignIn(device.id, provider, options)).id,
    read: (operationId) =>
      browserSignIn(device.id, operationId, {
        expired: `${name} did not finish the sign-in in time. Start it again.`,
        cancelled: "A newer sign-in replaced this one.",
        failed: `${name} could not sign in.`,
      }),
    sendCode: sendSignInCode,
    openPage: null,
  };
}

/** `host`, starting its browser sign-in only once `ready` lets it. */
function readyFirst(host: BrowserSignInHost, ready: () => Promise<void>): BrowserSignInHost {
  return {
    ...host,
    start: async (options) => {
      await ready();
      return host.start(options);
    },
  };
}

/**
 * Gives the device a login for `provider`: signed in through a browser on
 * the device itself where it can be (first), or sealed in this browser for
 * the device alone; and says whether the provider signs in with it there.
 * Nothing for a provider this page cannot give a login.
 */
export function DeviceLoginForm({
  device,
  provider,
  providerName,
  support,
  onClose,
  ready,
}: {
  device: Controller;
  provider: string;
  providerName: string;
  /** What Switch can do for the provider, as the server's providers list says. */
  support: ProviderSupport;
  onClose: () => void;
  /** Awaited before anything is sent to the device: Switch Cloud stopped is started first, after asking. */
  ready: () => Promise<void>;
}) {
  const here = cloudSupportOn(support, { antigravityVertex: device.antigravity_vertex });
  const { kind: browser, note: browserNote } = browserSignInOffer(here, device.kind === "ec2", device.browser_sign_in);
  // A cloud box takes only the pasted logins its provider gateway fronts (Codex: an OpenAI API key).
  const pasted = providerLoginKinds(here, false, device.kind === "ec2");
  if (!browser && pasted.length === 0) return null;
  const name = deviceName(device);
  return (
    <GiveMachineLogin
      machineName={name}
      provider={provider}
      providerName={providerName}
      account={browserSignInAccount(here, providerName)}
      kinds={browser ? [browser, ...pasted] : pasted}
      modelKey={modelKeyOn(here, device.kind === "ec2")}
      vertexRegion={fixedVertexRegion(provider, device.kind === "ec2")}
      thisComputer={false}
      browser={browser ? readyFirst(browserSignInHost(device, provider), ready) : null}
      browserNote={browserNote}
      queryKey={PROVIDERS_KEY}
      give={async (login) => {
        await ready();
        return giveMachineLogin(device, provider, providerLogin(login));
      }}
      outcome={(operationId) =>
        operationOutcome(device.id, operationId, {
          expired: `${name} did not take the login up in time. Try again.`,
          failed: `${name} could not sign in with that login.`,
        })
      }
      withdraw={() => managementClient.removeProviderLogin(device.id, provider)}
      failureText={failureText}
      sealing={null}
      onClose={onClose}
    />
  );
}

/**
 * A device's AI providers, as Switch Console shows a machine's: whether each
 * is installed and signed in, with Sign in (sealed in this browser for the
 * device alone), Recheck, and Remove for a login Switch gave it. Needs
 * `providersQueryClient` above it. `signedInWarnings`: as `providerRows`.
 * `additionalProviders`: the server's `additional_agent_providers` flag,
 * with which a Switch Cloud box that takes them also lists its model logins,
 * for the providers it runs of those the server offers (`offered`).
 */
export function DeviceProviders({
  device,
  label,
  support,
  signedInWarnings = false,
  additionalProviders = false,
  offered = [],
}: {
  device: Controller;
  label: (provider: string) => string;
  support: (provider: string) => ProviderSupport;
  signedInWarnings?: boolean;
  additionalProviders?: boolean;
  offered?: readonly string[];
}) {
  const name = deviceName(device);
  // What this device can do for each provider, as its controller reported.
  const supportHere = (provider: string) =>
    cloudSupportOn(support(provider), { antigravityVertex: device.antigravity_vertex });
  // Read with the devices, so a login given or removed shows here at the next read.
  const listed = useQuery({
    queryKey: [...PROVIDERS_KEY, "given-logins", device.id],
    queryFn: () => fetchListedLogins(device.id),
    refetchInterval: REFRESH_MS,
  });
  const given = ownLogins(listed.data ?? []);
  const modelLogins = boxModelLoginsOffered({
    flag: additionalProviders,
    cloud: device.kind === "ec2",
    takesModelLogins: device.model_logins,
  });
  const boxLogins = modelLogins ? boxModelLogins(listed.data ?? []) : [];
  const access = useDeviceAccess(device);
  const host: MachineProvidersHost = {
    queryKey: PROVIDERS_KEY,
    recheck: async (provider) =>
      (
        await managementClient.createOperation({
          controller_id: device.id,
          agent_id: null,
          kind: "provider.recheck",
          params: { provider },
        })
      ).id,
    recheckOutcome: (operationId) =>
      operationOutcome(device.id, operationId, {
        expired: `${name} did not check the provider in time. Is it online?`,
        failed: `${name} could not check the provider.`,
      }),
    giveLogin: (provider, onClose, ready) => (
      <DeviceLoginForm
        device={device}
        provider={provider}
        providerName={label(provider)}
        support={support(provider)}
        onClose={onClose}
        ready={ready}
      />
    ),
    removeLogin: (provider) => managementClient.removeProviderLogin(device.id, provider),
    failureText,
  };
  const missing = (device.status?.providers ?? []).some((report) => !report.installed);
  return (
    <div className={SHARED_UI_CLASS}>
      <MachineProvidersTable
        machineName={name}
        rows={providerRows(device, label, supportHere, given, signedInWarnings, boxLogins)}
        host={host}
        access={access}
      />
      {modelLogins && (
        <DeviceModelLogins
          device={device}
          logins={listed.data && boxLogins}
          error={listed.error}
          label={label}
          support={supportHere}
          given={given}
          offered={offered}
          access={access}
        />
      )}
      {missing && (
        <p className="mt-2 text-[12px] text-[var(--fg-dim)]">
          Switch can't install a provider on {name}: install its CLI there, then recheck it here.
        </p>
      )}
    </div>
  );
}

/**
 * A Switch Cloud box's model logins: listed, added with the model provider
 * key form (sealed in this browser for the box alone, under the model
 * provider's box login id, once it can be reached: `access`), and removed after a confirmation naming the
 * providers that used it, of those the server offers.
 */
function DeviceModelLogins({
  device,
  logins,
  error,
  label,
  support,
  given,
  offered,
  access,
}: {
  device: Controller;
  logins: BoxModelLogin[] | undefined;
  error: unknown;
  label: (provider: string) => string;
  support: (provider: string) => ProviderSupport;
  given: readonly string[];
  offered: readonly string[];
  access: MachineProvidersAccess;
}) {
  const name = deviceName(device);
  const candidates = offered.map((id) => {
    const report = device.status?.providers.find((entry) => entry.provider === id);
    return {
      id,
      name: label(id),
      support: support(id),
      ownLogin: given.includes(id),
      report: report ? boxLoginReport(report) : null,
    };
  });
  // None until the server's providers are read: the form is offered once there is one to give.
  const modelProviders = boxModelProviders(candidates.map((candidate) => candidate.support));
  return (
    <BoxModelLoginsSection
      machineName={name}
      logins={logins}
      error={error}
      candidates={candidates}
      modelProviders={modelProviders}
      access={access}
      acceptsLogins={Boolean(device.public_key)}
      queryKey={PROVIDERS_KEY}
      addForm={(onClose, ready) => (
        <GiveBoxModelLogin
          machineName={name}
          modelProviders={modelProviders}
          note={boxModelLoginNote(candidates.map((candidate) => candidate.support))}
          queryKey={PROVIDERS_KEY}
          give={async (login) => {
            await ready();
            return giveMachineLogin(device, modelLoginId(login.provider), {
              kind: "model-key",
              credential: modelKeyLoginCredential(login),
            });
          }}
          outcome={(operationId) =>
            operationOutcome(device.id, operationId, {
              expired: `${name} did not take the login up in time. Try again.`,
              failed: `${name} could not take that login.`,
            })
          }
          withdraw={(provider) => managementClient.removeProviderLogin(device.id, modelLoginId(provider))}
          failureText={failureText}
          sealing={null}
          onClose={onClose}
        />
      )}
      remove={(provider) => managementClient.removeProviderLogin(device.id, modelLoginId(provider))}
      failureText={failureText}
    />
  );
}

/**
 * What Sign in and Recheck take on `device` now: at once when it is online;
 * Switch Cloud asleep wakes for them, and one its owner stopped is started
 * first, after asking. Read again while it is not online, so the table
 * follows it back.
 */
function useDeviceAccess(device: Controller): MachineProvidersAccess {
  const queryClient = useQueryClient();
  const online = device.state === "online";
  const cloud = device.kind === "ec2";
  const hosted = useQuery({
    queryKey: [...PROVIDERS_KEY, "hosted"],
    queryFn: fetchHostedMachines,
    enabled: cloud,
    refetchInterval: online ? false : REFRESH_MS,
  });
  const machine = cloud ? hosted.data?.machines.find((found) => found.controller_id === device.id) : undefined;
  const access = providerAccess(online, machine, Date.now());
  if (access.kind !== "start") return access;
  if (machine === undefined) return { kind: "offline" };
  return {
    kind: "start",
    start: async () => {
      await managementClient.cloudMachineLifecycle(machine.machine_id, "start", machine.revision);
      await queryClient.invalidateQueries({ queryKey: PROVIDERS_KEY });
    },
  };
}
