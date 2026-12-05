import { CircleAlert, TriangleAlert, Upload } from 'lucide-react';
import { useRef, useState } from 'react';
import type { MachineLoginInput } from '../contracts/machine-logins';
import {
  browserAlternative,
  type LoginKind,
  type LoginKindOption,
  loginHint,
} from '../model/provider-catalogue';
import { signInFileCredential } from '../model/seal-login';
import { VERTEX_DEFAULT_REGION, vertexLoginCredential } from '../model/vertex-login';
import { Button } from '../primitives/button';
import { Input } from '../primitives/input';
import { SegmentedControl } from '../primitives/segmented-control';
import { Textarea } from '../primitives/textarea';

/** What switch-buddy's provider is given: a login pasted or picked, or a browser sign-in on the machine. */
export type BuddyLogin = MachineLoginInput | 'browser';

type VertexSource = 'key' | 'this-computer';

const VERTEX_SOURCES: { value: VertexSource; label: string }[] = [
  { value: 'key', label: 'Service account key (recommended)' },
  { value: 'this-computer', label: "This computer's Google sign-in" },
];

/** The largest file read as a key or sign-in file. */
const FILE_LIMIT = 16384;

/** `text`, with what is between backticks shown as code. */
function WithCode({ text }: { text: string }) {
  return (
    <>
      {text.split('`').map((part, index) =>
        index % 2 === 1 ? (
          <code key={index} className="rounded bg-background-tertiary px-1">
            {part}
          </code>
        ) : (
          part
        )
      )}
    </>
  );
}

function message(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

/**
 * The login switch-buddy's provider is given, as the person gives it while
 * setting buddy up: picked from the ways `kinds` offers, checked here before
 * anything is sent, and handed back (`onStart`) to be held until the machine
 * can take it. Nothing is sent from here. A browser sign-in is only chosen
 * here; the machine runs it once it is up.
 */
export function BuddyLoginForm({
  provider,
  name,
  kinds,
  thisComputer,
  notes,
  onStart,
  onUnusable,
}: {
  provider: string;
  name: string;
  /** The logins it can be given here, the first picked at first. */
  kinds: LoginKindOption[];
  /** The app runs on a computer whose own Google sign-in it can send (Console), not in a browser. */
  thisComputer: boolean;
  /** What becomes of a browser sign-in, and of a login pasted or picked (`heldLoginNote`). */
  notes: { browser: string; sealed: string };
  onStart: (login: BuddyLogin) => void;
  /** What was given cannot be used, which is checked here before anything is sent. */
  onUnusable: (kind: LoginKind) => void;
}) {
  const [kind, setKind] = useState<LoginKind>(kinds[0]!.value);
  const shown = kinds.find((each) => each.value === kind) ?? kinds[0]!;
  const [credential, setCredential] = useState('');
  const [vertexSource, setVertexSource] = useState<VertexSource>('key');
  const [project, setProject] = useState('');
  const [region, setRegion] = useState(VERTEX_DEFAULT_REGION);
  const [file, setFile] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const picker = useRef<HTMLInputElement>(null);
  const value = shown.value;
  const alternative = browserAlternative(provider, kinds);
  const vertexKey = value === 'vertex' && vertexSource === 'key';
  const needsCredential = vertexKey || value === 'setup-token' || value === 'api-key';
  const ready =
    value === 'browser' || value === 'this-computer'
      ? true
      : value === 'auth-json'
        ? credential !== ''
        : (!needsCredential || credential.trim() !== '') &&
          (value !== 'vertex' || (project.trim() !== '' && region.trim() !== ''));

  const choose = (next: LoginKind) => {
    setKind(next);
    setCredential('');
    setFile(null);
    setError(null);
  };

  const login = (): BuddyLogin => {
    if (value === 'browser') return 'browser';
    if (value === 'this-computer') return { source: 'this-computer' };
    if (value === 'vertex') {
      if (vertexSource === 'this-computer')
        return { source: 'vertex', project, region, credentials: { from: 'this-computer' } };
      // Checked as the machine will check it, so a mistake is said here.
      vertexLoginCredential({ project, region, googleCredentials: credential });
      return {
        source: 'vertex',
        project: project.trim(),
        region: region.trim(),
        credentials: { from: 'key', json: credential },
      };
    }
    if (value === 'auth-json') return { source: 'typed', kind: 'auth-json', credential };
    return { source: 'typed', kind: value, credential: credential.trim() };
  };

  const start = () => {
    setError(null);
    let given: BuddyLogin;
    try {
      given = login();
    } catch (caught) {
      onUnusable(value);
      setError(message(caught, 'That login cannot be used.'));
      return;
    }
    onStart(given);
  };

  const pick = async (picked: File | undefined) => {
    if (!picked) return;
    setError(null);
    try {
      if (picked.size > FILE_LIMIT)
        throw new Error(
          `${picked.name} is too large to be a ${value === 'auth-json' ? 'sign-in file' : 'service account key'}.`
        );
      const text = await picked.text();
      setCredential(value === 'auth-json' ? signInFileCredential(text) : text);
      setFile(picked.name);
    } catch (caught) {
      onUnusable(value);
      setError(message(caught, `${picked.name} could not be read.`));
    }
  };

  const filePicker = (
    <div className="flex items-center gap-2">
      <input
        ref={picker}
        type="file"
        hidden
        accept=".json,application/json"
        aria-label={value === 'auth-json' ? `${name} sign-in file` : 'Service account key file'}
        onChange={(event) => {
          void pick(event.target.files?.[0]);
          event.target.value = '';
        }}
      />
      <Button variant="outline" size="sm" onClick={() => picker.current?.click()}>
        <Upload className="size-3.5" />
        {value === 'auth-json' ? 'Choose JSON file' : 'Pick a file…'}
      </Button>
      <span className="truncate text-xs text-foreground-muted">
        {file ?? (value === 'auth-json' ? 'No file chosen' : '')}
      </span>
    </div>
  );

  return (
    <>
      {kinds.length > 1 && (
        <SegmentedControl
          value={value}
          onChange={choose}
          ariaLabel="How it signs in"
          className="self-start"
          options={kinds}
        />
      )}
      {value === 'vertex' && thisComputer && (
        <SegmentedControl
          value={vertexSource}
          onChange={(next) => {
            setVertexSource(next);
            setCredential('');
            setFile(null);
            setError(null);
          }}
          options={VERTEX_SOURCES}
          ariaLabel="Google credential"
          className="self-start"
        />
      )}
      <p className="text-xs text-foreground-muted">
        <WithCode text={loginHint(provider, name, value, vertexSource)} />
      </p>
      {value === 'browser' && alternative && (
        <p className="text-xs text-foreground-muted">
          {alternative.question}{' '}
          <button
            type="button"
            className="cursor-pointer text-foreground underline underline-offset-2"
            onClick={() => choose(alternative.kind)}
          >
            {alternative.action}
          </button>
        </p>
      )}
      {value === 'vertex' && vertexSource === 'this-computer' && (
        <p className="flex items-start gap-2 text-xs" role="note">
          <TriangleAlert className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
          This gives the machine all of your Google Cloud access, and agents there run any command
          they choose. A key for a Vertex-only service account gives it only Vertex AI.
        </p>
      )}
      {vertexKey && (
        <>
          <Textarea
            aria-label="Service account key"
            autoComplete="off"
            spellCheck={false}
            placeholder='{"type": "service_account", …}'
            className="max-h-32 font-mono text-xs [-webkit-text-security:disc]"
            value={credential}
            onChange={(event) => {
              setCredential(event.target.value);
              setFile(null);
            }}
          />
          {filePicker}
        </>
      )}
      {value === 'vertex' && (
        <div className="flex gap-2">
          <label className="flex-1 space-y-1 text-xs text-foreground-muted">
            <span>Google Cloud project</span>
            <Input
              aria-label="Google Cloud project"
              placeholder="my-gcp-project"
              value={project}
              onChange={(event) => setProject(event.target.value)}
            />
          </label>
          <label className="w-32 space-y-1 text-xs text-foreground-muted">
            <span>Region</span>
            <Input
              aria-label="Region"
              value={region}
              onChange={(event) => setRegion(event.target.value)}
            />
          </label>
        </div>
      )}
      {value === 'auth-json' && filePicker}
      {(value === 'setup-token' || value === 'api-key') && (
        <Input
          type="password"
          aria-label={shown.label}
          placeholder={shown.label}
          autoComplete="off"
          autoFocus
          value={credential}
          onChange={(event) => setCredential(event.target.value)}
        />
      )}
      <p className="text-xs text-foreground-muted">
        {value === 'browser' ? notes.browser : notes.sealed}
      </p>
      {error && (
        <p role="alert" className="flex items-start gap-2 text-xs text-destructive">
          <CircleAlert className="mt-0.5 size-3.5 shrink-0" />
          <span className="min-w-0 wrap-anywhere">{error}</span>
        </p>
      )}
      <div>
        <Button onClick={start} disabled={!ready}>
          Start with {name}
        </Button>
      </div>
    </>
  );
}
