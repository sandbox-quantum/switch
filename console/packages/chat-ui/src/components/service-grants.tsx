import type { GrantGitHub, GrantableService, ServiceGrant } from '../contracts/service-grants';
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
import { Switch } from '../primitives/switch';

/**
 * A service whose agents use the owner's own token: the grant is on or off,
 * at the connection's level, and says what that means.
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
  onTurnOn: () => void;
  onTurnOff: () => void;
}) {
  const stands = grantStands(grant);
  const block = onOffGrantBlock(service, stands);
  return (
    <div className="rounded-lg border border-border p-3">
      <div className="flex items-center gap-2">
        <span className="flex-1 text-sm font-medium">{service.name}</span>
        <Badge variant="outline">{stands ? 'On' : 'Off'}</Badge>
        <Switch
          aria-label={`${service.name} for ${agentName}`}
          checked={stands}
          disabled={busy || block?.blocksOn === true}
          onCheckedChange={(on) => (on ? onTurnOn() : onTurnOff())}
        />
      </div>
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
