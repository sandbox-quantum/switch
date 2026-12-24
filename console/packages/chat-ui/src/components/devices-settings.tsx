import { MoreVertical, Pencil, Plus, Trash2 } from 'lucide-react';
import { type ReactNode, useState } from 'react';
import type { DeviceDetail, DevicesHost, PlacedAgents } from '../contracts/devices';
import { cn } from '../model/cn';
import {
  arrangeMachines,
  deviceState,
  MACHINE_CATEGORY_LABELS,
  type MachineCategory,
  machineCategory,
  placedAgents,
} from '../model/device-state';
import { Button } from '../primitives/button';
import { DisclosureRow } from '../primitives/disclosure-row';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '../primitives/dropdown-menu';
import { PageHeader } from '../primitives/page-header';
import { ToggleGroup, ToggleGroupItem } from '../primitives/toggle-group';
import { TONE_DOT } from '../primitives/tone-pill';
import { CloudUpdateSection } from './cloud-update';
import { MachineIcon } from './machine-marks';

export type DeviceFilter = 'all' | MachineCategory;

/** The filter as shown: one whose kind is not offered shows every device. */
export function shownFilter(filter: DeviceFilter, categories: MachineCategory[]): DeviceFilter {
  return filter !== 'all' && !categories.includes(filter) ? 'all' : filter;
}

/** Settings → Devices' header: filtering the devices by kind, and Add device. */
export function DevicesHeader({
  description,
  categories,
  filter,
  onFilterChange,
  onAddDevice,
}: {
  description: string;
  /** The kinds the person can filter by, in order. */
  categories: MachineCategory[];
  filter: DeviceFilter;
  onFilterChange: (filter: DeviceFilter) => void;
  /** Opens Add device; null where it is not offered. */
  onAddDevice: (() => void) | null;
}) {
  return (
    <PageHeader sticky title="Devices" description={description}>
      <div className="flex items-center justify-between gap-2">
        <ToggleGroup
          multiple={false}
          value={[shownFilter(filter, categories)]}
          onValueChange={([value]) => {
            if (value) onFilterChange(value as DeviceFilter);
          }}
        >
          <ToggleGroupItem value="all">All</ToggleGroupItem>
          {categories.map((category) => (
            <ToggleGroupItem key={category} value={category}>
              {MACHINE_CATEGORY_LABELS[category]}
            </ToggleGroupItem>
          ))}
        </ToggleGroup>
        {onAddDevice && (
          <Button variant="outline" onClick={onAddDevice}>
            <Plus className="size-4" />
            Add device
          </Button>
        )}
      </div>
    </PageHeader>
  );
}

/**
 * The devices the filter lets through, one card each, opening its page, and
 * the removed ones folded away below them.
 */
export function DevicesGrid({
  machines,
  managed,
  filter,
  notices,
  emptyText,
  host,
}: {
  machines: DeviceDetail[];
  /** The person's agents, as their list query has them: what each card counts. */
  managed: {
    data: readonly { machine: { id: string } | null }[] | null | undefined;
    isError: boolean;
  };
  filter: DeviceFilter;
  /** Shown above the cards: a failed refresh, why a device cannot be added. */
  notices: ReactNode;
  /** What an empty list says: with no devices at all, and with none of a kind. */
  emptyText: { none: string; category: (category: MachineCategory) => string };
  host: DevicesHost;
}) {
  const [showRemoved, setShowRemoved] = useState(false);
  const arranged = arrangeMachines(machines);
  const shown = (list: DeviceDetail[]) =>
    filter === 'all' ? list : list.filter((machine) => machineCategory(machine) === filter);
  const live = shown(arranged.live);
  const removed = shown(arranged.removed);
  const agentsOn = (machine: DeviceDetail) => placedAgents(managed, machine.id);

  return (
    <div className="flex flex-col gap-6 pt-4 pb-10">
      {notices}
      {live.length === 0 ? (
        <p className="text-sm text-foreground-muted">
          {machines.length === 0
            ? emptyText.none
            : filter === 'all'
              ? 'No devices.'
              : emptyText.category(filter)}
        </p>
      ) : (
        <div className="grid grid-cols-2 gap-3">
          {live.map((machine) => (
            <DeviceCard
              key={machine.id}
              machine={machine}
              agentCount={agentsOn(machine)}
              host={host}
            />
          ))}
        </div>
      )}
      {removed.length > 0 && (
        <div>
          <DisclosureRow
            open={showRemoved}
            title="Removed"
            summary="Devices removed from Switch"
            meta={removed.length}
            onToggle={() => setShowRemoved((open) => !open)}
          />
          {showRemoved && (
            <div className="mt-3 grid grid-cols-2 gap-3">
              {removed.map((machine) => (
                <DeviceCard
                  key={machine.id}
                  machine={machine}
                  agentCount={agentsOn(machine)}
                  host={host}
                />
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/** One device: what it is, whether it is connected, its name, and what runs on it. */
function DeviceCard({
  machine,
  agentCount,
  host,
}: {
  machine: DeviceDetail;
  agentCount: PlacedAgents;
  host: DevicesHost;
}) {
  const { machineConnection, controllerRelease } = deviceState(host.words);
  const connection = machineConnection(machine);
  const cloudUpdate = machine.state === 'revoked' ? null : host.cloudUpdate(machine);
  const badge =
    machine.state === 'revoked' || cloudUpdate ? null : controllerRelease(machine).badge;
  const actions = host.useDeviceActions(machine, agentCount);
  const owner = host.ownerOf?.(machine) ?? null;
  const open = () => host.openDevice(machine);

  return (
    <div
      role="button"
      tabIndex={0}
      onClick={open}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          open();
        }
      }}
      className="flex min-w-0 cursor-pointer flex-col gap-3 rounded-[10px] border border-border bg-background p-4 text-left transition-colors hover:bg-[var(--fill)]"
    >
      <div className="flex items-center gap-2">
        <MachineIcon machine={machine} className="size-6 border-0 bg-transparent" />
        <span
          title={`${connection.label}: ${connection.title}`}
          aria-label={connection.label}
          className={cn('size-1.5 rounded-full', TONE_DOT[connection.tone])}
        />
        {badge && (
          <span
            title={controllerRelease(machine).title}
            className="text-[11px] text-foreground-warning"
          >
            {badge.label}
          </span>
        )}
        <span className="flex-1" />
        {(actions.renamable || actions.removable) && (
          // A click on the menu is not a click on the card.
          <span onClick={(e) => e.stopPropagation()} onKeyDown={(e) => e.stopPropagation()}>
            <DropdownMenu>
              <DropdownMenuTrigger
                render={
                  <Button
                    variant="ghost"
                    size="sm"
                    className="size-7 p-0"
                    aria-label={`${machine.name} actions`}
                  >
                    <MoreVertical className="size-4" />
                  </Button>
                }
              />
              <DropdownMenuContent align="end">
                {actions.renamable && (
                  <DropdownMenuItem onClick={actions.rename}>
                    <Pencil className="size-4" />
                    Rename
                  </DropdownMenuItem>
                )}
                {actions.removable && (
                  <DropdownMenuItem variant="destructive" onClick={actions.remove}>
                    <Trash2 className="size-4" />
                    Remove…
                  </DropdownMenuItem>
                )}
              </DropdownMenuContent>
            </DropdownMenu>
          </span>
        )}
      </div>
      <div className="min-w-0">
        <div className="truncate text-sm text-foreground">
          {machine.local?.kind === 'this-computer'
            ? `${machine.name} (this computer)`
            : machine.name}
        </div>
        <div className="truncate text-sm text-foreground-muted">
          {owner && `${owner} · `}
          {/* A cloud device whose server says its version: named as one, with how it is. */}
          {cloudUpdate && `Cloud device · ${connection.label} · `}
          {agentCount.kind === 'loading'
            ? 'Agents…'
            : agentCount.kind === 'unreadable'
              ? 'Agents could not be listed'
              : agentCount.count === 0
                ? 'No agents'
                : `${agentCount.count} ${agentCount.count === 1 ? 'agent' : 'agents'}`}
        </div>
      </div>
      {cloudUpdate && <CloudUpdateSection {...cloudUpdate} layout="card" />}
      {actions.error && (
        <p role="alert" className="text-xs text-destructive">
          {actions.error}
        </p>
      )}
    </div>
  );
}
