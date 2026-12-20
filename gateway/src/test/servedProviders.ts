import registered from "../../../console/packages/agent-providers/src/providers/support.json";
import type { ServedProviderSupport } from "@switch-console/chat-ui/model/provider-catalogue";
import type { AdvancedField, ProviderInfo } from "@switch-console/switch-client/contracts/management";

type ServedSupportAndAutoMode = Omit<ServedProviderSupport, "id"> &
  Pick<
    ProviderInfo,
    "supports_auto_mode" | "new_agent_auto_mode" | "new_agent_auto_approve" | "new_agent_auto_approve_on_cloud"
  >;

/**
 * A provider as the server lists it: what Switch can do for it and its auto
 * mode, as both registries hold them (support.json, which a test on each side
 * holds its own registry to). A provider neither registry names (a made-up
 * one) can do nothing beyond running, and its auto mode is its own review.
 */
export function servedProvider(id: string, label: string, advanced_fields: AdvancedField[] = []): ProviderInfo {
  const support = (registered as Record<string, ServedSupportAndAutoMode>)[id] ?? {
    login_kinds: [],
    browser_sign_in: null,
    cloud: null,
    local_sign_in: false,
    supports_auto_mode: true,
    new_agent_auto_mode: true,
    new_agent_auto_approve: false,
    new_agent_auto_approve_on_cloud: false,
  };
  return {
    ...support,
    id,
    label,
    advanced_fields,
  };
}
