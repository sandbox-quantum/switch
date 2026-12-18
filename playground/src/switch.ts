import { AgentDirectory } from "@switch-console/switch-client/client/agent-directory";
import {
  GatewayRequestError,
  browserGateway,
} from "@switch-console/switch-client/client/browser-gateway";
import { ChatsClient } from "@switch-console/switch-client/client/chats-client";
import { SessionClient } from "@switch-console/switch-client/client/session-client";
import { CLIENT_NAME, DESIGN_ROOM_KIND } from "./config";

/** Every call the playground makes to Switch goes through these, and only these. */
export const call = browserGateway({
  base: "/gateway",
  headers: { "X-Switch-Client": CLIENT_NAME },
});

export function warn(message: string, context: Record<string, unknown>): void {
  console.warn(message, context);
}

export function isUnauthorized(error: unknown): boolean {
  return error instanceof GatewayRequestError && error.kind === "unauthorized";
}

export const session = new SessionClient({ call, isUnauthorized });
export const designs = new ChatsClient({ call, warn, roomKind: DESIGN_ROOM_KIND });
export const agents = new AgentDirectory({ call, warn });

/** A failure as one sentence a person can act on. */
export function describe(error: unknown): string {
  if (error instanceof GatewayRequestError) {
    if (error.kind === "unauthorized") return "Your session ended. Sign in again.";
    if (error.kind === "network") return `Could not reach Switch: ${error.message}`;
    return error.message;
  }
  return error instanceof Error ? error.message : String(error);
}
