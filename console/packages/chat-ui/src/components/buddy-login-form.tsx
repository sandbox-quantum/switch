import { TriangleAlert } from 'lucide-react';
import { useRef, useState } from 'react';
import type { MachineLoginInput } from '../contracts/machine-logins';
import { bedrockLoginCredential } from '../model/bedrock-login';
import { type ModelKeySupport, modelKeyLoginCredential } from '../model/model-key-login';
import { type LoginKind, type LoginKindOption, loginHint } from '../model/provider-catalogue';
import { signInFileCredential } from '../model/seal-login';
import {
  googleCredentialsAs,
  ownSignInWarning,
  VERTEX_DEFAULT_REGION,
  VERTEX_SOURCES,
  type VertexSource,
  vertexFrom,
  vertexLoginCredential,
} from '../model/vertex-login';
import { Button } from '../primitives/button';
import { Input } from '../primitives/input';
import { SegmentedControl } from '../primitives/segmented-control';
import { Textarea } from '../primitives/textarea';
import { GetStartedAlert } from './get-started';
import {
  keyIsServiceAccount,
  ModelKeyDetails,
  type ModelKeyDraft,
  modelKeyDraft,
  modelKeyDraftReady,
  ModelKeyProvider,
} from './model-key-fields';
import { isOpenCodeKey, OpenCodeKeySteps } from './opencode-key-steps';

/** What switch-buddy's provider is given: a login pasted or picked, or a browser sign-in on the machine. */
export type BuddyLogin = MachineLoginInput | 'browser';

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
 * here, as the account it signs in with ("Sign in with Claude"); the machine
 * runs it once it is up.
 */
export function BuddyLoginForm({
  provider,
  name,
  account,
  kinds,
  modelKey = null,
  vertexRegion,
  thisComputer,
  sealedNote,
  onStart,
  onUnusable,
}: {
  provider: string;
  name: string;
  /** Whose account its browser sign-in is with (`browserSignInAccount`), such as "ChatGPT". */
  account: string;
  /** The logins it can be given here, the first picked at first. */
  kinds: LoginKindOption[];
  /** How it takes a model provider key here (`modelKeyOn`), where `kinds` offers one. */
  modelKey?: ModelKeySupport | null;
  /** The one region a Vertex AI login may name here, and why (`fixedVertexRegion`); null where any may. */
  vertexRegion: { region: string; why: string } | null;
  /** The app runs on a computer whose own Google sign-in it reads and sends (Console); in a browser that sign-in's file is given instead. */
  thisComputer: boolean;
  /** What becomes of a login pasted or picked (`sealedLoginNote`). */
  sealedNote: string;
  onStart: (login: BuddyLogin) => void;
  /** What was given cannot be used, which is checked here before anything is sent. */
  onUnusable: (kind: LoginKind) => void;
}) {
  const [kind, setKind] = useState<LoginKind>(kinds[0]!.value);
  const shown = kinds.find((each) => each.value === kind) ?? kinds[0]!;
  const [credential, setCredential] = useState('');
  const [vertexSource, setVertexSource] = useState<VertexSource>('key');
  const [project, setProject] = useState('');
  const [typedRegion, setRegion] = useState(VERTEX_DEFAULT_REGION);
  const region = vertexRegion ? vertexRegion.region : typedRegion;
  const [file, setFile] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const picker = useRef<HTMLInputElement>(null);
  const value = shown.value;
  const browser = value === 'browser';
  // A Vertex AI login's Google credential given in the form, rather than read from this computer.
  const googleJson =
    value === 'vertex' && vertexFrom(vertexSource, thisComputer) !== 'this-computer';
  const ownSignIn = value === 'vertex' && vertexSource === 'own';
  const jsonName = ownSignIn ? 'Google sign-in' : 'Service account key';
  const modelKeyed = value === 'model-key' && modelKey !== null;
  const [draft, setDraft] = useState<ModelKeyDraft | null>(() =>
    modelKey ? modelKeyDraft(modelKey) : null
  );
  const [bedrock, setBedrock] = useState({ region: '', model: '' });
  // Pasted or picked as JSON: a Vertex AI login's Google credential, or a box model login's service account key.
  const serviceAccountKey =
    googleJson || (modelKeyed && draft !== null && keyIsServiceAccount(draft.provider));
  const needsCredential =
    googleJson ||
    value === 'setup-token' ||
    value === 'api-key' ||
    value === 'model-key' ||
    value === 'bedrock';
  const ready =
    browser || value === 'this-computer'
      ? true
      : modelKeyed
        ? credential.trim() !== '' && draft !== null && modelKeyDraftReady(modelKey, draft)
        : value === 'auth-json'
          ? credential !== ''
          : (!needsCredential || credential.trim() !== '') &&
            (value !== 'vertex' || (project.trim() !== '' && region.trim() !== '')) &&
            (value !== 'bedrock' || bedrock.region.trim() !== '');

  const choose = (next: LoginKind) => {
    setKind(next);
    setCredential('');
    setFile(null);
    setError(null);
  };

  const login = (): BuddyLogin => {
    if (browser) return 'browser';
    if (value === 'this-computer') return { source: 'this-computer' };
    if (value === 'vertex') {
      if (!googleJson)
        return { source: 'vertex', project, region, credentials: { from: 'this-computer' } };
      // Checked as the machine will check it, so a mistake is said here.
      vertexLoginCredential({ project, region, googleCredentials: credential });
      googleCredentialsAs(credential, vertexSource);
      return {
        source: 'vertex',
        project: project.trim(),
        region: region.trim(),
        credentials: { from: 'key', json: credential },
      };
    }
    if (value === 'auth-json') return { source: 'typed', kind: 'auth-json', credential };
    if (value === 'model-key') {
      if (!modelKeyed || !draft)
        throw new Error('Give a model provider key from AI providers, on the machine’s row.');
      // Checked as the machine will check it, so a mistake is said here.
      modelKeyLoginCredential({ ...draft, key: credential });
      return { source: 'model-key', ...draft, key: credential.trim() };
    }
    if (value === 'bedrock') {
      // Checked as the machine will check it, so a mistake is said here.
      bedrockLoginCredential({ ...bedrock, key: credential });
      return { source: 'bedrock', ...bedrock, key: credential.trim() };
    }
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
          `${picked.name} is too large to be a ${value === 'auth-json' ? 'sign-in file' : ownSignIn ? 'Google sign-in' : 'service account key'}.`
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
      <Button variant="outline" onClick={() => picker.current?.click()}>
        Choose JSON file
      </Button>
      <input
        ref={picker}
        type="file"
        hidden
        accept="application/json,.json"
        aria-label={value === 'auth-json' ? `${name} sign-in file` : `${jsonName} file`}
        onChange={(event) => {
          void pick(event.target.files?.[0]);
          event.target.value = '';
        }}
      />
      <span className="truncate text-xs text-foreground-muted">{file ?? 'No file chosen'}</span>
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
      {value === 'vertex' && (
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
      {isOpenCodeKey(provider, value) ? (
        <OpenCodeKeySteps />
      ) : (
        <p className="text-xs text-foreground-muted">
          {browser ? (
            `Sign in with your ${account} account`
          ) : (
            <WithCode
              text={loginHint(
                provider,
                name,
                value,
                vertexFrom(vertexSource, thisComputer),
                modelKey?.baseUrl === true
              )}
            />
          )}
        </p>
      )}
      {ownSignIn && (
        <p className="flex items-start gap-2 text-xs" role="note">
          <TriangleAlert className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
          {ownSignInWarning('the machine')}
        </p>
      )}
      {value === 'vertex' && (
        <div className="space-y-1">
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
                disabled={Boolean(vertexRegion)}
              />
            </label>
          </div>
          {vertexRegion && <p className="text-xs text-foreground-muted">{vertexRegion.why}</p>}
        </div>
      )}
      {serviceAccountKey && (
        <>
          <Textarea
            aria-label={jsonName}
            autoComplete="off"
            spellCheck={false}
            placeholder={
              ownSignIn ? '{"type": "authorized_user", …}' : '{"type": "service_account", …}'
            }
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
      {value === 'auth-json' && filePicker}
      {modelKeyed && draft && (
        <ModelKeyProvider
          support={modelKey}
          draft={draft}
          disabled={false}
          onChange={(next) => {
            // A service account key's JSON is no API key, nor the other way round.
            if (keyIsServiceAccount(next.provider) !== keyIsServiceAccount(draft.provider)) {
              setCredential('');
              setFile(null);
            }
            setDraft(next);
          }}
        />
      )}
      {(value === 'setup-token' || value === 'api-key' || value === 'bedrock' || modelKeyed) &&
        !serviceAccountKey && (
          <Input
            type="password"
            aria-label={
              modelKeyed ? 'API key' : value === 'bedrock' ? 'Bedrock API key' : shown.label
            }
            placeholder={isOpenCodeKey(provider, value) ? 'oc_sk_…' : shown.label}
            autoComplete="off"
            autoFocus
            value={credential}
            onChange={(event) => setCredential(event.target.value)}
          />
        )}
      {modelKeyed && draft && (
        <ModelKeyDetails support={modelKey} draft={draft} disabled={false} onChange={setDraft} />
      )}
      {value === 'bedrock' && (
        <div className="flex flex-wrap gap-2">
          <label className="min-w-40 flex-1 space-y-1 text-xs text-foreground-muted">
            <span>Model (optional)</span>
            <Input
              aria-label="Model"
              autoComplete="off"
              spellCheck={false}
              placeholder="eu.anthropic.claude-sonnet-5"
              value={bedrock.model}
              onChange={(event) => setBedrock({ ...bedrock, model: event.target.value })}
            />
          </label>
          <label className="w-36 space-y-1 text-xs text-foreground-muted">
            <span>AWS region</span>
            <Input
              aria-label="AWS region"
              autoComplete="off"
              spellCheck={false}
              placeholder="eu-central-1"
              value={bedrock.region}
              onChange={(event) => setBedrock({ ...bedrock, region: event.target.value })}
            />
          </label>
        </div>
      )}
      {!browser && <p className="text-xs text-foreground-muted">{sealedNote}</p>}
      {error && <GetStartedAlert>{error}</GetStartedAlert>}
      <div>
        <Button onClick={start} disabled={!ready}>
          {browser ? `Sign in with ${account}` : `Start with ${name}`}
        </Button>
      </div>
    </>
  );
}
