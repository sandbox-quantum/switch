import registered from "../../../console/packages/agent-providers/src/providers/support.json";
import type { ServedProviderSupport } from "@switch-console/chat-ui/model/provider-catalogue";
import type { AdvancedField, ProviderInfo } from "../data/management";

/** Auto mode as core's provider table has it, where a provider's is not the default. */
const AUTO_MODE: Record<string, Partial<Pick<ProviderInfo, "supports_auto_mode" | "new_agent_auto_mode">>> = {
  cursor: { supports_auto_mode: false },
  opencode: { new_agent_auto_mode: false },
};

/**
 * A provider as the server lists it: what Switch can do for it as both
 * registries hold it (support.json, which a test on each side holds its own
 * registry to), and its auto mode as core's provider table has it. A provider
 * neither registry names (a made-up one) can do nothing beyond running.
 */
export function servedProvider(id: string, label: string, advanced_fields: AdvancedField[] = []): ProviderInfo {
  const support = (registered as Record<string, Omit<ServedProviderSupport, "id">>)[id] ?? {
    login_kinds: [],
    browser_sign_in: null,
    cloud: null,
    local_sign_in: false,
  };
  return {
    ...support,
    supports_auto_mode: true,
    new_agent_auto_mode: true,
    ...AUTO_MODE[id],
    id,
    label,
    advanced_fields,
  };
}
