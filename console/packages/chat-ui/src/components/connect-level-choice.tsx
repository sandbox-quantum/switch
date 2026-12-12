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
  slug,
  name,
  levels,
  value,
  connectedAt,
  agentsOn,
  onChange,
}: {
  slug: string;
  name: string;
  levels: readonly ConnectLevel[];
  value: ConnectLevel;
  /** The level it is connected at now; null while not connected. */
  connectedAt: ConnectLevel | null;
  /** The names of the person's agents that have it on. */
  agentsOn: readonly string[];
  onChange: (level: ConnectLevel) => void;
}) {
  // Agents with it on take the connection's level, so raising it raises them.
  const raises = connectedAt === 'read' && value === 'write' && agentsOn.length > 0;
  return (
    <div className="flex flex-col items-start gap-2" data-testid="connect-level-choice">
      <p className="text-sm text-foreground-muted">Maximum connection access</p>
      <SegmentedControl
        value={value}
        onChange={onChange}
        options={levels.map((level) => ({ value: level, label: CONNECT_LEVEL_LABEL[level] }))}
        ariaLabel={`Access to connect ${name} with`}
      />
      <p className="text-sm text-foreground-muted">{levelReach(slug, name, value)}</p>
      {raises && (
        <p className="text-sm text-foreground-warning" data-testid="connect-level-raises">
          {raisedAgentsText(agentsOn)}
        </p>
      )}
    </div>
  );
}

/**
 * What agents may do at each level of the Google products, in the
 * product's own words, and what they reach, for the connect step's opening
 * line. Any other service is said in general terms.
 */
const PRODUCT_WORDS: Record<string, { reaches: string; read: string; write: string }> = {
  'google-calendar': {
    reaches: 'your calendar',
    read: 'View calendar events.',
    write: 'View and manage calendar events.',
  },
  'google-drive': {
    reaches: 'your Drive files',
    read: 'View Drive files.',
    write: 'View and manage Drive files.',
  },
  'google-docs': {
    reaches: 'your documents',
    read: 'View documents.',
    write: 'View and edit documents.',
  },
  'google-sheets': {
    reaches: 'your spreadsheets',
    read: 'View spreadsheets.',
    write: 'View and edit spreadsheets.',
  },
  'google-slides': {
    reaches: 'your presentations',
    read: 'View presentations.',
    write: 'View and edit presentations.',
  },
};

/** What agents may do at `level`, in one short sentence. */
export function levelReach(slug: string, name: string, level: ConnectLevel): string {
  const words = PRODUCT_WORDS[slug];
  if (words) return words[level];
  return level === 'read'
    ? `View what you can in ${name}, without changing it.`
    : `View and change what you can in ${name}.`;
}

/** The connect step's opening line, before the sign-in. */
export function connectIntro(connection: { slug: string; name: string }): string {
  const reaches = PRODUCT_WORDS[connection.slug]?.reaches ?? connection.name;
  return `Sets the maximum access for ${reaches}. Fine-tune each agent's permissions after connecting.`;
}

/** Who a move from Read to Read and write lets write, in one sentence. */
export function raisedAgentsText(agents: readonly string[]): string {
  const names =
    agents.length === 1
      ? agents[0]
      : `${agents.slice(0, -1).join(', ')} and ${agents[agents.length - 1]}`;
  return `${names} will be able to write as you. Turn it off for an agent first if it should only read.`;
}

/**
 * What a sign-in over a connection keeps, said before it starts: agents keep
 * their access only if it is the same account (a Notion workspace), since
 * their grants were made for that one.
 */
export function sameAccountNote(connection: {
  slug: string;
  name: string;
  publisher?: string | null;
}): string {
  const account = connection.slug === 'notion' ? 'workspace' : 'account';
  const vendor = connection.publisher ?? connection.name;
  return `Switching ${vendor} ${account}s disables all agent access until re-enabled.`;
}

/**
 * Whether a working connection made at Read could be connected again at Read
 * and write: the service offers it, is not replaced by others (which takes no
 * new sign-in), and the server lets agents write. Agents
 * with an on/off service get what its connection allows, so this raises them
 * too.
 */
export function canReconnectForWrite(connection: {
  status: string;
  consent: ConnectLevel | null;
  connect_levels?: readonly ConnectLevel[];
  read_only_reason: string | null;
  replaced_by?: readonly string[];
}): boolean {
  return (
    (connection.status === 'connected' || connection.status === 'active') &&
    (connection.replaced_by ?? []).length === 0 &&
    connection.consent === 'read' &&
    connection.read_only_reason === null &&
    (connection.connect_levels ?? []).includes('write')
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
