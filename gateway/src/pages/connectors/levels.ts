import type { ConnectLevel } from "@switch-console/chat-ui/components/connect-level-choice";
import type { ServiceConnection } from "../../data/api";
import { type FeatureFlags, GOOGLE_SPLIT_CONNECTORS } from "../../data/featureFlags";
import { isConnected } from "./connectorProfile";

/** The levels a person picks between before connecting `connection`, lowest
 * first: what it offers, while the deployment has levels on. Empty or one
 * level leaves nothing to pick, and a sign-in asks for the highest. */
export function connectLevels(
  connection: Pick<ServiceConnection, "connect_levels">,
  features: FeatureFlags,
): ConnectLevel[] {
  if (!features[GOOGLE_SPLIT_CONNECTORS]) return [];
  return connection.connect_levels ?? [];
}

/** Whether the catalogue lists `connection`: one other connectors replace
 * is listed only while the person still has it connected. */
export function listed(connection: Pick<ServiceConnection, "replaced_by" | "status">): boolean {
  return (connection.replaced_by ?? []).length === 0 || isConnected(connection);
}
