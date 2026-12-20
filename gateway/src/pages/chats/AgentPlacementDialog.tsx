import {
  AgentPlacementModal,
  type PlacementChange,
  type PlacementMachine,
} from "@switch-console/chat-ui/components/agent-placement-modal";
import type { Definition, ManagedAgent } from "@switch-console/switch-client/contracts/management";
import { deviceRest } from "@switch-console/chat-ui/model/cloud-machine-state";
import { failureText } from "@switch-console/switch-client/model/failures";
import { moveTargetOn, providerReadiness } from "@switch-console/chat-ui/model/provider-placement";
import { Dialog, DialogContent } from "@switch-console/chat-ui/primitives/dialog";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useNavigate } from "react-router";
import { closeUnlessBusy } from "../../components/closeUnlessBusy";
import type { ProviderInfo } from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";
import { providerReport } from "../ai-providers/DeviceProviders";
import { fetchHostedMachines } from "../get-started/onboarding";
import { ProviderIcon } from "../get-started/ProviderIcon";

const listProviders = () => managementClient.providers();

/**
 * The definition a change to `provider` makes of `current`: the model and the
 * advanced settings belonged to the old provider, so they go back to the new
 * one's defaults, and auto mode starts as a new agent on it would.
 */
export function withProvider(current: Definition, provider: ProviderInfo): Definition {
  return {
    ...current,
    provider: provider.id,
    model: null,
    advanced_config: {},
    auto_mode: provider.supports_auto_mode && provider.new_agent_auto_mode,
  };
}

/**
 * Changes the device a managed agent runs on and the AI provider it runs with.
 * Where Switch runs agents on Switch Cloud there is no other device to move
 * one to, as on New agent, so only the provider changes there.
 */
export function AgentPlacementDialog({
  open,
  agentId,
  agentName,
  managed,
  onClose,
  onSaved,
}: {
  open: boolean;
  agentId: string;
  agentName: string;
  managed: ManagedAgent;
  onClose: () => void;
  /** Shows the agent as saved. */
  onSaved: () => Promise<unknown>;
}) {
  const machinesQuery = useQuery({ queryKey: ["devices"], queryFn: () => managementClient.controllers(), enabled: open });
  const providersQuery = useQuery({ queryKey: ["ai-providers", "list"], queryFn: listProviders, enabled: open });
  const hosted = useQuery({ queryKey: ["hosted-machines"], queryFn: fetchHostedMachines, enabled: open });
  const navigate = useNavigate();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const providers = providersQuery.data;
  const onSwitchCloud = hosted.data !== undefined && (hosted.data.available || hosted.data.machines.length > 0);
  const current = managed.definition.provider;
  const offered = (providers ?? []).map((each) => ({ id: each.id, name: each.label }));
  const ownProvider = { id: current, name: offered.find((each) => each.id === current)?.name ?? current };

  const machines: PlacementMachine[] | null =
    machinesQuery.data && providers && hosted.data
      ? machinesQuery.data
          .filter((machine) => machine.state !== "revoked")
          .filter((machine) => !onSwitchCloud || machine.id === managed.controller_id)
          .map((machine) => {
            const reports = (machine.status?.providers ?? []).map(providerReport);
            const report = (id: string) => reports.find((each) => each.provider === id);
            const rest = deviceRest(machine, hosted.data.machines, Date.now());
            const target = moveTargetOn({ state: machine.state, rest, report, provider: ownProvider, offered });
            return {
              id: machine.id,
              name: machine.kind === "ec2" ? "Switch Cloud" : machine.name,
              kind: machine.kind,
              state: machine.state,
              rest,
              thisComputer: false,
              current: machine.id === managed.controller_id,
              selectable: target.selectable,
              selectabilityTone: target.tone,
              selectabilityLine: target.line,
              namesake: null,
              providers: providers.map((each) => ({
                id: each.id,
                name: each.label,
                icon: <ProviderIcon provider={each.id} size={20} />,
                ...providerReadiness(each.label, report(each.id)),
              })),
            };
          })
      : null;
  const loadError = machinesQuery.error ?? providersQuery.error ?? hosted.error;

  const close = () => {
    setError(null);
    onClose();
  };

  const save = async ({ machineId, providerId }: PlacementChange) => {
    const provider = providerId ? providers?.find((each) => each.id === providerId) : null;
    setSaving(true);
    setError(null);
    try {
      await managementClient.updateManagedAgent(agentId, {
        ...(machineId ? { controller_id: machineId } : {}),
        ...(provider ? { definition: withProvider(managed.definition, provider) } : {}),
      });
      await onSaved();
      close();
    } catch (failure) {
      setError(failureText(failure, `Could not change where ${agentName} runs.`));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={closeUnlessBusy(saving, close)}>
      <DialogContent>
        {open && (
          <AgentPlacementModal
            agentName={agentName}
            currentProviderId={current}
            workingDirectory={managed.definition.directory}
            machines={machines}
            machinesError={loadError ? failureText(loadError, "Could not read your devices and providers.") : null}
            saving={saving}
            saveError={error}
            onSave={save}
            onClose={close}
            onSetUpProviders={() => {
              close();
              navigate("/settings/ai-providers");
            }}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}
