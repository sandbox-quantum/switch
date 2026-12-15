import {
  type ChangeProviderOption,
  ChangeProviderModal,
} from "@switch-console/chat-ui/components/change-provider-modal";
import { failureText } from "@switch-console/chat-ui/model/failures";
import { providerReadiness } from "@switch-console/chat-ui/model/provider-placement";
import { Dialog, DialogContent } from "@switch-console/chat-ui/primitives/dialog";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { closeUnlessBusy } from "../../components/closeUnlessBusy";
import type {
  ManagedAgentDefinition,
  ManagedAgentView,
} from "@switch-console/chat-ui/client/agents-client";
import { fetchProviders, type ProviderInfo } from "../../data/management";
import { providerReport, useOwnDevices } from "../ai-providers/DeviceProviders";
import { ProviderIcon } from "../get-started/ProviderIcon";

/**
 * The definition a change to `provider` makes of `current`: the model and the
 * advanced settings belonged to the old provider, so they go back to the new
 * one's defaults, and auto mode starts as a new agent on it would.
 */
export function withProvider(current: ManagedAgentDefinition, provider: ProviderInfo): ManagedAgentDefinition {
  return {
    ...current,
    provider: provider.id,
    model: null,
    advanced_config: {},
    auto_mode: provider.supports_auto_mode && provider.new_agent_auto_mode,
  };
}

/**
 * Changes the provider a managed agent runs on its device, among the ones
 * Switch runs; each says whether the device can run it, by what the device
 * last reported.
 */
export function ChangeProviderDialog({
  open,
  agentName,
  managed,
  onClose,
  save,
}: {
  open: boolean;
  agentName: string;
  managed: ManagedAgentView;
  onClose: () => void;
  /** Saves the agent's new definition, and shows it once saved. */
  save: (definition: ManagedAgentDefinition) => Promise<unknown>;
}) {
  const providers = useQuery({ queryKey: ["ai-providers", "list"], queryFn: fetchProviders, enabled: open });
  const devices = useOwnDevices();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const device = devices.data?.find((each) => each.id === managed.controller_id) ?? null;
  const current = managed.definition.provider;
  const nameOf = (id: string) => providers.data?.find((each) => each.id === id)?.label ?? id;

  const options: ChangeProviderOption[] | null =
    providers.data && devices.data
      ? providers.data.map((provider) => {
          const report = device?.status?.providers.map(providerReport).find((each) => each.provider === provider.id);
          return {
            id: provider.id,
            name: provider.label,
            icon: <ProviderIcon provider={provider.id} size={20} />,
            ...(device
              ? providerReadiness(provider.label, report)
              : { usable: false, tone: "idle" as const, line: "It runs on no device." }),
          };
        })
      : null;
  const loadError = providers.error ?? devices.error;

  const close = () => {
    setError(null);
    onClose();
  };

  return (
    <Dialog open={open} onOpenChange={closeUnlessBusy(saving, close)}>
      <DialogContent>
        <ChangeProviderModal
          agentName={agentName}
          currentProviderId={current}
          currentProviderName={nameOf(current)}
          machineName={managed.controller_kind === "ec2" ? "Switch Cloud" : (managed.controller_name ?? null)}
          options={options}
          optionsError={loadError ? failureText(loadError, "Could not read your devices and providers.") : null}
          saving={saving}
          saveError={error}
          onChange={async (providerId) => {
            const provider = providers.data?.find((each) => each.id === providerId);
            if (!provider) return;
            setSaving(true);
            setError(null);
            try {
              await save(withProvider(managed.definition, provider));
              close();
            } catch (failure) {
              setError(failureText(failure, `Could not change ${agentName}'s provider.`));
            } finally {
              setSaving(false);
            }
          }}
          onClose={close}
        />
      </DialogContent>
    </Dialog>
  );
}
