import { format } from 'date-fns';
import { ExternalLink, MoreHorizontal, Pencil, Plus, RotateCw, Trash2 } from 'lucide-react';
import { Fragment, type ReactNode } from 'react';
import type { DeviceAgent, DeviceDetail, DevicesHost, DeviceWords } from '../contracts/devices';
import { type CloudVersion, versionName } from '../model/cloud-update';
import { cn } from '../model/cn';
import {
  deviceState,
  lastContact,
  placedAgents,
  platformLabel,
  resourceLabel,
  sessionsLabel,
  updatesItself,
} from '../model/device-state';
import { formatBytes } from '../model/format-bytes';
import { agoLabel } from '../model/server-times';
import { Button } from '../primitives/button';
import { CopyButton } from '../primitives/copy-button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '../primitives/dropdown-menu';
import { Progress } from '../primitives/progress';
import { type Tone, TONE_DOT, TonePill } from '../primitives/tone-pill';
import { Card } from './detail-card';
import { MachineIcon } from './machine-marks';

const STATE_TEXT: Record<Tone, string> = {
  ok: 'text-foreground',
  warning: 'text-foreground-warning',
  problem: 'text-foreground-error',
  idle: 'text-[var(--fg-dim)]',
};

const PROCESS_TONE: Record<string, Tone> = {
  running: 'ok',
  starting: 'warning',
  pending: 'warning',
  restarting: 'warning',
  crashed: 'problem',
  failed: 'problem',
};

/**
 * One device's page: what it is and whether it is connected, anything that
 * needs doing about it, then its details, connection, system and software,
 * the agents on it and its AI providers, each in a card.
 */
export function DeviceDetails({
  machine,
  managed,
  owner,
  host,
  cloudMachine,
  providers,
  extra,
}: {
  machine: DeviceDetail;
  /** The person's agents, as their list query has them. */
  managed: { data: DeviceAgent[] | null | undefined; isError: boolean };
  owner: string | null;
  host: DevicesHost;
  /** The Switch Cloud machine's own card, for the cloud device. */
  cloudMachine: ReactNode;
  /** The AI providers card. */
  providers: ReactNode;
  /** Anything the app adds below the providers. */
  extra: ReactNode;
}) {
  // Null until the list is read (or when it could not be): nothing can then be said about whose an agent is.
  const mine = managed.isError || managed.data === undefined ? null : (managed.data ?? []);
  const placed = (mine ?? []).filter((agent) => agent.machine?.id === machine.id);
  const placedState = placedAgents(managed, machine.id);
  const { machineConnection, machineKindLabel, machineNotices } = deviceState(host.words);
  const connection = machineConnection(machine);
  const removed = machine.state === 'revoked';
  const cloudUpdate = removed ? null : host.cloudUpdate(machine);
  // A cloud device's update section says what the controller release's notice would.
  const usedProviders = mine === null ? null : new Set(placed.map((agent) => agent.providerId));
  const notices = machineNotices(machine, usedProviders).filter(
    (notice) => !(cloudUpdate && notice.key === 'release')
  );
  const actions = host.useDeviceActions(machine, placedState);
  const Notice = host.Notice;

  return (
    <div className="space-y-4">
      <header className="flex items-start gap-3">
        <MachineIcon machine={machine} className="size-10 rounded-[10px]" />
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-center gap-2">
            <h2 className="truncate text-[20px] font-semibold text-foreground">{machine.name}</h2>
            <TonePill tone="idle" dot={false} label={machineKindLabel(machine)} />
            <TonePill tone={connection.tone} label={connection.label} title={connection.title} />
          </div>
          <p className="truncate text-[13px] text-[var(--fg-dim)]">
            {[owner, machine.description].filter(Boolean).join(' · ')}
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {actions.restartable && (
            <Button
              size="sm"
              variant="outline"
              disabled={actions.restarting || actions.restartRefusal !== null}
              title={actions.restartRefusal ?? undefined}
              onClick={() => void actions.restart()}
            >
              <RotateCw className="size-3.5" />
              Restart controller
            </Button>
          )}
          {actions.renamable && (
            <Button size="sm" variant="outline" onClick={actions.rename}>
              <Pencil className="size-3.5" />
              Rename
            </Button>
          )}
          {!removed && host.newAgent && (
            <Button
              size="sm"
              variant="outline"
              // The new agent form lists an offline device but cannot place an agent on it.
              disabled={machine.state !== 'online'}
              title={
                machine.state === 'online'
                  ? undefined
                  : machine.rest
                    ? 'It can take a new agent once it is awake.'
                    : 'It can take a new agent once it is online.'
              }
              onClick={() => host.newAgent?.(machine)}
            >
              <Plus className="size-4" />
              New agent
            </Button>
          )}
          {actions.removable && (
            <Button
              size="sm"
              variant="outline"
              className="text-foreground-error"
              onClick={actions.remove}
            >
              <Trash2 className="size-3.5" />
              Remove
            </Button>
          )}
        </div>
      </header>

      {actions.error && (
        <p role="alert" className="text-sm text-destructive">
          {actions.error}
        </p>
      )}

      {notices.map((notice) => (
        <Notice key={notice.key} notice={notice} />
      ))}

      <DetailsCard machine={machine} owner={owner} kindLabel={machineKindLabel(machine)} />
      {!removed && (
        // Three across where there is room, one above the other in a narrow
        // window, where three columns leave each value a few pixels.
        <div className="@container">
          <div className="grid grid-cols-1 gap-4 @3xl:grid-cols-3">
            <ConnectionCard machine={machine} words={host.words} />
            <SystemCard machine={machine} />
            <SoftwareCard
              machine={machine}
              words={host.words}
              cloudVersion={cloudUpdate?.version ?? null}
            />
          </div>
        </div>
      )}
      {!removed && (updatesItself(machine) || machine.releaseWithheld) && (
        <ControllerUpdatesCard machine={machine} words={host.words} Notice={Notice} />
      )}
      {machine.cloud && !removed && cloudMachine}
      {/* Kept on a removed device: its agents stay placed on it until they are moved. */}
      <AgentsCard machine={machine} placed={placed} mine={mine} host={host} />
      {!removed && providers}
      {!removed && extra}
    </div>
  );
}

/**
 * A version that wraps after its dots and dashes, never inside a part: in a
 * narrow column `0.33.4-dev.1002.ga99bd0c` breaks as `0.33.4-dev.` /
 * `1002.ga99bd0c`, not one character a line.
 */
function Version({ value }: { value: string }) {
  const parts = value.split(/(?<=[.-])/);
  return (
    <span className="break-normal">
      {parts.map((part, index) => (
        <Fragment key={index}>
          {part}
          {index < parts.length - 1 && <wbr />}
        </Fragment>
      ))}
    </span>
  );
}

/** A label and its value side by side, as the Connection, System and Software cards list them. */
function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[110px_1fr] items-start gap-2 py-1 text-[13px]">
      <dt className="text-[var(--fg-dim)]">{label}</dt>
      <dd className="min-w-0 text-foreground">{children}</dd>
    </div>
  );
}

function DetailsCard({
  machine,
  owner,
  kindLabel,
}: {
  machine: DeviceDetail;
  owner: string | null;
  kindLabel: string;
}) {
  const removedAt = machine.revokedAt ? format(new Date(machine.revokedAt), 'd MMM yyyy') : null;
  return (
    <Card title="Details">
      <dl className="grid grid-cols-5 gap-4 text-[13px]">
        <Fact label="Name">{machine.name}</Fact>
        <Fact label="Description">{machine.description ?? '—'}</Fact>
        <Fact label="Owner">{owner ?? '—'}</Fact>
        <Fact label="Device type">{kindLabel}</Fact>
        {removedAt ? (
          <Fact label="Removed">{removedAt}</Fact>
        ) : (
          <Fact label="Added">
            {machine.createdAt ? format(new Date(machine.createdAt), 'd MMM yyyy') : '—'}
          </Fact>
        )}
      </dl>
    </Card>
  );
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="text-[12px] text-[var(--fg-dim)]">{label}</dt>
      <dd className="mt-0.5 break-words text-foreground">{children}</dd>
    </div>
  );
}

function ConnectionCard({ machine, words }: { machine: DeviceDetail; words: DeviceWords }) {
  const connection = deviceState(words).machineConnection(machine);
  const contact = lastContact(machine, new Date());
  return (
    <Card title="Connection">
      <dl>
        <Row label="State">
          <TonePill tone={connection.tone} label={connection.label} title={connection.title} />
        </Row>
        <Row label="Last seen">
          {machine.state === 'online' ? 'Now' : contact ? agoLabel(contact, new Date()) : 'Never'}
        </Row>
        {machine.local?.kind === 'ssh-host' && (
          <Row label="SSH as">
            <span className="break-all">{machine.local.sshHost}</span>
          </Row>
        )}
        <Row label={words.loginsRow}>
          <TonePill
            tone={machine.acceptsLogins ? 'ok' : 'idle'}
            dot={false}
            label={machine.acceptsLogins ? 'Yes' : 'No'}
          />
        </Row>
      </dl>
      {!machine.acceptsLogins && (
        <p className="mt-2 text-[12px] text-[var(--fg-dim)]">
          {machine.local?.kind === 'this-computer'
            ? "It uses this computer's own provider sign-ins."
            : 'Its controller has no key to take a sign-in with: providers sign in on the device itself.'}
        </p>
      )}
    </Card>
  );
}

function Usage({ free, total }: { free: number; total: number }) {
  const label = resourceLabel(free, total, formatBytes);
  if (label === null) return <>—</>;
  return (
    <div>
      {label}
      <Progress
        value={Math.round(((total - free) / total) * 100)}
        aria-label="Used"
        className="mt-1.5"
      />
    </div>
  );
}

function SystemCard({ machine }: { machine: DeviceDetail }) {
  const resources = machine.resources;
  const platform = machine.platform;
  return (
    <Card title="System">
      {!platform && !resources ? (
        <p className="text-[13px] text-[var(--fg-dim)]">Not reported yet.</p>
      ) : (
        <dl>
          {platform && (
            <>
              <Row label="Operating system">{platformLabel({ ...platform, arch: '' })}</Row>
              <Row label="CPU">{platform.arch}</Row>
            </>
          )}
          {resources && (
            <>
              <Row label="Disk">
                <Usage free={resources.diskFreeBytes} total={resources.diskTotalBytes} />
              </Row>
              <Row label="Memory">
                <Usage free={resources.memFreeBytes} total={resources.memTotalBytes} />
              </Row>
              <Row label="Sessions">{`${sessionsLabel(resources)} running`}</Row>
            </>
          )}
        </dl>
      )}
    </Card>
  );
}

/**
 * The device's software. A Switch Cloud device whose server names its version
 * shows that, the one its updates move, with no release badge: the Switch
 * Cloud card says whether it is behind and updates it.
 */
function SoftwareCard({
  machine,
  words,
  cloudVersion,
}: {
  machine: DeviceDetail;
  words: DeviceWords;
  cloudVersion: CloudVersion | null;
}) {
  const release = deviceState(words).controllerRelease(machine);
  return (
    <Card title="Software">
      <dl>
        <Row label="Version">
          {cloudVersion ? (
            versionName(cloudVersion)
          ) : (
            <span title={release.title} className="flex flex-wrap items-center gap-1.5">
              {machine.version ? <Version value={machine.version} /> : 'Not reported'}
              {/* A device that updates itself says where it stands on its Controller updates card. */}
              {release.badge && !updatesItself(machine) && (
                <TonePill tone={release.badge.tone} dot={false} label={release.badge.label} />
              )}
            </span>
          )}
        </Row>
        {machine.updatedBy && (
          <Row label="Updates">
            {machine.cloud
              ? 'Updated with each Switch Cloud release'
              : machine.updatedBy === 'console'
                ? 'Updated with Switch Console'
                : 'Updates itself'}
          </Row>
        )}
        {machine.workspacesDir && (
          <Row label="Workspaces">
            <span className="flex items-start gap-1">
              <code
                className="min-w-0 truncate font-[Menlo,ui-monospace,monospace] text-[11.5px] [direction:rtl]"
                title={machine.workspacesDir}
              >
                <bdi>{machine.workspacesDir}</bdi>
              </code>
              <CopyButton value={machine.workspacesDir} />
            </span>
          </Row>
        )}
      </dl>
    </Card>
  );
}

/**
 * A device that updates itself: whether it runs the release Switch names,
 * is moving to it, failed to (with the reason it gave, as after the start
 * guard undid an update that didn't start), or is on the other release line,
 * where Switch names it nothing.
 */
function ControllerUpdatesCard({
  machine,
  words,
  Notice,
}: {
  machine: DeviceDetail;
  words: DeviceWords;
  Notice: DevicesHost['Notice'];
}) {
  const updates = deviceState(words).controllerUpdates(machine);
  return (
    <Card
      title={
        <span className="flex flex-wrap items-center gap-2">
          Controller updates
          {updates.badge && (
            <TonePill tone={updates.badge.tone} dot={false} label={updates.badge.label} />
          )}
        </span>
      }
      subtitle="Updates automatically to the controller release named by this Switch server once no sessions are running."
    >
      <div className="flex flex-col gap-3 text-[13px]">
        {updates.noRelease || updates.unreadable ? (
          <p className="text-[var(--fg-dim)]">
            {updates.unreadable ?? 'This server names no controller release.'}
          </p>
        ) : (
          <dl className="flex flex-wrap gap-x-8 gap-y-1">
            <div className="flex gap-2">
              <dt className="text-[var(--fg-dim)]">Running</dt>
              <dd>{updates.running ? <Version value={updates.running} /> : 'Not reported'}</dd>
            </div>
            {updates.serverRelease && (
              <div className="flex gap-2">
                <dt className="text-[var(--fg-dim)]">Server release</dt>
                <dd>
                  <Version value={updates.serverRelease} />
                </dd>
              </div>
            )}
          </dl>
        )}
        {updates.failed && (
          <Notice
            notice={{
              key: 'update-failed',
              tone: 'problem',
              title: updates.failed.title,
              body: updates.failed.body,
            }}
          />
        )}
        {updates.waiting && (
          <Notice
            notice={{
              key: 'update-waiting',
              tone: 'warning',
              title: 'Updating when idle',
              body: updates.waiting,
            }}
          />
        )}
        {updates.restartNeeded && (
          <Notice
            notice={{
              key: 'update-restart',
              tone: 'warning',
              title: 'Restart needed',
              body: updates.restartNeeded,
            }}
          />
        )}
        {updates.withheld && (
          <Notice
            notice={{
              key: 'release-withheld',
              tone: 'idle',
              title: 'Different release line',
              body: updates.withheld,
            }}
          />
        )}
      </div>
    </Card>
  );
}

/**
 * The agents on the device: those placed on it, each opening its page and
 * movable to another device, and any others it reports running that are not
 * this person's, which they cannot open. Until their agents are listed none
 * is called someone else's, and one of theirs placed elsewhere (the device
 * still reporting an agent just moved off it) is not either.
 */
function AgentsCard({
  machine,
  placed,
  mine,
  host,
}: {
  machine: DeviceDetail;
  placed: DeviceAgent[];
  mine: DeviceAgent[] | null;
  host: DevicesHost;
}) {
  const { AgentAvatar, moveAgent } = host;
  const unlisted =
    mine === null
      ? []
      : machine.agents.filter((report) => !mine.some((agent) => agent.agentId === report.agentId));
  const count = placed.length + unlisted.length;
  return (
    <Card
      title={count === 0 ? 'Agents' : `Agents · ${count}`}
      subtitle={
        machine.local?.kind === 'this-computer'
          ? 'Agents here only run while this computer is awake and Switch Console is open.'
          : undefined
      }
    >
      {count === 0 ? (
        <p className="text-[13px] text-[var(--fg-dim)]">No agents on it.</p>
      ) : (
        <table className="w-full table-fixed text-[13px]">
          <thead>
            <tr className="text-left text-[12px] text-[var(--fg-dim)]">
              <th className="w-[30%] pb-2 font-normal">Agent</th>
              <th className="w-[14%] pb-2 font-normal">Status</th>
              <th className="pb-2 font-normal">Working folder</th>
              <th className="w-[16%] pb-2 font-normal">Provider</th>
              <th className="w-[112px] pb-2" />
            </tr>
          </thead>
          <tbody>
            {placed.map((agent) => {
              const open = () => host.openAgent(agent);
              return (
                <tr key={agent.agentId} className="border-t-[0.5px] border-[var(--hair-soft)]">
                  <td className="py-1.5">
                    <button
                      type="button"
                      onClick={open}
                      className="flex max-w-full cursor-pointer items-center gap-2.5 text-left text-foreground underline-offset-2 hover:underline"
                    >
                      <AgentAvatar agent={agent} size={20} />
                      <span className="truncate">{agent.name}</span>
                    </button>
                  </td>
                  <td className="py-1.5">
                    <StateText
                      tone={agent.state.tone}
                      label={agent.state.label}
                      title={agent.state.detail ?? undefined}
                    />
                  </td>
                  <td
                    className="truncate py-1.5 font-[Menlo,ui-monospace,monospace] text-[11.5px] text-[var(--fg-dim)]"
                    title={agent.folder ?? undefined}
                  >
                    {agent.folder ? shortFolder(agent.folder, machine.workspacesDir) : '—'}
                  </td>
                  <td className="truncate py-1.5 text-foreground">{agent.provider}</td>
                  <td className="py-1.5">
                    <div className="flex items-center justify-end gap-1">
                      {moveAgent && (
                        <Button size="sm" variant="outline" onClick={() => moveAgent(agent)}>
                          Move…
                        </Button>
                      )}
                      <DropdownMenu>
                        <DropdownMenuTrigger
                          render={
                            <Button
                              variant="outline"
                              size="sm"
                              className="size-7 p-0"
                              aria-label={`${agent.name} actions`}
                            >
                              <MoreHorizontal className="size-4" />
                            </Button>
                          }
                        />
                        <DropdownMenuContent align="end">
                          <DropdownMenuItem onClick={open}>
                            <ExternalLink className="size-4" />
                            Open agent
                          </DropdownMenuItem>
                          {moveAgent && (
                            <DropdownMenuItem onClick={() => moveAgent(agent)}>
                              Change device or AI provider…
                            </DropdownMenuItem>
                          )}
                        </DropdownMenuContent>
                      </DropdownMenu>
                    </div>
                  </td>
                </tr>
              );
            })}
            {unlisted.map((report) => (
              <tr
                key={report.agentId}
                className="border-t-[0.5px] border-[var(--hair-soft)]"
                title="Runs here, but is not one of the agents you can open."
              >
                <td className="truncate py-1.5 font-mono text-[11.5px] text-[var(--fg-dim)]">
                  {report.agentId}
                </td>
                <td className="py-1.5">
                  <StateText
                    tone={PROCESS_TONE[report.process] ?? 'idle'}
                    label={report.process}
                    title={[report.reason, report.detail].filter(Boolean).join(': ') || undefined}
                  />
                </td>
                <td />
                <td />
                <td />
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Card>
  );
}

function StateText({ tone, label, title }: { tone: Tone; label: string; title?: string }) {
  return (
    <span title={title} className={cn('flex items-center gap-1.5', STATE_TEXT[tone])}>
      <span aria-hidden className={cn('size-1.5 shrink-0 rounded-full', TONE_DOT[tone])} />
      <span className="truncate">{label}</span>
    </span>
  );
}

/**
 * An agent's working folder as its row shows it: inside the device's
 * workspaces folder, which the Software card shows, only the part after it;
 * anywhere else, the whole path.
 */
export function shortFolder(folder: string, workspacesDir: string | null): string {
  if (workspacesDir && folder.startsWith(`${workspacesDir}/`))
    return `…/${folder.slice(workspacesDir.length + 1)}`;
  return folder;
}
