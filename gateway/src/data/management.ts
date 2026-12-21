// What the dashboard makes of agent management, on top of the library's
// ManagementClient (`managementClient` in ./clients): providers as the forms
// offer them, where an operation sent to a device stands, a device's logins and
// browser sign-in, updating a Switch Cloud device, and the commands that
// install and enroll a machine.

import type { BrowserSignInState } from "@switch-console/chat-ui/contracts/machine-logins";
import { browserSignInState } from "@switch-console/chat-ui/model/browser-sign-in";
import type { ListedLogin } from "@switch-console/chat-ui/model/box-model-logins";
import type { CloudUpdateRequest } from "@switch-console/switch-client/contracts/cloud-machines";
import { type CloudUpdateOutcome, updateRefusal } from "@switch-console/chat-ui/model/cloud-update";
import {
  noProviderSupport,
  type ProviderSupport,
  providerSupportFromServer,
} from "@switch-console/chat-ui/model/provider-catalogue";
import type { Provider, ProviderInfo } from "@switch-console/switch-client/contracts/management";
import { managementClient } from "./clients";
import { ManagementApiError } from "./gatewayCall";

export const MAX_MACHINE_NAME = 200;
export const MAX_MACHINE_DESCRIPTION = 500;

/** The provider's label, or its id when the server does not list it. */
export function providerLabel(providers: ProviderInfo[], provider: Provider): string {
  return providers.find((p) => p.id === provider)?.label ?? provider;
}

/** What Switch can do for `provider` beyond running it, as `providers` says: none where it doesn't name it. */
export function providerSupport(providers: readonly ProviderInfo[], provider: Provider): ProviderSupport {
  const info = providers.find((p) => p.id === provider);
  return info ? providerSupportFromServer(info) : noProviderSupport(provider);
}

/**
 * Whether the provider reviews each action itself, so an agent of it can run
 * in auto mode, as the server's providers list says (`supports_auto_mode`).
 * One the list does not name (its flag is off, or the list is still loading)
 * is taken to, as most providers do.
 */
export function providerHasAutoMode(provider: ProviderInfo | null | undefined): boolean {
  return provider?.supports_auto_mode ?? true;
}

/**
 * Whether auto mode on the provider runs commands unreviewed, so a new agent
 * starts with it off (`new_agent_auto_mode` false, as for OpenCode and Factory
 * Droid). False for one with no auto mode, and for one the list does not name.
 */
export function providerAutoModeUnreviewed(provider: ProviderInfo | null | undefined): boolean {
  return provider ? provider.supports_auto_mode && !provider.new_agent_auto_mode : false;
}

/**
 * Whether a new agent of the provider starts with bypass permissions on, as
 * the server's providers list says (`new_agent_auto_approve`: Cursor alone),
 * or, placed on a Switch Cloud machine (`cloud`),
 * `new_agent_auto_approve_on_cloud` (Pi). False for one the list does not name.
 */
export function providerNewAgentAutoApprove(
  provider: ProviderInfo | null | undefined,
  cloud = false,
): boolean {
  if (!provider) return false;
  return provider.new_agent_auto_approve || (cloud && (provider.new_agent_auto_approve_on_cloud ?? false));
}

/** Where an operation sent to a device stands: still being worked on, done, or why not. */
export type OperationOutcome =
  | { state: "pending" }
  | { state: "succeeded" }
  | { state: "failed"; message: string; code?: string };

/**
 * How the device took up an operation, by its id, among those sent to it:
 * the device's own reason for one that failed, else `words` for one that ran
 * out of time (`expired`) or failed saying nothing (`failed`).
 */
export async function operationOutcome(
  controllerId: string,
  operationId: string,
  words: { expired: string; failed: string },
): Promise<OperationOutcome> {
  const listed = await managementClient.operations(controllerId);
  const found = listed.find((operation) => operation.id === operationId);
  if (!found || found.state === "pending" || found.state === "claimed") return { state: "pending" };
  const error = found.result?.error as { message?: string; code?: unknown } | undefined;
  if (found.state === "succeeded" && !error) return { state: "succeeded" };
  return {
    state: "failed",
    message: error?.message ?? (found.state === "expired" ? words.expired : words.failed),
    ...(typeof error?.code === "string" ? { code: error.code } : {}),
  };
}

/**
 * The logins Switch holds for the device (`GET …/provider-logins`): each
 * provider's own and, on a Switch Cloud box, its box model logins
 * (`model:<model provider>`), with each one's revision and when it was last
 * given. Never what they hold.
 */
export async function fetchListedLogins(controllerId: string): Promise<ListedLogin[]> {
  return (await managementClient.providerLogins(controllerId)).map((login) => ({
    provider: login.provider,
    revision: login.revision,
    updatedAt: login.updated_at ?? null,
  }));
}

/** Where a browser sign-in on the device stands, by its operation's id. */
export async function browserSignIn(
  controllerId: string,
  operationId: string,
  words: { expired: string; cancelled: string; failed: string },
): Promise<BrowserSignInState> {
  const listed = await managementClient.operations(controllerId);
  return browserSignInState(
    listed.find((operation) => operation.id === operationId),
    words,
  );
}

/** The refusals the update route answers with: not the owner (404, as the lifecycle route), nothing to install,
 *  already under way, and too many today or across Switch Cloud at once. */
const UPDATE_REFUSAL_STATUSES = new Set([403, 404, 409, 429]);

/**
 * Ask for the caller's cloud device to be updated now, or once its agents
 * finish. A refusal comes back by name, for the page to say in a sentence;
 * any other failure is thrown.
 */
export async function updateCloudMachine(
  machineId: string,
  request: CloudUpdateRequest,
): Promise<CloudUpdateOutcome> {
  try {
    const answer = await managementClient.updateCloudMachine(machineId, request);
    return { kind: "started", version: answer.version, downgraded: answer.downgraded };
  } catch (error) {
    if (error instanceof ManagementApiError && UPDATE_REFUSAL_STATUSES.has(error.status))
      return { kind: "refused", refusal: updateRefusal(error.status, error.code === "http_error" ? null : error.code) };
    throw error;
  }
}

/** One word for a POSIX shell: as it is when nothing in it is special, else single-quoted. */
export function shellQuote(value: string): string {
  if (/^[A-Za-z0-9_@%+=:,./-]+$/.test(value)) return value;
  return `'${value.replaceAll("'", "'\\''")}'`;
}

/** The enroll options for a machine's name and description, when given (blank is left out: the name then defaults to the host name). */
function machineWords(machine: { name: string; description: string }): string[] {
  const words: string[] = [];
  const name = machine.name.trim();
  const description = machine.description.trim();
  if (name) words.push("--name", name);
  if (description) words.push("--description", description);
  return words;
}

/**
 * The controller's installer, as published on the default branch: it finds the
 * newest `switch-agent-controller` release and installs it with npm.
 */
export const CONTROLLER_INSTALL_SCRIPT_URL =
  "https://raw.githubusercontent.com/sandbox-quantum/switch/main/console/packages/agent-controller/install.sh";

/** The one command that installs the controller, enrolls the machine with a fresh code and starts it as a service. */
export function installCommand(
  server: string,
  code: string,
  machine: { name: string; description: string },
): string {
  const options = ["--server", server, "--code", code, ...machineWords(machine)];
  return `curl -fsSL ${CONTROLLER_INSTALL_SCRIPT_URL} | sh -s -- ${options.map(shellQuote).join(" ")}`;
}

/** The command a user runs on a machine where the controller is installed already, to enroll it with a fresh code. */
export function enrollCommand(
  server: string,
  code: string,
  machine: { name: string; description: string },
): string {
  const words = ["switch-agent-controller", "enroll", "--server", server, "--code", code, ...machineWords(machine)];
  return words.map(shellQuote).join(" ");
}
