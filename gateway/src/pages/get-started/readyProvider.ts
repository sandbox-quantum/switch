import { useQuery } from "@tanstack/react-query";
import { useAuth } from "../../data/AuthContext";
import { buddySetupOffered } from "../../data/capabilities";
import type {
  Controller,
  ManagedAgent,
  ProviderInfo,
} from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";
import { useOwnManagedAgents } from "./buddyPresence";
import { fetchHostedMachines } from "./onboarding";

/**
 * Which signed-in provider to offer first when the person's own agents don't
 * say: a preference, not which providers Switch Cloud runs (each provider's
 * `cloud` says that). One not named comes after these, in the order Switch
 * lists it.
 */
const OFFER_FIRST: readonly string[] = ["claude", "codex", "opencode", "cursor", "antigravity"];

/** A provider the device reports installed and signed in. */
export function signedIn(controller: Controller | null, provider: string): boolean {
  return (controller?.status?.providers ?? []).some(
    (each) => each.provider === provider && each.installed && each.auth === "ok",
  );
}

/** The query of what the person's Switch Cloud device reports, read without claiming or waking it. */
export const CLOUD_DEVICE_REPORT_QUERY_KEY = ["cloud-device-report"] as const;

/** What `useReadyProvider` reads about the person's Switch Cloud device. */
export interface CloudDeviceReport {
  /** Whether they have a Switch Cloud device in this workspace. */
  hasDevice: boolean;
  /** Its controller; null before it has enrolled. */
  controller: Controller | null;
  /** The providers Switch runs, in the order it offers them. */
  providers: ProviderInfo[];
}

async function fetchCloudDeviceReport(): Promise<CloudDeviceReport> {
  const hosted = await fetchHostedMachines();
  const machine = hosted.machines[0] ?? null;
  if (machine === null) return { hasDevice: false, controller: null, providers: [] };
  const [controllers, providers] = await Promise.all([managementClient.controllers(), managementClient.providers()]);
  return {
    hasDevice: true,
    controller: controllers.find((each) => each.id === machine.controller_id) ?? null,
    providers,
  };
}

/**
 * The provider to offer to start switch-buddy with:
 * - `loading`: the device or the person's agents are being read.
 * - `ready`: `provider` is signed in on their Switch Cloud device.
 * - `none`: nothing is signed in there, they have no Switch Cloud device, or
 *   Switch does not offer buddy setup here.
 * - `unknown`: the device could not be read, or has not reported yet. Never
 *   offer a provider then; send them to Get started to choose one.
 */
export type ReadyProviderState = "loading" | "ready" | "none" | "unknown";

export interface ReadyProvider {
  state: ReadyProviderState;
  /** The provider when `state` is `ready`, with its name as Switch lists it; null otherwise. */
  provider: { id: string; label: string } | null;
}

/**
 * The provider to offer from what the device last reported. A device that is
 * asleep still has its last report, and its logins with it. Of several signed
 * in: the one the person's own agents on that device used most recently (the
 * last one changed), then `OFFER_FIRST`, then the order Switch lists them in.
 */
export function readyProviderOf(report: CloudDeviceReport, agents: ManagedAgent[] | null): ReadyProvider {
  if (!report.hasDevice) return { state: "none", provider: null };
  const controller = report.controller;
  if (controller === null || controller.status === null) return { state: "unknown", provider: null };
  const ready = report.providers.filter((each) => signedIn(controller, each.id));
  if (ready.length === 0) return { state: "none", provider: null };

  const lastUsed = new Map<string, number>();
  for (const agent of agents ?? []) {
    if (agent.controller_id !== controller.id) continue;
    const at = Date.parse(agent.updated_at);
    if (Number.isNaN(at)) continue;
    lastUsed.set(agent.definition.provider, Math.max(lastUsed.get(agent.definition.provider) ?? at, at));
  }
  const preference = (id: string) => {
    const index = OFFER_FIRST.indexOf(id);
    return index === -1 ? OFFER_FIRST.length : index;
  };
  const [first] = ready
    .map((each, listed) => ({ each, listed }))
    .sort(
      (a, b) =>
        (lastUsed.get(b.each.id) ?? -Infinity) - (lastUsed.get(a.each.id) ?? -Infinity) ||
        preference(a.each.id) - preference(b.each.id) ||
        a.listed - b.listed,
    );
  return { state: "ready", provider: { id: first.each.id, label: first.each.label } };
}

/**
 * The AI provider already signed in on the person's Switch Cloud device, to
 * offer starting switch-buddy with in one step. Reads the device's last
 * report without claiming, starting or waking it (Get started does that).
 * Needs the react-query client `WebChatHost` provides; invalidate
 * `CLOUD_DEVICE_REPORT_QUERY_KEY` to read the device again.
 */
export function useReadyProvider(): ReadyProvider {
  const { capabilities } = useAuth();
  const offered = buddySetupOffered(capabilities);
  const device = useQuery({
    queryKey: CLOUD_DEVICE_REPORT_QUERY_KEY,
    queryFn: fetchCloudDeviceReport,
    enabled: offered,
  });
  const agents = useOwnManagedAgents(offered);
  if (!offered) return { state: "none", provider: null };
  if (device.data === undefined) {
    return device.error === null ? { state: "loading", provider: null } : { state: "unknown", provider: null };
  }
  // Their agents only order several signed-in providers: when they cannot be read, the install order does.
  if (agents.data === undefined && agents.error === null) return { state: "loading", provider: null };
  return readyProviderOf(device.data, agents.data ?? null);
}
