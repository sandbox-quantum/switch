import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { CircleAlert, CircleCheck, KeyRound, TriangleAlert, Upload } from 'lucide-react';
import { type ReactNode, useEffect, useRef, useState } from 'react';
import type {
  BrowserSignInHost,
  BrowserSignInState,
  MachineLoginInput,
} from '../contracts/machine-logins';
import { copilotHostOf, copilotLoginCredential } from '../model/copilot-host';
import {
  EMPTY_JUNIE_SERVICE_ACCOUNT,
  junieServiceAccountCredential,
  junieServiceAccountReady,
} from '../model/junie-service-account';
import {
  KIRO_ACCOUNTS,
  KIRO_SIGN_IN_DRAFT,
  kiroAccountName,
  type KiroAccount,
  type KiroSignInDraft,
  kiroSignInOptions,
} from '../model/kiro-sign-in';
import type { ModelKeySupport } from '../model/model-key-login';
import {
  browserAlternative,
  type LoginKind,
  type LoginKindOption,
  loginHint,
} from '../model/provider-catalogue';
import { signInFileCredential } from '../model/seal-login';
import {
  googleCredentialsAs,
  ownSignInWarning,
  VERTEX_DEFAULT_REGION,
  VERTEX_SOURCES,
  type VertexSource,
  vertexFrom,
} from '../model/vertex-login';
import { Button } from '../primitives/button';
import { Input } from '../primitives/input';
import { SegmentedControl } from '../primitives/segmented-control';
import { Spinner } from '../primitives/spinner';
import { Textarea } from '../primitives/textarea';
import { BrowserSignInPanel } from './browser-sign-in';
import {
  BedrockModelDefault,
  bedrockModelPlaceholder,
  keyIsServiceAccount,
  ModelKeyDetails,
  type ModelKeyDraft,
  modelKeyDraft,
  modelKeyDraftReady,
  ModelKeyProvider,
} from './model-key-fields';
import { isOpenCodeKey, OpenCodeKeySteps } from './opencode-key-steps';
import { WithCode } from './with-code';

/** Where an operation sent to a machine stands: still being worked on, done, or why not. */
export type OperationOutcome =
  | { state: 'pending' }
  | { state: 'succeeded' }
  | { state: 'failed'; message: string; code?: string };

/** The code a machine fails a login with when its provider turned it down, rather than leaving it unchecked. */
export const LOGIN_REJECTED = 'login_rejected';

/**
 * Gives a machine a provider login, on demand, and says whether the provider
 * signs in with it there. The app seals and sends it (`give`) and reads how
 * the machine took it up (`outcome`); the app keeps its machines under
 * `[...queryKey, 'machines']`, read again once the provider signs in.
 * An app that checks which key the login is sealed to says so in `sealing`,
 * and holds the login back until it has a key it trusts. A browser sign-in
 * is sealed by the machine itself, so `sealing` has no say over it.
 * A login the provider turned down (`LOGIN_REJECTED`) is taken back at once
 * (`withdraw`), so a refused login is never kept; one that merely could not
 * be checked stays.
 */
export function GiveMachineLogin({
  machineName,
  provider,
  providerName,
  account,
  kinds,
  modelKey,
  thisComputer,
  browser,
  browserNote,
  queryKey,
  give,
  outcome: readOutcome,
  withdraw,
  failureText,
  sealing,
  onClose,
  title,
  hint,
  succeededText,
  vertexRegion,
}: {
  machineName: string;
  provider: string;
  providerName: string;
  /** Whose account its browser sign-in is with (`browserSignInAccount`). */
  account: string;
  /** The ways the app can give this provider's login, the first picked at first. */
  kinds: LoginKindOption[];
  /** How the provider takes a model provider's key, where `kinds` offers one; else null. */
  modelKey: ModelKeySupport | null;
  /** The app runs on a computer whose own Google sign-in it reads and sends (Console); in a browser that sign-in's file is given instead. */
  thisComputer: boolean;
  /** How the app runs a browser sign-in on the machine, when `kinds` offers one; else null. */
  browser: BrowserSignInHost | null;
  /** Why the machine is not offered a browser sign-in it would be with an update; else null. */
  browserNote: string | null;
  queryKey: readonly unknown[];
  /** Seals and sends the login; answers the operation the machine takes it up with. */
  give: (login: MachineLoginInput) => Promise<string>;
  outcome: (operationId: string) => Promise<OperationOutcome>;
  /** Takes back the login given to the machine for this provider. */
  withdraw: () => Promise<void>;
  failureText: (error: unknown, fallback: string) => string;
  /** Which key the login is sealed to (`note`), and whether that key is trusted (`ready`). */
  sealing: { note: ReactNode; ready: boolean } | null;
  onClose: () => void;
  /** The form's heading, where "Sign in with <provider>" would not say what it gives (a box model login). */
  title?: string;
  /** What to give, said above the fields, in place of the provider's own `loginHint`. */
  hint?: string;
  /** Said once the machine took the login up, in place of "<provider> signs in on <machine>". */
  succeededText?: string;
  /** The one region a Vertex AI login may name here, and why (`fixedVertexRegion`); absent where any may. */
  vertexRegion?: { region: string; why: string } | null;
}) {
  const queryClient = useQueryClient();
  const [kind, setKind] = useState<LoginKind>(kinds[0]!.value);
  const [credential, setCredential] = useState('');
  const [vertexSource, setVertexSource] = useState<VertexSource>('key');
  const [project, setProject] = useState('');
  const [typedRegion, setRegion] = useState(VERTEX_DEFAULT_REGION);
  const region = vertexRegion ? vertexRegion.region : typedRegion;
  const [modelLogin, setModelLogin] = useState<ModelKeyDraft | null>(() =>
    modelKey ? modelKeyDraft(modelKey) : null
  );
  const [bedrock, setBedrock] = useState({ region: '', model: '' });
  // Junie's API key login can hold a JetBrains service account instead.
  const [junieAccount, setJunieAccount] = useState<typeof EMPTY_JUNIE_SERVICE_ACCOUNT | null>(null);
  const [pickedFile, setPickedFile] = useState<string | null>(null);
  const [pickError, setPickError] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const [operationId, setOperationId] = useState<string | null>(null);
  const announced = useRef<string | null>(null);
  const [signInId, setSignInId] = useState<string | null>(null);
  const [kiro, setKiro] = useState<KiroSignInDraft>(KIRO_SIGN_IN_DRAFT);
  // A Copilot token's GHE.com tenant, where it was made in one; empty for github.com.
  const [copilotHost, setCopilotHost] = useState('');
  const gheTenant = provider === 'copilot' && kind === 'api-key' ? copilotHostOf(copilotHost) : '';
  const name = providerName;
  // Kiro signs in with the account a person's Kiro account was made with, chosen here.
  const kiroChoice = provider === 'kiro' && kind === 'browser' ? kiroSignInOptions(kiro) : null;
  const signInAccount = provider === 'kiro' ? kiroAccountName(kiro.via) : account;
  const alternative = browserAlternative(provider, kinds);
  if (kinds.some((each) => each.value === 'browser') && !browser)
    throw new Error('A browser sign-in is offered without a way to run it.');
  if (kinds.some((each) => each.value === 'model-key') && !modelKey)
    throw new Error('A model provider key is offered without the model providers it can be for.');

  // A Vertex AI login's Google credential given in the form, rather than read from this computer.
  const googleJson =
    kind === 'vertex' && vertexFrom(vertexSource, thisComputer) !== 'this-computer';

  const giving = useMutation({
    mutationFn: () => {
      if (kind === 'browser') throw new Error('A browser sign-in is started, not given.');
      if (googleJson) googleCredentialsAs(credential, vertexSource);
      const login: MachineLoginInput =
        kind === 'vertex'
          ? {
              source: 'vertex',
              project,
              region,
              credentials: googleJson
                ? { from: 'key', json: credential }
                : { from: 'this-computer' },
            }
          : kind === 'this-computer'
            ? { source: 'this-computer' }
            : kind === 'model-key'
              ? { source: 'model-key', key: credential, ...modelLogin! }
              : kind === 'bedrock'
                ? { source: 'bedrock', key: credential, ...bedrock }
                : junieAccount && kind === 'api-key'
                  ? {
                      source: 'typed',
                      kind,
                      credential: junieServiceAccountCredential(junieAccount),
                    }
                  : {
                      source: 'typed',
                      kind,
                      credential: gheTenant
                        ? copilotLoginCredential(credential, gheTenant)
                        : credential,
                    };
      return give(login);
    },
    // The login stays in its field while the machine checks it, to correct if it is refused.
    onSuccess: (id) => setOperationId(id),
  });

  const outcome = useQuery({
    queryKey: [...queryKey, 'machine-login', operationId],
    queryFn: () => readOutcome(operationId!),
    enabled: operationId !== null,
    refetchInterval: (query) => (query.state.data?.state === 'pending' ? 1500 : false),
  });

  const starting = useMutation({
    mutationFn: () => {
      if (kiroChoice && 'problem' in kiroChoice) throw new Error(kiroChoice.problem);
      return browser!.start(kiroChoice?.options);
    },
    onSuccess: (id) => setSignInId(id),
  });
  const signIn = useQuery({
    queryKey: [...queryKey, 'browser-sign-in', signInId],
    queryFn: () => browser!.read(signInId!),
    enabled: signInId !== null,
    refetchInterval: (query) => (ended(query.state.data) ? false : 1500),
  });
  const signInState: BrowserSignInState =
    signInId === null ? { state: 'starting' } : (signIn.data ?? { state: 'starting' });
  const signingIn = starting.isPending || (signInId !== null && !ended(signIn.data));

  const result = kind === 'browser' ? undefined : outcome.data;
  const refused = result?.state === 'failed' && result.code === LOGIN_REJECTED;
  const takingBack = useMutation({
    mutationFn: () => withdraw(),
    onSettled: () => void queryClient.invalidateQueries({ queryKey }),
  });
  const { mutate: takeBack, reset: resetTakeBack } = takingBack;
  const takenBack = useRef<string | null>(null);
  useEffect(() => {
    if (!refused || takenBack.current === operationId) return;
    takenBack.current = operationId;
    takeBack();
  }, [refused, operationId, takeBack]);
  const succeeded =
    kind === 'browser' ? signIn.data?.state === 'succeeded' : result?.state === 'succeeded';
  const signedInWithLogin = succeeded && kind !== 'browser';
  const settledId = kind === 'browser' ? signInId : operationId;
  // Once taken up, the login is not kept here.
  useEffect(() => {
    if (!signedInWithLogin) return;
    setCredential('');
    setPickedFile(null);
    setJunieAccount((draft) => draft && EMPTY_JUNIE_SERVICE_ACCOUNT);
  }, [signedInWithLogin]);
  // The machine now reports the provider ready: show it without waiting for the next poll.
  useEffect(() => {
    if (!succeeded || announced.current === settledId) return;
    announced.current = settledId;
    void queryClient.invalidateQueries({ queryKey: [...queryKey, 'machines'] });
  }, [succeeded, settledId, queryClient, queryKey]);
  const waiting =
    giving.isPending || (operationId !== null && (!result || result.state === 'pending'));
  const junieServiceAccount = junieAccount !== null && kind === 'api-key';
  const needsCredential =
    kind === 'vertex'
      ? googleJson
      : kind !== 'this-computer' && kind !== 'browser' && !junieServiceAccount;
  // Pasted or picked as JSON: a Vertex AI login's Google credential, or a box model login's service account key.
  const serviceAccountKey =
    googleJson ||
    (kind === 'model-key' && modelLogin !== null && keyIsServiceAccount(modelLogin.provider));
  const ownSignIn = kind === 'vertex' && vertexSource === 'own';
  const jsonName = ownSignIn ? 'Google sign-in' : 'Service account key';
  const ready =
    (sealing === null || sealing.ready) &&
    (!needsCredential || credential.trim() !== '') &&
    (kind !== 'vertex' || (project.trim() !== '' && region.trim() !== '')) &&
    (kind !== 'model-key' || (modelKey !== null && modelKeyDraftReady(modelKey, modelLogin!))) &&
    (kind !== 'bedrock' || bedrock.region.trim() !== '') &&
    (!junieServiceAccount || junieServiceAccountReady(junieAccount)) &&
    gheTenant !== null;

  const chooseKind = (next: LoginKind) => {
    setKind(next);
    setCredential('');
    setPickedFile(null);
    setPickError(null);
    setModelLogin(modelKey ? modelKeyDraft(modelKey) : null);
    setBedrock({ region: '', model: '' });
    setJunieAccount(null);
    giving.reset();
    setOperationId(null);
    resetTakeBack();
    starting.reset();
    setSignInId(null);
    setKiro(KIRO_SIGN_IN_DRAFT);
    setCopilotHost('');
  };

  const pickKey = async (file: File | undefined) => {
    if (!file) return;
    setPickError(null);
    if (file.size > 16384) {
      setPickError(
        `${file.name} is too large to be a ${kind === 'auth-json' ? 'sign-in file' : ownSignIn ? 'Google sign-in' : 'service account key'}.`
      );
      return;
    }
    try {
      const text = await file.text();
      setCredential(kind === 'auth-json' ? signInFileCredential(text) : text);
      setPickedFile(file.name);
      giving.reset();
    } catch (error) {
      setPickError(
        failureText(
          error,
          kind === 'auth-json' ? `${file.name} cannot be used.` : `Could not read ${file.name}.`
        )
      );
    }
  };

  return (
    <div className="space-y-3 rounded-lg border bg-background-1 p-3 text-sm" role="group">
      <div className="flex items-center gap-2">
        <KeyRound className="size-4 text-foreground-muted" />
        <span>{title ?? `Sign in with ${name}`}</span>
      </div>
      {/* Signed in with a key or file: nothing left to fill in, only the outcome and Done. */}
      {!signedInWithLogin && (
        <>
          {kinds.length > 1 && (
            <SegmentedControl
              value={kind}
              onChange={chooseKind}
              options={kinds}
              ariaLabel={`${name} login`}
            />
          )}
          {kind === 'vertex' && (
            <SegmentedControl
              value={vertexSource}
              onChange={(next) => {
                setVertexSource(next);
                setCredential('');
                setPickedFile(null);
                setPickError(null);
                giving.reset();
              }}
              options={VERTEX_SOURCES}
              ariaLabel="Google credential"
            />
          )}
          {browserNote && (
            <p className="text-xs text-foreground-muted" role="note">
              {browserNote}
            </p>
          )}
          {isOpenCodeKey(provider, kind) ? (
            <OpenCodeKeySteps />
          ) : (
            <p className="text-xs text-foreground-muted">
              <WithCode
                text={
                  hint ??
                  loginHint(
                    provider,
                    name,
                    kind,
                    vertexFrom(vertexSource, thisComputer),
                    modelKey?.baseUrl === true
                  )
                }
              />
            </p>
          )}
          {kind === 'model-key' && modelKey && modelLogin && (
            <ModelKeyProvider
              support={modelKey}
              draft={modelLogin}
              disabled={waiting}
              onChange={(next) => {
                // A service account key's JSON is no API key, nor the other way round.
                if (
                  keyIsServiceAccount(next.provider) !== keyIsServiceAccount(modelLogin.provider)
                ) {
                  setCredential('');
                  setPickedFile(null);
                  setPickError(null);
                }
                setModelLogin(next);
                giving.reset();
              }}
            />
          )}
          {kiroChoice && !succeeded && (
            <div className="space-y-2">
              <SegmentedControl<KiroAccount>
                value={kiro.via}
                onChange={(via) => {
                  setKiro({ ...kiro, via });
                  starting.reset();
                  setSignInId(null);
                }}
                options={KIRO_ACCOUNTS.map((each) => ({ ...each, disabled: signingIn }))}
                ariaLabel="Kiro account"
              />
              <p className="text-xs text-foreground-muted">
                Choose the one your Kiro account was made with: signing in with another makes a new,
                empty Kiro account.
              </p>
              {kiro.via === 'identity-center' && (
                <div className="flex gap-2">
                  <label className="flex-1 space-y-1 text-xs text-foreground-muted">
                    <span>Start URL</span>
                    <Input
                      aria-label="Identity Center start URL"
                      placeholder="https://my-org.awsapps.com/start"
                      value={kiro.startUrl}
                      onChange={(event) => setKiro({ ...kiro, startUrl: event.target.value })}
                      disabled={signingIn}
                    />
                  </label>
                  <label className="w-32 space-y-1 text-xs text-foreground-muted">
                    <span>Region</span>
                    <Input
                      aria-label="Identity Center region"
                      placeholder="us-east-1"
                      value={kiro.region}
                      onChange={(event) => setKiro({ ...kiro, region: event.target.value })}
                      disabled={signingIn}
                    />
                  </label>
                </div>
              )}
            </div>
          )}
          {kind === 'browser' && alternative && !succeeded && (
            <p className="text-xs text-foreground-muted">
              {alternative.question}{' '}
              <button
                type="button"
                className="cursor-pointer text-foreground underline underline-offset-2"
                onClick={() => chooseKind(alternative.kind)}
              >
                {alternative.action}
              </button>
            </p>
          )}
          {ownSignIn && (
            <p className="flex items-start gap-2 text-xs" role="note">
              <TriangleAlert className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
              {ownSignInWarning(machineName)}
            </p>
          )}
          {serviceAccountKey && (
            <div className="space-y-2">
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
                  setPickedFile(null);
                }}
                disabled={waiting}
              />
              <div className="flex items-center gap-2">
                <input
                  ref={fileInput}
                  type="file"
                  accept=".json,application/json"
                  className="hidden"
                  aria-label={`${jsonName} file`}
                  onChange={(event) => {
                    void pickKey(event.target.files?.[0]);
                    event.target.value = '';
                  }}
                />
                <Button
                  variant="outline"
                  size="sm"
                  disabled={waiting}
                  onClick={() => fileInput.current?.click()}
                >
                  <Upload className="mr-1.5 size-3.5" />
                  Pick a file…
                </Button>
                {pickedFile && (
                  <span className="text-xs text-foreground-muted">Read {pickedFile}</span>
                )}
              </div>
            </div>
          )}
          {kind === 'vertex' && (
            <div className="space-y-1">
              <div className="flex gap-2">
                <label className="flex-1 space-y-1 text-xs text-foreground-muted">
                  <span>Google Cloud project</span>
                  <Input
                    aria-label="Google Cloud project"
                    placeholder="my-gcp-project"
                    value={project}
                    onChange={(event) => setProject(event.target.value)}
                    disabled={waiting}
                  />
                </label>
                <label className="w-32 space-y-1 text-xs text-foreground-muted">
                  <span>Region</span>
                  <Input
                    aria-label="Region"
                    value={region}
                    onChange={(event) => setRegion(event.target.value)}
                    disabled={waiting || Boolean(vertexRegion)}
                  />
                </label>
              </div>
              {vertexRegion && <p className="text-xs text-foreground-muted">{vertexRegion.why}</p>}
            </div>
          )}
          {kind === 'auth-json' && (
            <div className="flex items-center gap-2">
              <input
                ref={fileInput}
                type="file"
                accept=".json,application/json"
                className="hidden"
                aria-label={`${name} sign-in file`}
                onChange={(event) => {
                  void pickKey(event.target.files?.[0]);
                  event.target.value = '';
                }}
              />
              <Button
                variant="outline"
                size="sm"
                disabled={waiting}
                onClick={() => fileInput.current?.click()}
              >
                <Upload className="mr-1.5 size-3.5" />
                Pick a file…
              </Button>
              {pickedFile && (
                <span className="text-xs text-foreground-muted">Read {pickedFile}</span>
              )}
            </div>
          )}
          {kind === 'browser' && (starting.isPending || signInId !== null) && (
            <BrowserSignInPanel
              key={signInId ?? 'starting'}
              machineName={machineName}
              provider={provider}
              providerName={name}
              account={signInAccount}
              state={signInState}
              sendCode={(code) => browser!.sendCode(signInId!, code)}
              openPage={browser!.openPage}
              failureText={failureText}
              centered={false}
            />
          )}
          {kind === 'browser' && starting.error && (
            <p className="flex items-start gap-2 text-xs" role="alert">
              <CircleAlert className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
              {failureText(starting.error, `The sign-in could not be started on ${machineName}.`)}
            </p>
          )}
          {provider === 'junie' && kind === 'api-key' && (
            <SegmentedControl
              value={junieServiceAccount ? 'service-account' : 'key'}
              onChange={(next) =>
                setJunieAccount(next === 'service-account' ? EMPTY_JUNIE_SERVICE_ACCOUNT : null)
              }
              options={[
                { value: 'key', label: 'Junie API key' },
                { value: 'service-account', label: 'JetBrains service account' },
              ]}
              ariaLabel="Junie API key or service account"
            />
          )}
          {junieServiceAccount && (
            <div className="flex flex-wrap gap-2">
              <label className="min-w-40 flex-1 space-y-1 text-xs text-foreground-muted">
                <span>Client ID</span>
                <Input
                  aria-label="Client ID"
                  autoComplete="off"
                  spellCheck={false}
                  value={junieAccount.id}
                  onChange={(event) => setJunieAccount({ ...junieAccount, id: event.target.value })}
                  disabled={waiting}
                />
              </label>
              <label className="min-w-40 flex-1 space-y-1 text-xs text-foreground-muted">
                <span>Client secret</span>
                <Input
                  type="password"
                  aria-label="Client secret"
                  autoComplete="off"
                  value={junieAccount.secret}
                  onChange={(event) =>
                    setJunieAccount({ ...junieAccount, secret: event.target.value })
                  }
                  disabled={waiting}
                />
              </label>
              <label className="min-w-40 flex-1 space-y-1 text-xs text-foreground-muted">
                <span>Workspace ID (optional)</span>
                <Input
                  aria-label="Workspace ID"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder="The account's default"
                  value={junieAccount.workspace}
                  onChange={(event) =>
                    setJunieAccount({ ...junieAccount, workspace: event.target.value })
                  }
                  disabled={waiting}
                />
              </label>
            </div>
          )}
          {kind !== 'this-computer' &&
            kind !== 'vertex' &&
            kind !== 'auth-json' &&
            kind !== 'browser' &&
            !junieServiceAccount &&
            !serviceAccountKey && (
              <Input
                type="password"
                autoComplete="off"
                aria-label={
                  kind === 'setup-token'
                    ? 'Setup token'
                    : kind === 'api-key'
                      ? (kinds.find((each) => each.value === kind)?.label ?? 'API key')
                      : kind === 'bedrock'
                        ? 'Bedrock API key'
                        : 'API key'
                }
                placeholder={isOpenCodeKey(provider, kind) ? 'oc_sk_…' : undefined}
                value={credential}
                onChange={(event) => setCredential(event.target.value)}
                disabled={waiting}
              />
            )}
          {provider === 'copilot' && kind === 'api-key' && (
            <label className="block space-y-1 text-xs text-foreground-muted">
              <span>
                GHE.com host (only for a token made in GitHub Enterprise Cloud with data residency)
              </span>
              <Input
                aria-label="GHE.com host"
                autoComplete="off"
                spellCheck={false}
                placeholder="octocorp.ghe.com"
                value={copilotHost}
                onChange={(event) => setCopilotHost(event.target.value)}
                disabled={waiting}
              />
              {gheTenant === null && (
                <span className="block text-amber-600" role="alert">
                  Give the tenant&apos;s host, such as octocorp.ghe.com, or leave it empty for
                  github.com.
                </span>
              )}
            </label>
          )}
          {kind === 'model-key' && modelKey && modelLogin && (
            <ModelKeyDetails
              cli={provider}
              support={modelKey}
              draft={modelLogin}
              disabled={waiting}
              onChange={setModelLogin}
            />
          )}
          {kind === 'bedrock' && (
            <div className="flex flex-wrap gap-2">
              <label className="min-w-40 flex-1 space-y-1 text-xs text-foreground-muted">
                <span>Model (optional)</span>
                <Input
                  aria-label="Model"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder={bedrockModelPlaceholder(bedrock.region)}
                  value={bedrock.model}
                  onChange={(event) => setBedrock({ ...bedrock, model: event.target.value })}
                  disabled={waiting}
                />
                <BedrockModelDefault model={bedrock.model} region={bedrock.region} />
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
                  disabled={waiting}
                />
              </label>
            </div>
          )}
          {kind !== 'browser' && sealing?.note}
        </>
      )}
      {waiting && operationId !== null && (
        <p className="flex items-center gap-2 text-xs text-foreground-muted" role="status">
          <Spinner className="size-3.5" />
          Waiting for {machineName} to check the login…
        </p>
      )}
      {result?.state === 'succeeded' && (
        <p className="flex items-center gap-2 text-xs" role="status">
          <CircleCheck className="size-3.5 text-emerald-500" />
          {succeededText ?? `${name} signs in on ${machineName}.`}
        </p>
      )}
      {(pickError || giving.error || result?.state === 'failed') && (
        <p className="flex items-start gap-2 text-xs" role="alert">
          <CircleAlert className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
          {pickError ??
            (giving.error
              ? String(giving.error instanceof Error ? giving.error.message : giving.error)
              : result?.state === 'failed'
                ? result.message
                : null)}
        </p>
      )}
      {refused && takingBack.isSuccess && (
        <p className="text-xs text-foreground-muted" role="status">
          Switch did not keep this login on {machineName}.
        </p>
      )}
      {refused && takingBack.error && (
        <p className="flex items-start gap-2 text-xs" role="alert">
          <CircleAlert className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
          {failureText(
            takingBack.error,
            `Switch could not take this login back from ${machineName}. Remove it from the provider's row.`
          )}
        </p>
      )}
      <div className="flex justify-end gap-2">
        <Button variant="ghost" size="sm" onClick={onClose}>
          {succeeded ? 'Done' : 'Cancel'}
        </Button>
        {kind === 'browser' && !succeeded && !signingIn && (
          <Button
            size="sm"
            disabled={kiroChoice !== null && 'problem' in kiroChoice}
            title={kiroChoice && 'problem' in kiroChoice ? kiroChoice.problem : undefined}
            onClick={() => {
              setSignInId(null);
              starting.mutate();
            }}
          >
            {signInId === null && !starting.error ? 'Start sign-in' : 'Start again'}
          </Button>
        )}
        {kind !== 'browser' && !succeeded && (
          <Button
            size="sm"
            disabled={waiting || takingBack.isPending || !ready}
            onClick={() => {
              setOperationId(null);
              resetTakeBack();
              giving.mutate();
            }}
          >
            Sign in
          </Button>
        )}
      </div>
    </div>
  );
}

function ended(state: BrowserSignInState | undefined): boolean {
  return state?.state === 'succeeded' || state?.state === 'failed';
}
