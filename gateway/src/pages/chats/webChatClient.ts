import { browserGateway } from "@switch-console/switch-client/client/browser-gateway";
import { browserFailures } from "@switch-console/switch-client/client/browser-failures";
import { ChatsClient } from "@switch-console/switch-client/client/chats-client";
import { CLIENT_HEADER, CLIENT_NAME } from "../../data/gatewayFetch";

/** Calls a gateway route with the browser's sign-in, raising a `GatewayRequestError` for any failure. */
export const callGateway = browserGateway({
  base: "/gateway",
  headers: { [CLIENT_HEADER]: CLIENT_NAME },
});

export function warn(message: string, context: Record<string, unknown>): void {
  console.warn(message, context);
}

export const webChatsClient = new ChatsClient({ call: callGateway, warn, roomKind: null });

/** How the chat UI reads the dashboard's failures. */
export const webFailures = browserFailures(warn);
