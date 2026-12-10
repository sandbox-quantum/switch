import { SegmentedControl } from '../primitives/segmented-control';

/** The level a person connects a service at. */
export type ConnectLevel = 'read' | 'write';

export const CONNECT_LEVEL_LABEL: Record<ConnectLevel, string> = {
  read: 'Read only',
  write: 'Read and write',
};

/**
 * What a sign-in asks the vendor for, picked before Connect: every level the
 * service offers, lowest first. The vendor's consent page then lists only
 * that level's access, and agents granted the connection get no more.
 */
export function ConnectLevelChoice({
  name,
  levels,
  value,
  onChange,
}: {
  name: string;
  levels: readonly ConnectLevel[];
  value: ConnectLevel;
  onChange: (level: ConnectLevel) => void;
}) {
  return (
    <div className="flex flex-col items-start gap-2" data-testid="connect-level-choice">
      <p className="text-sm text-foreground-muted">Access level</p>
      <SegmentedControl
        value={value}
        onChange={onChange}
        options={levels.map((level) => ({ value: level, label: CONNECT_LEVEL_LABEL[level] }))}
        ariaLabel={`Access to connect ${name} with`}
      />
      <p className="text-sm text-foreground-muted">
        {value === 'read'
          ? `Agents can view what you can in ${name}, but not change it.`
          : `Agents can view and change what you can in ${name}.`}
      </p>
    </div>
  );
}

/**
 * Whether a working connection made at Read could be connected again at Read
 * and write: the service offers it and the server lets agents write. Agents
 * with an on/off service get what its connection allows, so this raises them
 * too.
 */
export function canReconnectForWrite(connection: {
  status: string;
  consent: ConnectLevel | null;
  connect_levels?: readonly ConnectLevel[];
  read_only_reason: string | null;
}): boolean {
  return (
    (connection.status === 'connected' || connection.status === 'active') &&
    connection.consent === 'read' &&
    connection.read_only_reason === null &&
    (connection.connect_levels ?? []).includes('write')
  );
}

/**
 * A connector page's line for a connection made at Read, which holds its
 * agents to Read, with the way to connect again at Read and write.
 */
export function ReadOnlyConnectionNote({
  disabled,
  onReconnect,
}: {
  disabled: boolean;
  onReconnect: () => void;
}) {
  return (
    <p className="text-sm text-foreground-muted">
      Connected at Read only, so agents can't change anything.{' '}
      <button
        type="button"
        disabled={disabled}
        onClick={onReconnect}
        className="text-foreground underline underline-offset-2 disabled:opacity-50"
      >
        Reconnect with Read and write
      </button>
    </p>
  );
}

/**
 * The level to connect at before the person picks one: the one they
 * connected at, when reconnecting, else the highest the service offers, as
 * a sign-in that names none asks for.
 */
export function initialConnectLevel(
  levels: readonly ConnectLevel[],
  connectedAt: ConnectLevel | null
): ConnectLevel | null {
  if (connectedAt !== null && levels.includes(connectedAt)) return connectedAt;
  return levels.at(-1) ?? null;
}
