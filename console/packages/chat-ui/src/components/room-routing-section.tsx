import type {
  RoomRouting,
  RoutingAgent,
} from '@switch-console/switch-client/contracts/room-settings';
import { useState } from 'react';
import type { RoomSettingsHost } from '../contracts/room-settings';
import {
  agentChoices,
  defaultChoiceLabel,
  ROUTING_MODE_HINTS,
  ROUTING_MODE_LABELS,
  ROUTING_MODES,
  type RoomRoutingSelection,
  routingSelection,
  routingSourceText,
} from '../model/room-routing';
import { RadioChoice, RadioGroup } from '../primitives/radio-group';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../primitives/select';

/** The value the triage picker uses for "nobody": Select values are strings. */
const NO_TRIAGE = '';

/** The value the One agent picker shows before an agent is picked. */
const NO_AGENT = '';

/**
 * A room's routing: what happens to a message that tags no agent, beside
 * `!routing` and writing the same setting. The room follows the workspace
 * default until someone chooses one of the four modes for it; the control
 * says which applies and what it comes to. One agent asks for its agent
 * before anything is saved. While the room is on Auto-route, its optional
 * triage agent gets the messages Auto-route can't decide while it is failing.
 *
 * Shows what the server says: the choice moves only once the server has
 * answered, and a refusal leaves it as it was with the reason beside it. The
 * room's owner or a room admin may change it; anyone else sees it held, with
 * the reason.
 */
export function RoomRoutingSection({
  routing,
  agents,
  canWrite,
  canChooseTriage,
  host,
}: {
  routing: RoomRouting;
  /** The room's agents, for the One agent and triage pickers. */
  agents: RoutingAgent[];
  /** Whether the signed-in account may change the room's routing. */
  canWrite: boolean;
  /** Whether the signed-in account may name the room's triage agent. */
  canChooseTriage: boolean;
  host: Pick<RoomSettingsHost, 'setRouting' | 'setTriageAgent' | 'describe'>;
}) {
  const [pending, setPending] = useState<'mode' | 'triage' | null>(null);
  const [error, setError] = useState<string | null>(null);
  // One agent picked but its agent not yet: nothing is saved until it is.
  const [choosingAgent, setChoosingAgent] = useState(false);

  async function run(which: 'mode' | 'triage', write: () => Promise<void>) {
    setPending(which);
    setError(null);
    try {
      await write();
      if (which === 'mode') setChoosingAgent(false);
    } catch (cause) {
      setError(host.describe(cause, 'Could not change routing for this room.'));
    } finally {
      setPending(null);
    }
  }

  const saved = routingSelection(routing);
  const selected: RoomRoutingSelection = choosingAgent ? 'one_agent' : saved;

  function choose(next: RoomRoutingSelection) {
    if (next === selected) return;
    if (next === 'one_agent') {
      // A room already on One agent has its agent; otherwise ask for one.
      if (routing.source === 'own' && routing.mode === 'one_agent') setChoosingAgent(false);
      else setChoosingAgent(true);
      setError(null);
      return;
    }
    setChoosingAgent(false);
    // Back to what is saved while choosing an agent: nothing to write.
    if (next === saved) return;
    void run('mode', () => host.setRouting({ mode: next, agent: null }));
  }

  const ownAgent = routing.source === 'own' && routing.mode === 'one_agent' ? routing.agent : null;
  const oneAgentChoices = agentChoices(agents, ownAgent);
  const triage = routing.fallbackAgent;
  const triageChoices = agentChoices(agents, triage);
  const busy = !canWrite || pending !== null;
  // Auto-route can't be newly chosen where it can't act; a room already on it can leave.
  const autoRouteHeld = !routing.autoRouteAvailable && saved !== 'auto_route';

  return (
    <section className="flex flex-col gap-3" aria-label="Routing">
      <div className="flex flex-col gap-0.5">
        <h2 className="text-sm font-semibold text-foreground">Routing</h2>
        <p className="text-xs text-foreground-muted">
          What happens to a message that tags no agent. The same as <code>!routing</code> in the
          room.
        </p>
      </div>

      <p className="text-sm text-foreground" aria-label="Routing that applies">
        {routingSourceText(routing)}
      </p>

      <RadioGroup
        value={selected}
        onValueChange={(value) => choose(value as RoomRoutingSelection)}
        disabled={busy}
        className="gap-2.5"
        aria-label="Routing for this room"
      >
        <RadioChoice
          value="default"
          label={defaultChoiceLabel(routing)}
          hint="Follows the workspace’s choice, and changes when it does."
        />
        {ROUTING_MODES.map((mode) => (
          <RadioChoice
            key={mode}
            value={mode}
            label={ROUTING_MODE_LABELS[mode]}
            hint={
              mode === 'auto_route' && autoRouteHeld
                ? `${ROUTING_MODE_HINTS[mode]} Not available here: ${routing.autoRouteReason ?? 'the server did not say why.'}`
                : ROUTING_MODE_HINTS[mode]
            }
            disabled={mode === 'auto_route' && autoRouteHeld}
          />
        ))}
      </RadioGroup>

      {selected === 'one_agent' && (
        <div className="flex items-center justify-between gap-4 pl-6">
          <div className="flex flex-col gap-0.5">
            <span className="text-sm text-foreground-muted">Agent</span>
            <span className="text-xs text-foreground-muted">
              {oneAgentChoices.length === 0
                ? 'This room has no agents yet. Add one first.'
                : choosingAgent
                  ? 'Pick the agent. Nothing changes until you do.'
                  : 'Gets every message that tags nobody.'}
            </span>
          </div>
          <Select
            value={ownAgent?.id ?? NO_AGENT}
            disabled={busy || oneAgentChoices.length === 0}
            onValueChange={(next) => {
              const agent = oneAgentChoices.find((choice) => choice.id === next);
              if (agent === undefined || agent.id === ownAgent?.id) return;
              void run('mode', () => host.setRouting({ mode: 'one_agent', agent: agent.name }));
            }}
          >
            <SelectTrigger aria-label="Agent for One agent" className="w-48 shrink-0">
              <SelectValue>{ownAgent?.name ?? 'Choose an agent'}</SelectValue>
            </SelectTrigger>
            <SelectContent>
              {oneAgentChoices.map((agent) => (
                <SelectItem key={agent.id} value={agent.id}>
                  {agent.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
      )}

      {routing.mode === 'auto_route' && !routing.autoRouteAvailable && (
        <p className="text-xs text-foreground-warning" role="note">
          Auto-route can’t work here right now:{' '}
          {routing.autoRouteReason ?? 'the server did not say why.'}
        </p>
      )}

      {routing.mode === 'auto_route' && !choosingAgent && (
        <div className="flex items-center justify-between gap-4">
          <div className="flex flex-col gap-0.5">
            <span className="text-sm text-foreground-muted">Triage agent</span>
            <span className="text-xs text-foreground-muted">
              Gets the messages Auto-route can’t decide while it isn’t working. Otherwise they go to
              nobody.
            </span>
          </div>
          <Select
            value={triage?.id ?? NO_TRIAGE}
            disabled={!canChooseTriage || pending !== null}
            onValueChange={(next) => {
              const agentId = next === NO_TRIAGE || next === null ? null : next;
              if (agentId === (triage?.id ?? null)) return;
              void run('triage', () => host.setTriageAgent(agentId));
            }}
          >
            <SelectTrigger aria-label="Triage agent" className="w-48 shrink-0">
              <SelectValue>{triage?.name ?? 'None'}</SelectValue>
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={NO_TRIAGE}>None</SelectItem>
              {triageChoices.map((agent) => (
                <SelectItem key={agent.id} value={agent.id}>
                  {agent.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
      )}

      {!canWrite && (
        <p className="text-xs text-foreground-muted" role="note">
          Only the room’s owner or a room admin can change this.
        </p>
      )}
      {pending !== null && <span className="text-xs text-foreground-muted">Saving…</span>}
      {error !== null && <p className="text-xs text-destructive">Not changed — {error}</p>}
    </section>
  );
}
