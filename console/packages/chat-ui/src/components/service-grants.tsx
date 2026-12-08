import type { GrantGitHub, GrantableService, ServiceGrant } from '../contracts/service-grants';
import { levelLabel } from '../model/agent-connections';
import {
  accountChangedNote,
  grantCardNote,
  grantStands,
  grantedRepositoryNames,
  onOffGrantBlock,
  onOffGrantNote,
} from '../model/service-grants';
import { Badge } from '../primitives/badge';
import { Button } from '../primitives/button';
import { SegmentedControl } from '../primitives/segmented-control';
import { Switch } from '../primitives/switch';

/**
 * A service whose agents use the owner's own token: the grant is on or off,
 * at the connection's level, and says what that means. A service that lists
 * its tools by level (`grant_levels`) turns on at Read, and, while on, its
 * level can be changed.
 */
export function OnOffGrant({
  service,
  grant,
  agentName,
  busy,
  onTurnOn,
  onTurnOff,
}: {
  service: GrantableService;
  grant: ServiceGrant | null;
  agentName: string;
  busy: boolean;
  /** `access` is null to turn it on at the server's default: Read where it has levels. */
  onTurnOn: (access: 'read' | 'write' | null) => void;
  onTurnOff: () => void;
}) {
  const stands = grantStands(grant);
  const block = onOffGrantBlock(service, stands);
  const level = grant?.access ?? 'read';
  return (
    <div className="rounded-lg border border-border p-3">
      <div className="flex items-center gap-2">
        <span className="flex-1 text-sm font-medium">{service.name}</span>
        <Badge variant="outline">
          {!stands ? 'Off' : service.grant_levels ? levelLabel(level) : 'On'}
        </Badge>
        <Switch
          aria-label={`${service.name} for ${agentName}`}
          checked={stands}
          disabled={busy || block?.blocksOn === true}
          onCheckedChange={(on) => (on ? onTurnOn(null) : onTurnOff())}
        />
      </div>
      {service.grant_levels && stands && (
        <div className="mt-2 flex flex-col gap-1">
          <SegmentedControl
            ariaLabel={`${service.name} level for ${agentName}`}
            value={level}
            onChange={(next) => {
              if (!busy && next !== level) onTurnOn(next);
            }}
            options={[
              { value: 'read', label: levelLabel('read') },
              {
                value: 'write',
                label: levelLabel('write'),
                disabled: service.read_only_reason !== null,
              },
            ]}
          />
          {service.read_only_reason !== null && (
            <p className="text-xs text-foreground-muted">{service.read_only_reason}</p>
          )}
        </div>
      )}
      {grant && (
        <p className="mt-1 text-sm text-foreground-muted">
          {stands ? grant.summary : accountChangedNote(service.name)}
        </p>
      )}
      {block && <p className="mt-1 text-sm text-foreground-muted">{block.reason}</p>}
      <p className="mt-1 text-xs text-foreground-muted">{onOffGrantNote(agentName, service)}</p>
    </div>
  );
}

export function GrantCard({
  grant,
  github,
  busy,
  onChange,
  removeNote,
  onRemove,
}: {
  grant: ServiceGrant;
  github: GrantGitHub | undefined;
  busy: boolean;
  onChange: (() => void) | null;
  /** What removing it does on the owner's own machine; null in the cloud. */
  removeNote: string | null;
  onRemove: () => void;
}) {
  return (
    <div className="rounded-lg border border-border p-3">
      <div className="flex items-center gap-2">
        <span className="flex-1 text-sm font-medium">{grant.name}</span>
        <Badge variant="outline">
          {!grantStands(grant) ? 'Off' : grant.access === 'write' ? 'Read and push' : 'Read'}
        </Badge>
        {onChange && (
          <Button size="sm" variant="ghost" disabled={busy} onClick={onChange}>
            Change
          </Button>
        )}
        <Button
          size="sm"
          variant="ghost"
          disabled={busy}
          title={removeNote ?? undefined}
          onClick={onRemove}
        >
          Remove
        </Button>
      </div>
      <p className="mt-1 text-sm text-foreground-muted">
        {grantCardNote(grant, onChange !== null)}
      </p>
      {grant.service === 'github' && (
        <p className="mt-1 text-sm">{grantedRepositoryNames(github, grant.resources).join(', ')}</p>
      )}
    </div>
  );
}
