import type { DefaultRoutingMode } from '@switch-console/switch-client/contracts/room-settings';
import { useEffect, useRef, useState } from 'react';
import type {
  DecisionSaveResult,
  DecisionSettings,
  DecisionSettingsInput,
  DecisionTestInput,
  DecisionTestOutcome,
  DefaultRouting,
} from '../contracts/decision-routing';
import {
  appliesText,
  type DecisionForm,
  type DefaultRoutingChoice,
  defaultRoutingHint,
  defaultRoutingLabel,
  formFor,
  formProblem,
  formUnchanged,
  inputFor,
  refusalText,
  serverModelDetail,
  serverModelName,
  testInputFor,
  testOutcomeText,
} from '../model/decision-routing';
import { DEFAULT_ROUTING_MODES } from '../model/room-routing';
import { Alert, AlertDescription } from '../primitives/alert';
import { Button } from '../primitives/button';
import { Checkbox } from '../primitives/checkbox';
import { Field, FieldDescription, FieldGroup, FieldLabel } from '../primitives/field';
import { Input } from '../primitives/input';
import { RadioChoice, RadioGroup } from '../primitives/radio-group';
import { Spinner } from '../primitives/spinner';

/**
 * How Settings → Message routing reaches the workspace's settings, for the
 * workspace the app has selected. A read or write that fails throws; a save
 * the server refuses for its values answers `refused` with why.
 */
export type MessageRoutingHost = {
  /** A failure in words, or `fallback` when it says nothing better. */
  describe: (cause: unknown, fallback: string) => string;
  /** The workspace's default routing; null from a server that predates it. */
  loadDefaultRouting: () => Promise<DefaultRouting | null>;
  saveDefaultRouting: (mode: DefaultRoutingMode | null) => Promise<DefaultRouting>;
  /** Where Auto-route's decisions come from; null from a server without Auto-route. */
  loadSettings: () => Promise<DecisionSettings | null>;
  saveSettings: (input: DecisionSettingsInput) => Promise<DecisionSaveResult>;
  testSettings: (input: DecisionTestInput) => Promise<DecisionTestOutcome>;
};

type Loaded<T> =
  | { phase: 'loading' }
  | { phase: 'loaded'; value: T }
  | { phase: 'failed'; message: string };

function useLoaded<T>(
  load: () => Promise<T>,
  fallback: string,
  describe: MessageRoutingHost['describe']
) {
  const [state, setState] = useState<Loaded<T>>({ phase: 'loading' });
  // Read once per mount, as the host was then: the page is keyed on its workspace.
  const first = useRef({ load, fallback, describe });
  useEffect(() => {
    let cancelled = false;
    const once = first.current;
    once.load().then(
      (value) => {
        if (!cancelled) setState({ phase: 'loaded', value });
      },
      (cause: unknown) => {
        if (!cancelled) {
          setState({ phase: 'failed', message: once.describe(cause, once.fallback) });
        }
      }
    );
    return () => {
      cancelled = true;
    };
  }, []);
  return [state, setState] as const;
}

/**
 * A workspace's message routing, for its admins: the routing every room that
 * hasn't chosen its own follows, and where Auto-route's decisions come from.
 * The model is the server's; a self-hosted server may let the workspace use
 * its own decision endpoint instead, tested before it is saved. On Switch
 * Cloud there is nothing to choose there, so the page only says which model
 * is used.
 */
export function MessageRoutingSettings({ host }: { host: MessageRoutingHost }) {
  return (
    <div className="flex flex-col gap-8">
      <DefaultRoutingSection host={host} />
      <DecisionSourceSection host={host} />
    </div>
  );
}

function SectionHeading({ title, description }: { title: string; description: string }) {
  return (
    <div className="flex flex-col gap-0.5">
      <h2 className="text-sm font-semibold text-foreground">{title}</h2>
      <p className="text-xs text-foreground-muted">{description}</p>
    </div>
  );
}

const DEFAULT_CHOICES: DefaultRoutingChoice[] = ['server_default', ...DEFAULT_ROUTING_MODES];

function DefaultRoutingSection({ host }: { host: MessageRoutingHost }) {
  const [state, setState] = useLoaded(
    host.loadDefaultRouting,
    'Could not load the default routing.',
    host.describe
  );
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (state.phase === 'loading') return <Spinner />;
  // A server that predates a workspace default has nothing to show here.
  if (state.phase === 'loaded' && state.value === null) return null;

  const serverDefault =
    state.phase === 'loaded' && state.value !== null ? state.value.serverDefault : null;
  const current: DefaultRoutingChoice =
    state.phase === 'loaded' && state.value !== null
      ? (state.value.mode ?? 'server_default')
      : 'server_default';

  const choose = async (next: DefaultRoutingChoice) => {
    if (next === current) return;
    setSaving(true);
    setError(null);
    try {
      const saved = await host.saveDefaultRouting(next === 'server_default' ? null : next);
      setState({ phase: 'loaded', value: saved });
    } catch (cause) {
      setError(host.describe(cause, 'Could not change the default routing.'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="flex flex-col gap-3" aria-label="Default routing">
      <SectionHeading
        title="Default routing for rooms"
        description="What happens to a message that tags no agent, in every room that hasn’t chosen its own routing. Changing it changes all of them. One agent is chosen room by room."
      />
      {state.phase === 'failed' ? (
        <Alert variant="destructive">
          <AlertDescription>{state.message}</AlertDescription>
        </Alert>
      ) : (
        <RadioGroup
          value={current}
          onValueChange={(value) => void choose(value as DefaultRoutingChoice)}
          disabled={saving}
          className="gap-2.5"
          aria-label="Default routing"
        >
          {DEFAULT_CHOICES.map((choice) => (
            <RadioChoice
              key={choice}
              value={choice}
              label={defaultRoutingLabel(choice, serverDefault)}
              hint={defaultRoutingHint(choice)}
            />
          ))}
        </RadioGroup>
      )}
      {saving && <span className="text-xs text-foreground-muted">Saving…</span>}
      {error !== null && <p className="text-xs text-destructive">Not changed — {error}</p>}
    </section>
  );
}

type TestState =
  | { phase: 'idle' }
  | { phase: 'testing' }
  | { phase: 'done'; outcome: DecisionTestOutcome }
  | { phase: 'failed'; message: string };

function DecisionSourceSection({ host }: { host: MessageRoutingHost }) {
  const [state, setState] = useLoaded(
    host.loadSettings,
    'Could not load where Auto-route’s decisions come from.',
    host.describe
  );
  const [form, setForm] = useState<DecisionForm | null>(null);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [test, setTest] = useState<TestState>({ phase: 'idle' });

  useEffect(() => {
    if (state.phase === 'loaded' && state.value !== null) setForm(formFor(state.value));
  }, [state]);

  if (state.phase === 'loading') return <Spinner />;
  if (state.phase === 'failed') {
    return (
      <section className="flex flex-col gap-3" aria-label="Auto-route decisions">
        <SectionHeading
          title="Auto-route decisions"
          description="Where Auto-route’s picks come from."
        />
        <Alert variant="destructive">
          <AlertDescription>{state.message}</AlertDescription>
        </Alert>
      </section>
    );
  }
  const settings = state.value;
  if (settings === null) {
    return (
      <section className="flex flex-col gap-3" aria-label="Auto-route decisions">
        <SectionHeading
          title="Auto-route decisions"
          description="Where Auto-route’s picks come from."
        />
        <p className="text-sm text-foreground-muted">Auto-route isn’t available on this server.</p>
      </section>
    );
  }

  const detail = serverModelDetail(settings);

  if (!settings.endpointAllowed) {
    return (
      <section className="flex flex-col gap-3" aria-label="Auto-route decisions">
        <SectionHeading
          title="Auto-route decisions"
          description="Where Auto-route’s picks come from."
        />
        <p className="text-sm text-foreground" aria-label="Model that applies">
          {appliesText(settings)}
        </p>
        {detail !== null && <p className="text-xs text-foreground-muted">Model {detail}.</p>}
        {actionError !== null && (
          <p className="text-xs text-destructive">Not saved — {actionError}</p>
        )}
      </section>
    );
  }
  if (form === null) return <Spinner />;

  const edit = (changes: Partial<DecisionForm>) => {
    setForm({ ...form, ...changes });
    setSaved(false);
    setActionError(null);
    setTest({ phase: 'idle' });
  };

  const save = async () => {
    setBusy(true);
    setActionError(null);
    try {
      const result = await host.saveSettings(inputFor(form));
      if (result.kind === 'saved') {
        setState({ phase: 'loaded', value: result.settings });
        setForm(formFor(result.settings));
        setSaved(true);
      } else {
        setActionError(refusalText(result.refusal));
        // The server's own word on what it allows, which a refusal may have changed.
        if (result.refusal.code === 'endpoint_not_allowed') {
          const reloaded = await host.loadSettings();
          setState({ phase: 'loaded', value: reloaded });
        }
      }
    } catch (cause) {
      setActionError(host.describe(cause, 'Could not save.'));
    } finally {
      setBusy(false);
    }
  };

  const testable = testInputFor(form, settings);
  const runTest = async () => {
    if (!('input' in testable)) return;
    setTest({ phase: 'testing' });
    try {
      setTest({ phase: 'done', outcome: await host.testSettings(testable.input) });
    } catch (cause) {
      setTest({ phase: 'failed', message: host.describe(cause, 'Could not run the test.') });
    }
  };

  const problem = formProblem(form, settings);
  const keyText = settings.backend === 'endpoint' && settings.hasKey ? 'a key is stored' : null;

  return (
    <section className="flex flex-col gap-4" aria-label="Auto-route decisions">
      <SectionHeading
        title="Auto-route decisions"
        description="Where Auto-route’s picks come from: the model this server runs, or a decision service your workspace runs."
      />
      <p className="text-sm text-foreground" aria-label="Model that applies">
        {appliesText(settings)}
      </p>

      <RadioGroup
        value={form.choice}
        onValueChange={(value) => edit({ choice: value as DecisionForm['choice'] })}
        disabled={busy}
        className="gap-2.5"
        aria-label="Where decisions come from"
      >
        <RadioChoice
          value="server_default"
          label={`This server’s model: ${serverModelName(settings)}`}
          hint={`${detail !== null ? `Model ${detail}. ` : ''}Chosen by whoever runs this server.`}
        />
        <RadioChoice
          value="endpoint"
          label="Your own endpoint"
          hint="A decision service you run. Room messages are sent to it."
        />
      </RadioGroup>

      {form.choice === 'endpoint' && (
        <FieldGroup>
          <Field>
            <FieldLabel htmlFor="decision-endpoint">Endpoint URL</FieldLabel>
            <Input
              id="decision-endpoint"
              value={form.endpoint}
              placeholder="https://decision.example.com"
              spellCheck={false}
              autoComplete="off"
              onChange={(e) => edit({ endpoint: e.target.value })}
            />
          </Field>
          <Field>
            <FieldLabel htmlFor="decision-key">
              API key (optional)
              {keyText !== null && (
                <span className="ml-1 font-normal text-foreground-muted">({keyText})</span>
              )}
            </FieldLabel>
            <Input
              id="decision-key"
              type="password"
              autoComplete="new-password"
              spellCheck={false}
              placeholder={keyText !== null ? 'Leave blank to keep the stored key' : ''}
              value={form.apiKey}
              onChange={(e) => edit({ apiKey: e.target.value })}
            />
            {keyText !== null && (
              <label className="flex items-center gap-2 text-xs text-foreground-muted">
                <Checkbox
                  checked={form.clearApiKey}
                  disabled={form.apiKey.trim() !== ''}
                  onCheckedChange={(checked) => edit({ clearApiKey: checked === true })}
                />
                Remove the stored key
              </label>
            )}
          </Field>
          <Field>
            <FieldLabel htmlFor="decision-threshold">Confidence threshold</FieldLabel>
            <Input
              id="decision-threshold"
              inputMode="decimal"
              className="w-32"
              placeholder="Default"
              value={form.threshold}
              onChange={(e) => edit({ threshold: e.target.value })}
            />
            <FieldDescription className="text-xs">
              Between 0 and 1. A pick less confident than this goes to nobody. Leave blank for the
              endpoint’s own.
            </FieldDescription>
          </Field>
        </FieldGroup>
      )}

      {problem !== null && <p className="text-xs text-foreground-muted">{problem}</p>}
      {actionError !== null && (
        <p className="text-xs text-destructive">Not saved — {actionError}</p>
      )}

      <div className="flex flex-wrap items-center gap-2">
        <Button
          size="sm"
          disabled={problem !== null || formUnchanged(form, settings) || busy}
          onClick={() => void save()}
        >
          {busy ? 'Saving…' : 'Save'}
        </Button>
        <Button
          variant="outline"
          size="sm"
          disabled={!('input' in testable) || test.phase === 'testing' || busy}
          title={'blocked' in testable ? testable.blocked : undefined}
          onClick={() => void runTest()}
        >
          {test.phase === 'testing' ? 'Testing…' : 'Test'}
        </Button>
        {saved && actionError === null && (
          <span className="text-xs text-foreground-muted">Saved.</span>
        )}
      </div>

      <TestResult state={test} />
    </section>
  );
}

function TestResult({ state }: { state: TestState }) {
  if (state.phase === 'idle' || state.phase === 'testing') return null;
  const failed = state.phase === 'failed' || !state.outcome.ok;
  const text = state.phase === 'failed' ? state.message : testOutcomeText(state.outcome);
  return (
    <p
      role="status"
      aria-label="Test result"
      className={failed ? 'text-sm text-destructive' : 'text-sm text-foreground'}
    >
      {failed ? `Test failed — ${text}` : text}
    </p>
  );
}
