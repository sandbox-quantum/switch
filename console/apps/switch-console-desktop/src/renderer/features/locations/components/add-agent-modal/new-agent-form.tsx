import { policyHasDeadRule } from '@switch-console/chat-ui/components/addressing-policy-editor';
import {
  NewAgentFooter,
  NewAgentHeader,
  RunLocationField,
  type RunLocationEntry,
  type RunLocationIconKind,
  RunLocationLine,
} from '@switch-console/chat-ui/components/new-agent-form';
import { newAgentMessage } from '@switch-console/chat-ui/model/ask-buddy-messages';
import { MODEL_LOGIN_CONFIG_KEY } from '@switch-console/chat-ui/model/box-model-logins';
import type { ModelProvider } from '@switch-console/chat-ui/model/model-key-login';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { DialogContentArea } from '@switch-console/chat-ui/primitives/dialog';
import { Field, FieldLabel } from '@switch-console/chat-ui/primitives/field';
import { Input } from '@switch-console/chat-ui/primitives/input';
import type { RepoAgentAttributes } from '@switch-console/core/agents/plugins';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { observer } from 'mobx-react-lite';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { isMachineAsleep } from '@renderer/features/cloud-agents/cloud-machine-state';
import { useCloudMachines } from '@renderer/features/cloud-agents/use-cloud-agents';
import { useEverySecond } from '@renderer/features/cloud-agents/use-every-second';
import { defaultRunPlace } from '@renderer/features/locations/run-place';
import { agentsStore } from '@renderer/features/locations/stores/agents-store';
import { getLocationManagerStore } from '@renderer/features/locations/stores/location-selectors';
import {
  MANAGED_AGENTS_KEY,
  refreshEvery,
} from '@renderer/features/managed-agents/use-managed-agents';
import { useUserChangesLive } from '@renderer/features/managed-agents/use-user-changes';
import { HostReachabilityNotice } from '@renderer/features/remote-hosts/host-reachability-notice';
import { hostReachabilityStore } from '@renderer/features/remote-hosts/host-reachability-store';
import {
  HostReadinessNotice,
  useRemoteHostReadiness,
} from '@renderer/features/remote-hosts/host-readiness-notice';
import { useAppSettingsKey } from '@renderer/features/settings/use-app-settings-key';
import { useBuddyStartHere } from '@renderer/features/switch-buddy/use-buddy-start-here';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { ProviderConnectionStatus } from '@renderer/lib/components/provider-connection-status';
import { describeFailure, failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { useModalContext, useShowModal } from '@renderer/lib/modal/modal-provider';
import { useWorkspaceAgents } from '@renderer/lib/stores/use-workspace-agents';
import { ConfirmButton } from '@renderer/lib/ui/confirm-button';
import { ModalLayout } from '@renderer/lib/ui/modal-layout';
import { log } from '@renderer/utils/logger';
import { cn } from '@renderer/utils/utils';
import type { AgentProviderConfig } from '@shared/core/agents/agent-provider-config';
import {
  describeRemoteDirRefusal,
  isAbsoluteMachineDir,
  isAbsoluteRemoteDir,
} from '@shared/core/remote-hosts/remote-dir';
import type { UiEntryPoint } from '@shared/core/telemetry/reporting';
import { AgentAdvancedConfig } from './agent-advanced-config';
import { isAgentNameTaken } from './agent-name-taken';
import { AgentTypePicker } from './agent-type-picker';
import { cloudBoxesFull } from './cloud-boxes-full';
import {
  cloudBoxWait,
  cloudFailureLine,
  cloudWaitLine,
  ensurePollDelay,
  offlineCloudLine,
} from './cloud-wait';
import { AgentIdentityFields, AgentSettingsSection } from './configure-agent-panel';
import { LaunchProfileConfig } from './launch-profile-config';
import { LocalDirectorySelector } from './local-directory-selector';
import { MachineProviderPicker } from './machine-provider-picker';
import { ManagedDirectoryField, useSuggestedManagedDirectory } from './managed-directory-field';
import { machineDisabledReason } from './managed-run-location';
import {
  CanManageAgentsField,
  ManagedAdvancedConfig,
  type ManagedDefinitionSettings,
  ManagedRunLocationNotice,
} from './managed-run-location-notice';
import { useConfigureAgentForm, usePickMode } from './modes';
import {
  machineFor,
  machineIdOf,
  machineLabel,
  machineRunLocation,
  machineRunLocations,
  type MachineRunLocation,
  sshHostIsMachine,
  thisComputerIsMachine,
} from './server-run-locations';

export type NewAgentFormProps = {
  onClose: () => void;
  onBack: (() => void) | null;
  entryPoint: UiEntryPoint;
  serverId: string | null;
  /** Where the agent runs at first: this computer, Switch Cloud, or one of the server's machines. */
  initialRunLocation: 'local' | 'cloud' | MachineRunLocation;
};

/** Sentinel `runHost` value meaning "run on this machine" (no remote host). */
const LOCAL_RUN_LOCATION = 'local';
const NO_ATTRIBUTES: RepoAgentAttributes = {};

/** Canonical working-directory path: trimmed, with trailing slashes removed
 * (except a bare root), so `/repo` and `/repo/` behave identically through
 * detection, discovery, and location keying — the flow must not care (CHOO-1440). */
function canonicalDir(dir: string): string {
  const trimmed = dir.trim();
  // A Windows drive root keeps its separator: `C:` alone is a relative path.
  if (/^[A-Za-z]:[\\/]+$/.test(trimmed)) return `${trimmed.slice(0, 2)}\\`;
  const stripped = trimmed.replace(/[\\/]+$/, '');
  return stripped || (trimmed.startsWith('/') ? '/' : '');
}

export const NewAgentForm = observer(function NewAgentForm({
  onClose,
  onBack,
  entryPoint,
  serverId,
  initialRunLocation,
}: NewAgentFormProps) {
  const queryClient = useQueryClient();
  const [submitState, setSubmitState] = useState<'idle' | 'creating'>('idle');
  const [createdName, setCreatedName] = useState<string | null>(null);
  const { navigate } = useNavigate();
  const { setCloseGuard } = useModalContext();
  const showAddServerModal = useShowModal('addServerModal');

  const pickState = usePickMode();

  // Run location: 'local' (default) or an onboarded remote host's SSH alias. A
  // remote agent runs its sessions on the host and needs a remote working dir.
  const [runHost, setRunHost] = useState<string>(initialRunLocation);
  // The person picked where it runs: the form no longer picks for them.
  const [runHostPicked, setRunHostPicked] = useState(initialRunLocation !== LOCAL_RUN_LOCATION);
  const pickRunHost = (value: string) => {
    setRunHostPicked(true);
    setRunHost(value);
  };
  // Typed directly, with no commit step: it used to need one because committing
  // fired the directory scans, and there are none left to fire.
  const [remoteRepoDir, setRemoteRepoDir] = useState('');
  // A machine run's directory as the user edited it; null while it follows the name.
  const [editedMachineDir, setEditedMachineDir] = useState<string | null>(null);
  const { data: remoteHosts } = useQuery({
    queryKey: ['remote-hosts'],
    queryFn: () => rpc.remoteHosts.listHosts(),
  });
  const onboardedHosts = useMemo(() => remoteHosts ?? [], [remoteHosts]);
  const selectedServerId =
    serverId ??
    switchServersStore.activeServerId ??
    (switchServersStore.servers.length === 1 ? switchServersStore.servers[0].id : null);
  const selectedServer = switchServersStore.servers.find(
    (server) => server.id === selectedServerId
  );
  // Running in the cloud is offered where the server's flag offers it, and can
  // be chosen only where the server says this workspace can claim a machine:
  // its cloud machine list is null where it cannot, and undefined until read.
  const serverFlags = useFeatureFlags(selectedServerId);
  const cloudOffered = !!selectedServer && serverFlags['hosted_agents'];
  const cloudMachines = useCloudMachines(cloudOffered ? selectedServerId : null);
  const cloudAvailable = cloudOffered && Array.isArray(cloudMachines.data);
  const cloudNotSetUp = cloudOffered && cloudMachines.data === null;
  // A sleeping machine is not listed as a machine of its own, so the Switch
  // Cloud entry says it is there: choosing it wakes it.
  const cloudAsleep =
    Array.isArray(cloudMachines.data) &&
    cloudMachines.data.some((machine) => isMachineAsleep(machine, Date.now()));
  const isCloudRun = runHost === 'cloud';
  // Why the form moved off Switch Cloud by itself, said under the picker.
  const [cloudFallback, setCloudFallback] = useState<string | null>(null);

  // On a server with agent management the server lists where agents can run:
  // every machine the user owns there. Null when it does not run management.
  const askForMachines =
    !!selectedServerId && !!workspacesStore.idOnServerInScope(selectedServerId);
  const machinesPushed = useUserChangesLive(askForMachines ? selectedServerId : null);
  const machinesQuery = useQuery({
    queryKey: [
      MANAGED_AGENTS_KEY,
      selectedServerId,
      'machines',
      workspacesStore.idOnServerInScope(selectedServerId),
    ],
    queryFn: () => rpc.managedAgents.machines(selectedServerId!),
    enabled: askForMachines,
    refetchInterval: (query) =>
      query.state.data ? refreshEvery(5000, machinesPushed, query.state.status === 'error') : false,
  });
  const serverMachines = askForMachines ? (machinesQuery.data ?? null) : null;
  const management = serverMachines !== null;
  // Choosing Switch Cloud claims the owner's cloud machine and starts it. Once
  // its agent controller has enrolled and is online, the agent is placed on it
  // like on any machine. A failed claim is asked again, less often each time,
  // until the server refuses it for good (`ensurePollDelay`).
  const ensureFailures = useRef(0);
  const cloudMachineQuery = useQuery({
    queryKey: ['cloud-machine-ensure', selectedServerId],
    queryFn: async () => {
      try {
        const claimed = await rpc.switchServers.ensureCloudMachine(selectedServerId!);
        ensureFailures.current = 0;
        return claimed;
      } catch (error) {
        ensureFailures.current += 1;
        throw error;
      }
    },
    enabled: isCloudRun && !!selectedServerId,
    retry: false,
    refetchInterval: (query) =>
      ensurePollDelay({
        hasData: query.state.data !== undefined,
        error: query.state.error,
        failuresInARow: ensureFailures.current,
      }),
  });
  const cloudController = isCloudRun
    ? (serverMachines?.find(
        (candidate) => candidate.id === cloudMachineQuery.data?.controller_id
      ) ?? null)
    : null;
  // An online cloud machine is listed as a machine of its own; the Switch Cloud
  // entry is what claims or starts one.
  const cloudMachineListed = !!serverMachines?.some(
    (candidate) => candidate.cloud && candidate.state === 'online'
  );
  const machineId = isCloudRun ? null : machineIdOf(runHost);
  const isMachineRun = machineId !== null;
  const serverMachine = machineId
    ? (serverMachines?.find((candidate) => candidate.id === machineId) ?? null)
    : null;
  const isRemoteRun = runHost !== LOCAL_RUN_LOCATION && !isCloudRun && !isMachineRun;
  // Ahead of `pickState.serverId`, which only catches up a tick later (see the
  // effect below) — the icon form needs the server as early as possible so its
  // own privacy check has the least time to run against a stale answer. On a
  // Switch Cloud machine a provider with no review of its own (Pi) starts with
  // bypass on.
  const form = useConfigureAgentForm(
    selectedServerId,
    pickState.providerId,
    isCloudRun || !!serverMachine?.cloud
  );
  // The owner's cloud machine, chosen as a machine and gone offline (asleep, say):
  // said as its machine card says it, rather than as a computer of theirs.
  const offlineCloud =
    serverMachine?.cloud && serverMachine.state !== 'online'
      ? offlineCloudLine(
          cloudMachines.data?.find((candidate) => candidate.controller_id === serverMachine.id) ??
            null,
          Date.now()
        )
      : null;
  // The trigger has to say the host's name, not the value behind it: the value
  // for this machine is the sentinel "local", which is not what it is called.
  const runLocationLabel = isCloudRun
    ? 'Switch Cloud'
    : isMachineRun
      ? serverMachine
        ? machineLabel(serverMachine)
        : 'Machine'
      : isRemoteRun
        ? (onboardedHosts.find((h) => h.sshHost === runHost)?.name ?? runHost)
        : 'This computer';
  const runLocationIcon: RunLocationIconKind = isCloudRun
    ? 'cloud'
    : isMachineRun
      ? serverMachine?.local?.kind === 'this-computer'
        ? 'monitor'
        : serverMachine?.cloud
          ? 'cloud'
          : 'server'
      : isRemoteRun
        ? 'server'
        : 'monitor';

  // An agent always binds to the active (scoped) server — the user does not pick
  // one here. Ensure the server list + active id are loaded when the modal opens
  // standalone, otherwise nothing seeds the pick state.
  useEffect(() => {
    void switchServersStore.init();
  }, []);

  // Seed the pick state from the active server so detection/verification and
  // provisioning target the server whose view they are adding the agent into.
  // When no server is active yet but exactly one exists (e.g. right after the
  // first server was added, before it was ever activated), preselect it so the
  // common single-server case needs no extra click.
  const targetServerId = selectedServerId;
  const { serverId: pickedServerId, setServerId } = pickState;
  useEffect(() => {
    if (targetServerId && pickedServerId !== targetServerId) {
      setServerId(targetServerId);
    }
  }, [targetServerId, pickedServerId, setServerId]);

  // Names already taken on the server, so a clash is refused before anything
  // is created rather than reported by the server afterwards.
  const remoteAgents = useWorkspaceAgents(workspacesStore.idOnServerInScope(pickState.serverId));
  const takenNames = useMemo(
    () => new Set((remoteAgents.data ?? []).map((a) => a.name)),
    [remoteAgents.data]
  );
  const nameTaken = isAgentNameTaken({
    name: form.agentName,
    nameIsValid: form.nameIsValid,
    takenNames,
    creating: submitState === 'creating',
    createdName,
  });

  // A managed server is only reachable from certain run locations, so constrain
  // the picker to them: a remote-managed server from this computer or its own
  // host (the desktop reaches it through the SSH forward; the host reaches it on
  // loopback — nothing else has a route); a local-managed server from this
  // computer only. External servers are unconstrained — the user owns their
  // reachability.
  const targetServer = switchServersStore.servers.find((s) => s.id === targetServerId) ?? null;
  const targetKind = targetServer?.managementKind ?? null;
  const targetHost = targetServer?.sshHost ?? null;
  const allowedHosts = useMemo(
    () =>
      onboardedHosts.filter((host) =>
        targetKind === 'remote' ? host.sshHost === targetHost : targetKind !== 'local'
      ),
    [onboardedHosts, targetKind, targetHost]
  );
  // Icons and the right-hand kind, because the list mixes sorts of thing: the
  // server's machines, this machine, Switch Cloud, and hosts reached over SSH.
  // The names alone do not say which is which.
  const runLocationEntries: RunLocationEntry[] = [
    ...(serverMachines
      ? machineRunLocations(serverMachines).map((option) => ({ ...option, truncate: true }))
      : []),
    ...(serverMachines && thisComputerIsMachine(serverMachines)
      ? []
      : [
          {
            value: LOCAL_RUN_LOCATION,
            label: 'This computer',
            tag: 'local',
            icon: 'monitor' as const,
            truncate: false,
          },
        ]),
    ...(cloudOffered && !cloudMachineListed
      ? [
          {
            value: 'cloud',
            label: 'Switch Cloud',
            tag: cloudAvailable
              ? cloudAsleep
                ? 'asleep, wakes when chosen'
                : 'preview'
              : cloudNotSetUp
                ? 'not set up on this server'
                : 'checking…',
            icon: 'cloud' as const,
            disabled: !cloudAvailable,
            truncate: false,
          },
        ]
      : []),
    ...allowedHosts
      .filter((host) => !(serverMachines && sshHostIsMachine(serverMachines, host.sshHost)))
      .map((host) => ({
        value: host.sshHost,
        label: host.name,
        tag: 'ssh',
        icon: 'server' as const,
        truncate: true,
      })),
  ];
  const runLocationConstrained = targetServer?.managed ?? false;
  // If the current choice falls outside what the target server allows (e.g. the
  // server changed), snap back to local.
  useEffect(() => {
    if (
      runHost !== LOCAL_RUN_LOCATION &&
      runHost !== 'cloud' &&
      machineIdOf(runHost) === null &&
      !allowedHosts.some((h) => h.sshHost === runHost)
    ) {
      setRunHost(LOCAL_RUN_LOCATION);
    }
  }, [allowedHosts, runHost]);

  // Switch Cloud was chosen (or preset) on a server that turns out not to run
  // cloud machines: run here instead, and say why rather than leave the form
  // unable to add the agent.
  useEffect(() => {
    if (runHost !== 'cloud' || !cloudNotSetUp) return;
    setRunHost(LOCAL_RUN_LOCATION);
    setCloudFallback(
      'Cloud agents are not set up on this server, so this agent will run on this computer.'
    );
  }, [cloudNotSetUp, runHost]);

  // The cloud machine's controller is online: the agent goes on it, as on any machine.
  useEffect(() => {
    if (cloudController?.state === 'online') setRunHost(machineRunLocation(cloudController.id));
  }, [cloudController]);

  // Opened on this computer, with the cloud box on offer: it starts where an AI
  // provider is ready, as wherever a provider is picked, so on the cloud box
  // when none is signed in here. Decided once, before the person picks.
  const startHere = useBuddyStartHere(
    selectedServerId ?? '',
    !runHostPicked && cloudAvailable && !!selectedServerId
  );
  useEffect(() => {
    if (runHostPicked || !cloudAvailable || startHere.kind === 'checking') return;
    setRunHostPicked(true);
    if (defaultRunPlace(startHere.kind === 'ready') !== 'cloud') return;
    const listed = serverMachines?.find(
      (candidate) => candidate.cloud && candidate.state === 'online'
    );
    setRunHost(listed ? machineRunLocation(listed.id) : 'cloud');
  }, [runHostPicked, cloudAvailable, startHere.kind, serverMachines]);

  // This computer or an SSH host that is a machine on the server is picked as
  // that machine; a machine the server no longer lists falls back to this computer.
  useEffect(() => {
    if (runHost === 'cloud') return;
    const id = machineIdOf(runHost);
    if (!serverMachines) {
      // A machine picked before the list arrives keeps its place until the list says otherwise.
      if (id !== null && (!askForMachines || machinesQuery.isFetched))
        setRunHost(LOCAL_RUN_LOCATION);
      return;
    }
    if (id !== null) {
      if (!serverMachines.some((candidate) => candidate.id === id)) setRunHost(LOCAL_RUN_LOCATION);
      return;
    }
    const enrolled = machineFor(runHost, serverMachines);
    if (enrolled) setRunHost(machineRunLocation(enrolled.id));
  }, [serverMachines, runHost, askForMachines, machinesQuery.isFetched]);

  // Everything chosen below the run location belongs to the machine it was
  // chosen on, so changing machines clears it.
  //
  // The working directory is the obvious case — a path from one host means
  // nothing on another. The agent type is the one that bit: availability is
  // per-machine, so picking Codex locally and then switching to a host without
  // Codex left Codex selected, and the form went on looking valid for a choice
  // the new machine cannot honour. Clearing it sends the picker back through
  // its own availability check for the host now selected.
  //
  // The name and description are not among them: they describe the agent, not
  // the machine, and clearing them threw away typed text on the way to a
  // second thought about where to run it.
  const { setProviderId } = pickState;
  useEffect(() => {
    setRemoteRepoDir('');
    setEditedMachineDir(null);
    setProviderId(null);
  }, [runHost, setProviderId]);

  // Advanced definition attributes (model, effort, tools, system prompt, …) the
  // user set in the collapsed Advanced section. Held in a ref (not state) so the
  // section can report changes without re-rendering the modal.
  const advancedAttributesRef = useRef<RepoAgentAttributes>({});
  const onAdvancedChange = useCallback((attributes: RepoAgentAttributes) => {
    advancedAttributesRef.current = attributes;
  }, []);

  // Per-agent launch-profile config (model, and whatever else the provider
  // exposes), held in a ref for the same reason. Null when the user left the
  // section untouched, or when the provider has no launch profile at all.
  const launchProfileConfigRef = useRef<AgentProviderConfig | null>(null);
  const onLaunchProfileConfigChange = useCallback((config: AgentProviderConfig | null) => {
    launchProfileConfigRef.current = config;
  }, []);

  // On a server with agent management, every agent created on this computer or
  // an SSH host is a managed agent there: Switch places it on the machine's
  // controller. Without it, Console runs the agent, and the form says so.
  const workspaceId = workspacesStore.idOnServerInScope(pickState.serverId);
  const machineQuery = useQuery({
    queryKey: ['new-agent-machine', pickState.serverId, workspaceId, runHost],
    queryFn: () =>
      rpc.agentMigration.newAgentMachine({
        serverId: pickState.serverId!,
        workspaceId: workspaceId!,
        sshHost: isRemoteRun ? runHost : null,
      }),
    enabled: !isCloudRun && !isMachineRun && !!pickState.serverId && !!workspaceId,
    // While the machine cannot take one yet, so turning it on elsewhere shows here.
    refetchInterval: (query) =>
      query.state.data?.management && query.state.data.blocker ? 3000 : false,
  });
  const machine = isCloudRun || isMachineRun ? undefined : machineQuery.data;
  const managedRun = isMachineRun || machine?.management === true;
  // A limit, not a failure: said under Switch Cloud in the neutral style, with no retry.
  const cloudFull = isCloudRun ? cloudBoxesFull(cloudMachineQuery.error) : null;
  const cloudFailure =
    isCloudRun && !cloudFull && cloudMachineQuery.error
      ? cloudFailureLine(cloudMachineQuery.error)
      : null;
  const machineReason = isCloudRun
    ? cloudFull
      ? cloudFull.line
      : cloudFailure
        ? cloudFailure
        : cloudMachineQuery.data
          ? cloudWaitLine(cloudMachineQuery.data, Date.now())
          : null
    : askForMachines && machinesQuery.isPending
      ? 'Checking whether this server runs managed agents…'
      : askForMachines && machinesQuery.error
        ? failureText(machinesQuery.error, 'Your machines on this server could not be listed.')
        : isMachineRun
          ? serverMachine === null
            ? 'Choose a machine.'
            : serverMachine.state !== 'online'
              ? offlineCloud
                ? offlineCloud.line
                : `${serverMachine.name} is offline. Start its controller, or choose another machine.`
              : null
          : (machineDisabledReason({
              checking: !!workspaceId && machineQuery.isPending,
              error: machineQuery.error,
              machine,
            }) ?? (managedRun ? `${runLocationLabel} is not a machine on this server yet.` : null));
  const boxWait =
    isCloudRun && !cloudFull && !cloudFailure && cloudMachineQuery.data
      ? cloudBoxWait(cloudMachineQuery.data, Date.now())
      : null;
  useEverySecond(boxWait !== null);
  const { value: defaultAgent } = useAppSettingsKey('defaultAgent');
  const machineProviderReady =
    !isMachineRun ||
    (!!pickState.providerId &&
      !!serverMachine?.providers.some(
        (entry) => entry.provider === pickState.providerId && entry.ready
      ));
  const [canManageAgents, setCanManageAgents] = useState(false);
  // The managed agent's model and advanced configuration, held in a ref for the
  // same reason as the Console agent's attributes above.
  const managedSettingsRef = useRef<ManagedDefinitionSettings>({ model: null, advancedConfig: {} });
  // Which of a Switch Cloud box's model logins the agent uses, where it was asked among several.
  const [modelLogin, setModelLogin] = useState<ModelProvider | null>(null);
  const onManagedSettingsChange = useCallback((settings: ManagedDefinitionSettings) => {
    managedSettingsRef.current = settings;
  }, []);

  // An edit cleared back to empty runs the agent in the suggested place again.
  const suggestedMachineDir = useSuggestedManagedDirectory(
    pickState.serverId,
    serverMachine,
    form.agentName
  );
  const machineDir = editedMachineDir?.trim() ? editedMachineDir : (suggestedMachineDir.path ?? '');
  const trimmedRemoteDir = canonicalDir(isMachineRun ? machineDir : remoteRepoDir);
  const dir = isCloudRun ? '' : isRemoteRun || isMachineRun ? trimmedRemoteDir : pickState.path;

  // Never create an agent on a host we know we cannot reach — it would be born
  // into the failing state this ticket exists to surface (CHOO-1676).
  const runHostReachable = !isRemoteRun || !hostReachabilityStore.isBlocked(runHost);

  // A reachable host that is missing git (or node, or the agent CLI) will
  // produce an agent that cannot start. Refuse, rather than letting the failure
  // surface later as a mystery (CHOO-1809). An unchecked host is probed first
  // and only then judged — `checking` withholds the verdict, it is not one.
  const hostReadiness = useRemoteHostReadiness(
    isRemoteRun ? runHost : null,
    pickState.providerId ?? null
  );
  const runHostReady = !isRemoteRun || (!hostReadiness.blocked && !hostReadiness.checking);

  // Where the block stops the flow. A host missing its own prerequisites cannot
  // run anything, so nothing below the location picker is worth filling in.
  const hostLevelBlocked = isRemoteRun && hostReadiness.blocked && hostReadiness.scope === 'host';
  const canChooseAgentType = runHostReachable && !hostLevelBlocked;
  const canConfigureAgent = canChooseAgentType && runHostReady;

  // A relative remote dir would resolve against whatever directory the SSH
  // session starts in. Caught here so it greys the button out with a reason.
  // On a server machine the directory may be unknown: the machine makes a fresh workspace.
  const remoteDirIsAbsolute = isMachineRun
    ? trimmedRemoteDir === '' || isAbsoluteMachineDir(trimmedRemoteDir, serverMachine?.os ?? null)
    : !isRemoteRun || isAbsoluteRemoteDir(trimmedRemoteDir);

  const canSubmit =
    form.isValid &&
    !nameTaken &&
    !policyHasDeadRule(form.addressingPolicy) &&
    !!pickState.serverId &&
    !!pickState.providerId &&
    !isCloudRun &&
    (isMachineRun || dir.trim().length > 0) &&
    remoteDirIsAbsolute &&
    machineProviderReady &&
    runHostReachable &&
    runHostReady &&
    machineReason === null &&
    submitState === 'idle';

  // Why "Add agent" is greyed out, in one line, shown on hover over the button.
  const disabledReason: string | null =
    submitState !== 'idle'
      ? null
      : isCloudRun && cloudMachineQuery.isPending
        ? 'Starting your cloud machine…'
        : !pickState.serverId
          ? 'Add a Switch server to register this agent on.'
          : form.agentName.trim().length === 0
            ? 'Enter a name for the agent.'
            : !form.nameIsValid
              ? 'Fix the agent name: lowercase letters, digits, . - _, starting with a letter or digit.'
              : nameTaken
                ? `An agent called ${form.agentName} already exists on this server. Pick another name.`
                : form.description.trim().length === 0
                  ? 'Add a description so people and agents know what this agent is for.'
                  : !runHostReachable
                    ? `${runLocationLabel} can’t be reached right now — pick a run location that can.`
                    : hostReadiness.checking
                      ? `Checking what ${runLocationLabel} has installed…`
                      : hostReadiness.blocked
                        ? `${runLocationLabel} is missing setup this agent needs — the notice below has the details.`
                        : machineReason !== null
                          ? machineReason
                          : !pickState.providerId
                            ? 'Choose an agent type.'
                            : !machineProviderReady
                              ? `That provider is not installed and logged in on ${runLocationLabel}.`
                              : !isCloudRun && !isMachineRun && dir.trim().length === 0
                                ? isRemoteRun
                                  ? 'Enter the agent’s working directory on the host.'
                                  : 'Choose the agent’s working directory.'
                                : !remoteDirIsAbsolute
                                  ? serverMachine?.os === 'windows'
                                    ? `Give the full path on ${runLocationLabel}, starting with a drive, like C:\\.`
                                    : `Give the full path on ${runLocationLabel}, starting with “/”.`
                                  : policyHasDeadRule(form.addressingPolicy)
                                    ? 'One addressing rule can never match — fix it under Settings.'
                                    : null;

  /** `agentName` is what picks the agent out of the location — a location can
   * hold several, so navigating on `locationId` alone opens the directory
   * rather than the agent that was just created. */
  const finishWith = (agent: { locationId: string; name: string }) => {
    setCloseGuard(false);
    setSubmitState('idle');
    onClose();
    navigate('location', { locationId: agent.locationId, agentName: agent.name });
  };

  /** Typed off the RPC, not `ProvisionAgentResult`: an `addAgent` result is the
   * only thing passed here, and the two unions do not have to agree. */
  const reportProvisionError = (result: Awaited<ReturnType<typeof rpc.agents.addAgent>>) => {
    if (result.kind === 'unauthenticated' && pickState.serverId) {
      toast({
        title: 'Sign in to register the agent',
        description: 'You are not signed in to the selected server yet.',
        variant: 'destructive',
      });
      navigate('server', { serverId: pickState.serverId });
      return;
    }
    if (result.kind === 'name-conflict') {
      toast({
        title: 'Agent name already taken',
        description:
          'An agent with this name already exists in this directory or on the server. Pick another name.',
        variant: 'destructive',
      });
      return;
    }
    if (result.kind === 'credentials-conflict') {
      toast({
        title: 'That name belongs to another Switch server here',
        description: `This directory already holds credentials for an agent of that name on ${result.endpoint}. Overwriting them would destroy that agent's API token, so nothing was created — pick another name, or a different directory.`,
        variant: 'destructive',
      });
      return;
    }
    if (result.kind === 'directory-unusable') {
      toast({
        title: 'That working directory cannot be used. Nothing was created.',
        description: describeRemoteDirRefusal(result.inspection, runLocationLabel),
        variant: 'destructive',
      });
      return;
    }
    if (result.kind === 'already-configured') {
      toast({
        title: 'An agent with this name is already configured here',
        description:
          'This directory already holds credentials for an agent of that name. Load the existing agent instead of creating a new one.',
        variant: 'destructive',
      });
      return;
    }
    if (result.kind === 'invalid-name') {
      toast({
        title: 'Switch rejected these agent details',
        description: result.message,
        variant: 'destructive',
      });
      return;
    }
    if (result.kind === 'error') {
      toast({
        title: 'The agent could not be registered on the server. Nothing was created.',
        description: result.message,
        variant: 'destructive',
      });
    }
  };

  /** Create a brand-new flat agent in the chosen directory (local or remote):
   * mint its identity, write its config file + its per-agent credentials, and
   * create the row — all via `addAgent`. */
  const createNewAgent = async () => {
    if (!canSubmit || !pickState.serverId || !pickState.providerId) return;
    setSubmitState('creating');
    setCloseGuard(true);
    let registered = false;
    try {
      const identity = {
        name: form.agentName,
        providerId: pickState.providerId,
        serverId: pickState.serverId,
        description: form.description.trim(),
        displayName: form.displayName.trim() || null,
        instructions: form.instructions,
        iconUrl: form.iconUrl,
        autoApprove: form.autoApprove,
        autoMode: form.autoMode,
        entryPoint,
      };
      if (managedRun) {
        if (!serverMachine) throw new Error('No machine is chosen for the managed agent.');
        const created = await rpc.agentMigration.addManagedAgent({
          ...identity,
          machineId: serverMachine.id,
          dir: trimmedRemoteDir || null,
          model: managedSettingsRef.current.model,
          advancedConfig: {
            ...managedSettingsRef.current.advancedConfig,
            ...(isMachineRun && modelLogin ? { [MODEL_LOGIN_CONFIG_KEY]: modelLogin } : {}),
          },
          // A Switch Cloud machine runs every agent in a process of its own; on a
          // box they all share one OS user and disk.
          isolation: serverMachine.cloud ? 'isolated' : 'shared',
        });
        if (created.kind !== 'created') {
          reportProvisionError(created);
          setCloseGuard(false);
          setSubmitState('idle');
          return;
        }
        registered = true;
        setCreatedName(form.agentName);
        // Always set: "Anyone" is no policy, and Switch creates an agent
        // owner-only.
        await rpc.workspaces.updateAddressingPolicy({
          workspaceId: created.workspaceId,
          agentId: created.switchAgentId,
          policy: form.addressingPolicy,
        });
        if (canManageAgents) {
          await rpc.workspaces.updateCanManageAgents({
            workspaceId: created.workspaceId,
            agentId: created.switchAgentId,
            enabled: true,
          });
        }
        await queryClient.invalidateQueries({ queryKey: [MANAGED_AGENTS_KEY] });
        setCloseGuard(false);
        setSubmitState('idle');
        onClose();
        navigate('managedAgent', {
          serverId: created.serverId,
          agentId: created.switchAgentId,
          name: form.displayName.trim() || form.agentName,
        });
        return;
      }
      const result = await getLocationManagerStore().addAgentAndOpen({
        ...identity,
        sshHost: isRemoteRun ? runHost : null,
        dir: isRemoteRun ? trimmedRemoteDir : pickState.path,
        definitionAttributes: advancedAttributesRef.current,
        providerConfig: launchProfileConfigRef.current,
      });
      if (result.kind !== 'created') {
        reportProvisionError(result);
        setCloseGuard(false);
        setSubmitState('idle');
        return;
      }
      registered = true;
      setCreatedName(form.agentName);
      if (result.agent.switchAgentId && result.agent.workspaceId) {
        await rpc.workspaces.updateAddressingPolicy({
          workspaceId: result.agent.workspaceId,
          agentId: result.agent.switchAgentId,
          policy: form.addressingPolicy,
        });
      }
      await agentsStore.load();
      finishWith(result.agent);
    } catch (error) {
      log.error(error);
      setCloseGuard(false);
      setSubmitState('idle');
      if (registered) {
        onClose();
        navigate('serverAgents', { serverId: pickState.serverId });
        toast({
          title: 'Agent created, but setup is incomplete',
          description:
            'Open the agent in Your Agents and check its addressing policy, and whether it can manage agents, before using it. Do not create it again.',
          variant: 'destructive',
        });
        return;
      }
      const { headline, detail } = describeFailure(
        error,
        'Could not add the agent. Nothing was created — check the directory is reachable and writable, then try again.'
      );
      toast({ title: headline, description: detail ?? undefined, variant: 'destructive' });
    }
  };

  const handleCreate = () => createNewAgent();

  return (
    <ModalLayout
      header={
        <NewAgentHeader
          closable={submitState === 'idle'}
          askBuddy={
            targetServerId
              ? {
                  serverId: targetServerId,
                  message: () =>
                    newAgentMessage({ name: form.agentName, description: form.description }),
                  onClose,
                }
              : null
          }
        />
      }
      footer={
        <NewAgentFooter
          startFromTemplate={
            targetServerId
              ? () => {
                  onClose();
                  navigate('templates', { serverId: targetServerId, kind: 'agent' });
                }
              : null
          }
          waitingFor={isRemoteRun && hostReadiness.checking ? runLocationLabel : null}
          onBack={onBack}
          onCancel={onClose}
          idle={submitState === 'idle'}
          creating={submitState === 'creating'}
          canSubmit={canSubmit}
          disabledReason={disabledReason}
          onCreate={() => void handleCreate()}
          ConfirmButton={ConfirmButton}
        />
      }
    >
      <DialogContentArea
        data-autofocus
        tabIndex={-1}
        className="max-h-[calc(100dvh-2rem-var(--modal-chrome,8.5rem))] gap-4"
      >
        <AgentIdentityFields form={form} serverId={pickState.serverId} nameTaken={nameTaken} />

        <RunLocationField
          value={runHost}
          onValueChange={(v) => pickRunHost(v ?? LOCAL_RUN_LOCATION)}
          selected={{ icon: runLocationIcon, label: runLocationLabel }}
          entries={runLocationEntries}
        >
          {cloudFull && (
            <RunLocationLine icon="cloud" status>
              <strong>{cloudFull.title}</strong>
              <br />
              {cloudFull.line}
              <br />
              {cloudFull.helper}
            </RunLocationLine>
          )}
          {cloudFallback && !isCloudRun && (
            <RunLocationLine icon="cloud" status>
              {cloudFallback}
            </RunLocationLine>
          )}
          {!isCloudRun && !management && runLocationConstrained && (
            <p className="text-xs text-foreground-muted">
              {targetServer?.managementKind === 'remote'
                ? `This server runs on ${targetServer.sshHost}, so its agents run on this computer or on ${targetServer.sshHost}.`
                : 'This server runs on this computer, so its agents run here too.'}
            </p>
          )}
          {machine && pickState.serverId && workspaceId && (
            <ManagedRunLocationNotice
              machine={machine}
              label={runLocationLabel}
              sshHost={isRemoteRun ? runHost : null}
              serverId={pickState.serverId}
              workspaceId={workspaceId}
              onEnabled={() => {
                void machineQuery.refetch();
                void machinesQuery.refetch();
              }}
            />
          )}
          {isMachineRun && serverMachine && (
            <RunLocationLine icon={serverMachine.cloud ? 'cloud' : 'server'} status={false}>
              {serverMachine.state === 'online'
                ? `Runs as a managed agent on ${serverMachine.name}.`
                : machineReason}
              {offlineCloud?.wake && cloudAvailable && (
                <Button
                  variant="link"
                  size="xs"
                  className="ml-1 h-auto px-0"
                  onClick={() => pickRunHost('cloud')}
                >
                  Wake it
                </Button>
              )}
            </RunLocationLine>
          )}
          {!isCloudRun && (machineQuery.error || (askForMachines && machinesQuery.error)) && (
            <p className="text-xs text-destructive">{machineReason}</p>
          )}
          {isRemoteRun && <HostReachabilityNotice sshHost={runHost} />}
          {/* Not while it is still checking: the provider picker below is
              already saying so, and two spinners for one question read as two
              questions. Its verdict — the part only it can report — still
              lands here. */}
          {isRemoteRun && runHostReachable && !hostReadiness.checking && (
            <HostReadinessNotice
              sshHost={runHost}
              readiness={hostReadiness}
              onNavigateAway={onClose}
            />
          )}
        </RunLocationField>

        {/* The host still gates what comes below it: with it unreachable, or
            missing its own prerequisites, we cannot know which providers it
            has, so offering the tiles would be guessing. What no longer gates
            anything is the directory — nothing is scanned in it, so it can be
            filled in while the host is still being surveyed. */}
        {canChooseAgentType && !isCloudRun && !isMachineRun && (
          <Field>
            <FieldLabel>Directory</FieldLabel>
            {isRemoteRun ? (
              // No file picker for a host: the directory is on the other end of
              // an SSH connection, so it is typed rather than browsed.
              <Input
                value={remoteRepoDir}
                placeholder="/home/agent/repo"
                onChange={(e) => setRemoteRepoDir(e.target.value)}
              />
            ) : (
              <LocalDirectorySelector
                title="Choose the agent's working directory"
                message="The agent runs its sessions here."
                path={pickState.path}
                onPathChange={pickState.handlePathChange}
              />
            )}
          </Field>
        )}

        {isMachineRun && serverMachine && (
          <MachineProviderPicker
            serverId={selectedServerId!}
            machine={serverMachine}
            value={pickState.providerId}
            onChange={pickState.setProviderId}
            defaultAgent={defaultAgent}
            onModelLoginChange={setModelLogin}
          />
        )}

        {canChooseAgentType && !isCloudRun && !isMachineRun && (
          <AgentTypePicker
            value={pickState.providerId}
            onChange={pickState.setProviderId}
            sshHost={isRemoteRun ? runHost : undefined}
            onNavigateAway={onClose}
          />
        )}

        {/* No `dir`: signing in is a property of the machine, not of the folder
                an agent will run in — which is what the provider tiles above
                already assume. */}
        {canChooseAgentType && !isCloudRun && !isMachineRun && pickState.providerId && (
          <ProviderConnectionStatus
            providerId={pickState.providerId}
            sshHost={isRemoteRun ? runHost : null}
            dir=""
          />
        )}

        {cloudFailure && (
          <p role="alert" className="text-xs text-destructive">
            {cloudFailure}
          </p>
        )}
        {boxWait ? (
          <RunLocationLine icon="cloud" status={false}>
            {boxWait.line}
            <br />
            <span role="status" className={cn(boxWait.attention && 'text-foreground-warning')}>
              {boxWait.helper}
            </span>
          </RunLocationLine>
        ) : (
          isCloudRun &&
          machineReason &&
          !cloudFull &&
          !cloudFailure && (
            <RunLocationLine icon="cloud" status>
              {machineReason}
            </RunLocationLine>
          )
        )}

        {canConfigureAgent && !!pickState.providerId && managedRun && pickState.serverId && (
          <ManagedAdvancedConfig
            serverId={pickState.serverId}
            providerId={pickState.providerId}
            host={
              isMachineRun && !serverMachine?.local
                ? {
                    kind: 'unavailable',
                    reason: `${runLocationLabel} is not this computer or one of its SSH hosts, so Console cannot ask it for its models. You can enter a model alias or ID.`,
                  }
                : {
                    kind: 'host',
                    sshHost: isRemoteRun
                      ? runHost
                      : serverMachine?.local?.kind === 'ssh-host'
                        ? serverMachine.local.sshHost
                        : null,
                    // Not the suggested directory, which changes with every
                    // keystroke of the name and does not exist yet: the
                    // folder it will be made in answers the same.
                    dir:
                      isMachineRun && !editedMachineDir?.trim()
                        ? (serverMachine?.workspacesDir ?? '')
                        : dir,
                  }
            }
            onChange={onManagedSettingsChange}
          />
        )}

        {canConfigureAgent && !!pickState.providerId && !managedRun && !isCloudRun && (
          <>
            <AgentAdvancedConfig
              serverId={pickState.serverId}
              providerId={pickState.providerId}
              sshHost={isRemoteRun ? runHost : null}
              dir={dir}
              initial={NO_ATTRIBUTES}
              onChange={onAdvancedChange}
            />
            <LaunchProfileConfig
              serverId={pickState.serverId}
              providerId={pickState.providerId}
              sshHost={isRemoteRun ? runHost : null}
              dir={dir}
              onChange={onLaunchProfileConfigChange}
            />
          </>
        )}

        {/* Last, below Advanced configuration. Everything above it is a choice
            the agent cannot exist without; these have working defaults and are
            changeable afterwards from the agent's own settings. */}
        {canConfigureAgent && (
          <AgentSettingsSection
            form={form}
            workspaceId={workspacesStore.idOnServerInScope(pickState.serverId)}
            onAddServer={() => showAddServerModal({})}
            onOpenMessagingApps={() => {
              onClose();
              if (pickState.serverId) navigate('server', { serverId: pickState.serverId });
            }}
          >
            {isMachineRun && serverMachine && (
              <ManagedDirectoryField
                machine={serverMachine}
                machineLabel={runLocationLabel}
                value={editedMachineDir ?? suggestedMachineDir.path ?? ''}
                suggested={suggestedMachineDir}
                onChange={setEditedMachineDir}
              />
            )}
            {managedRun && (
              <CanManageAgentsField checked={canManageAgents} onChange={setCanManageAgents} />
            )}
          </AgentSettingsSection>
        )}
      </DialogContentArea>
    </ModalLayout>
  );
});
