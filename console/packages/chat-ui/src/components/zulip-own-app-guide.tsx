import { useQuery } from '@tanstack/react-query';
import { ExternalLink } from 'lucide-react';
import { useEffect, useId, useRef, useState } from 'react';
import type {
  BridgeConfigField,
  ZulipAccount,
  ZulipAccountChecked,
  ZulipAccountToCheck,
  ZulipBot,
  ZulipBotChecked,
  ZulipServerInfo,
  ZulipTurnMode,
} from '../contracts/switch-servers';
import {
  readZuliprc,
  sameZulipOrg,
  type ZuliprcOf,
  zulipBotNameRefusal,
  zulipOrgAddress,
} from '../model/zuliprc';
import { Button } from '../primitives/button';
import { Field, FieldLabel } from '../primitives/field';
import { Input } from '../primitives/input';
import { Spinner } from '../primitives/spinner';
import { configText, GuideStatus, GuideStep, useSettled } from './own-app-guide-parts';
import { ZuliprcBox, zuliprcFileText } from './zuliprc-box';

/** What the app showing the guide provides: how it reaches the server and opens links. */
export type ZulipGuideHost = {
  /** Keeps one workspace's lookups apart from another's. */
  scope: string;
  /** `POST /collaborations/setup/zulip/server`. A refusal throws with the server's sentence. */
  checkServer: (serverUrl: string) => Promise<ZulipServerInfo>;
  /** `POST /collaborations/setup/zulip/account`: the account Switch is to make its bot with.
   * A refusal throws with the server's sentence. */
  checkAccount: (account: ZulipAccountToCheck) => Promise<ZulipAccountChecked>;
  /** `POST /collaborations/setup/zulip/check`, with the agent bots owner where one is given.
   * A refusal throws with the server's sentence. */
  checkBot: (bot: ZulipBot) => Promise<ZulipBotChecked>;
  docsUrl: string;
  openExternal: (url: string, failureTitle: string) => Promise<boolean>;
  describeError: (error: unknown, fallback: string) => string;
};

export type ZulipOwnAppGuideProps = {
  config: Record<string, string | boolean>;
  /** The platform's own description of the fields the guide asks for. */
  fields: readonly BridgeConfigField[];
  /** Fill in, or clear with null, a field the guide works out itself. */
  setField: (key: string, value: string | null) => void;
  /** Set, or clear with null, a field the person types into the guide. */
  setInput: (key: string, value: string | null) => void;
};

/** What became of the last zuliprc given: the bot it named, or why it was refused. Never the key. */
type ZuliprcOutcome = { kind: 'read'; email: string } | { kind: 'refused'; reason: string };

/** A zuliprc read for the organization of step 1: the account it names, or why it was refused. */
type AccountRead = { kind: 'read'; account: ZulipAccount } | { kind: 'refused'; reason: string };

const TURN_MODE_TEXT: Record<ZulipTurnMode, string> = {
  live: 'Switch shows live progress by editing its message.',
  reactions:
    'Your organization limits message editing, so Switch shows progress with a 👀 reaction and posts the answer as a new message. An admin can allow editing at any time under Organization settings, and Switch switches over by itself.',
};

/** A zuliprc's account, refused where the text is not one or names another organization. */
function zuliprcAccount(text: string, whose: ZuliprcOf, realm: ZulipServerInfo): AccountRead {
  const read = readZuliprc(text, whose);
  if (read.kind === 'refused') return read;
  const { email, key, site } = read.zuliprc;
  if (site !== null && !sameZulipOrg(site, realm.realmUrl)) {
    return {
      kind: 'refused',
      reason: `This zuliprc is for ${site}, not ${realm.realmUrl} from step 1. Use the zuliprc of ${whose === 'bot' ? 'a bot' : 'an account'} in ${realm.realmName}, or change the address in step 1.`,
    };
  }
  return { kind: 'read', account: { email, apiKey: key } };
}

/** One of the bot's credentials, typed by hand where there is no zuliprc to give. */
function CredentialField({
  fieldKey,
  fallbackLabel,
  secret,
  config,
  fields,
  setInput,
}: {
  fieldKey: string;
  fallbackLabel: string;
  secret: boolean;
} & Pick<ZulipOwnAppGuideProps, 'config' | 'fields' | 'setInput'>) {
  const field = fields.find((f) => f.key === fieldKey);
  const value = config[fieldKey];
  const inputId = `own-app-${fieldKey}`;
  return (
    <Field>
      <FieldLabel htmlFor={inputId}>{field?.label ?? fallbackLabel}</FieldLabel>
      <Input
        id={inputId}
        // The key is masked, so it is not left readable on screen.
        type={secret ? 'password' : 'text'}
        autoComplete={secret ? 'new-password' : 'off'}
        spellCheck={false}
        value={typeof value === 'string' ? value : ''}
        onChange={(e) => setInput(fieldKey, e.target.value === '' ? null : e.target.value)}
      />
    </Field>
  );
}

/** The two ways to connect: Switch makes its bot with the person's own account, or the
 * person gives a bot they made in Zulip. */
type Way = 'make' | 'own';

/** A zuliprc file's text, for `take`, or why it was refused: read only while the address it
 * was given for still stands. */
type ReadFile = (
  file: File,
  take: (text: string) => void,
  refuse: (reason: string) => void
) => Promise<void>;

/** What each way's steps are given: the organization of step 1 and the guide's own means. */
type StepsProps = Pick<ZulipOwnAppGuideProps, 'config' | 'fields' | 'setField' | 'setInput'> & {
  host: ZulipGuideHost;
  realm: ZulipServerInfo;
  readFile: ReadFile;
};

/** The fields each way fills in, cleared when its steps go: another way is chosen, or the
 * address changes, as an account belongs to one organization. */
const MAKE_FIELDS = ['server_url', 'owner_email', 'owner_api_key', 'new_bot_name'] as const;
const OWN_FIELDS = ['server_url', 'bot_email', 'api_key', 'owner_email', 'owner_api_key'] as const;

/**
 * What a query key holds in place of a secret, so the query cache never holds
 * the secret itself: one per guide, changing whenever the secret does.
 */
function useSecretRevision(secret: string): string {
  const guide = useId();
  const [seen, setSeen] = useState({ secret, revision: 0 });
  let revision = seen.revision;
  if (seen.secret !== secret) {
    revision = seen.revision + 1;
    setSeen({ secret, revision });
  }
  return `${guide}:${revision}`;
}

function useClearedOnLeaving(
  keys: readonly string[],
  setField: (key: string, value: string | null) => void
) {
  useEffect(
    () => () => {
      for (const key of keys) setField(key, null);
    },
    [keys, setField]
  );
}

function OpenInZulip({
  host,
  realm,
  hash,
  children,
}: {
  host: ZulipGuideHost;
  realm: ZulipServerInfo;
  hash: string;
  children: string;
}) {
  return (
    <Button
      size="sm"
      variant="outline"
      onClick={() => void host.openExternal(`${realm.realmUrl}/${hash}`, 'Could not open Zulip')}
    >
      {children}
      <ExternalLink className="size-3.5" />
    </Button>
  );
}

/**
 * Connecting Zulip, one step at a time: the organization's address, checked
 * against its server before anything else is asked; then, by default, the
 * person's own account, from its zuliprc, and a name, with which Switch makes
 * its Generic bot when Connect is pressed, and goes on to make each agent a bot
 * of its own. A server too old to make the bot is offered only the other way:
 * a bot the person made in Zulip, checked here, with an optional account for
 * the agents' bots.
 *
 * The organization's own address is filled in for the form only once all the
 * way chosen needs checks out, so Connect waits for it. A zuliprc's text goes
 * no further than {@link readZuliprc}: it is never kept. A key lives only in
 * the form, masked, or is held here, never shown, until Zulip accepts it.
 */
export function ZulipOwnAppGuide({
  host,
  config,
  fields,
  setField,
  setInput,
}: ZulipOwnAppGuideProps & { host: ZulipGuideHost }) {
  const { openExternal, describeError } = host;
  const canMake = fields.some((field) => field.key === 'new_bot_name');
  const [way, setWay] = useState<Way>(canMake ? 'make' : 'own');
  const [address, setAddress] = useState('');
  const [submitted, setSubmitted] = useState<string | null>(null);
  const [addressProblem, setAddressProblem] = useState<string | null>(null);
  // Counts changes of address: a zuliprc file whose reading outlasts one is
  // for the organization the address named before, and is dropped.
  const addressEdits = useRef(0);

  // A check stands until what it checked changes or the person asks again,
  // rather than running again, and flickering, whenever the window regains focus.
  const server = useQuery({
    queryKey: ['zulip-own-app-server', host.scope, submitted],
    queryFn: () => host.checkServer(submitted ?? ''),
    enabled: submitted !== null,
    retry: false,
    gcTime: 0,
    staleTime: Infinity,
  });
  // A check asked again that failed leaves the earlier answer in `data`; the
  // failure is what stands.
  const realm =
    submitted !== null && !server.isError && server.data?.supported ? server.data : null;

  /** Check the address typed, or with `again` the same one once more. */
  const submitAddress = (again: boolean) => {
    if (address.trim() === '') return;
    const found = zulipOrgAddress(address);
    if (found.kind === 'refused') {
      setSubmitted(null);
      setAddressProblem(found.reason);
      return;
    }
    setAddressProblem(null);
    if (found.url !== submitted) setSubmitted(found.url);
    else if (again && !server.isFetching) void server.refetch();
  };

  const editAddress = (next: string) => {
    addressEdits.current += 1;
    setAddress(next);
    setSubmitted(null);
    setAddressProblem(null);
  };

  const readFile: ReadFile = async (file, take, refuse) => {
    const startedAt = addressEdits.current;
    const read = await zuliprcFileText(file);
    if (addressEdits.current !== startedAt) return;
    if (read.kind === 'refused') refuse(read.reason);
    else take(read.text);
  };

  const addressFirst = (
    <p className="text-foreground-muted">
      {submitted !== null && server.data && !server.data.supported
        ? 'This needs an organization on Zulip 11.0 or later.'
        : "Enter your organization's address first."}
    </p>
  );
  const stepsProps = { host, config, fields, setField, setInput, readFile };
  return (
    <section className="space-y-2">
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-sm text-foreground-muted">Zulip bot setup</h3>
        <button
          type="button"
          className="flex items-center gap-1 text-xs text-foreground-muted underline underline-offset-2 hover:text-foreground"
          onClick={() => void openExternal(host.docsUrl, 'Could not open the setup guide')}
        >
          How to set up Zulip
          <ExternalLink className="size-3" />
        </button>
      </div>
      {canMake && (
        <p className="text-xs text-foreground-muted">
          {way === 'make'
            ? 'Switch makes its bot with your Zulip account. Made a bot for Switch already? '
            : 'Connecting a bot you made in Zulip. '}
          <button
            type="button"
            className="underline underline-offset-2 hover:text-foreground"
            onClick={() => setWay(way === 'make' ? 'own' : 'make')}
          >
            {way === 'make' ? 'Use your bot instead' : 'Let Switch make the bot instead'}
          </button>
        </p>
      )}
      <ol className="rounded-xl border border-border bg-background-1 p-4">
        <GuideStep n={1} title="Your organization's address" done={realm !== null}>
          <p>The address you open Zulip at.</p>
          <div className="flex items-end gap-2">
            <Field>
              <FieldLabel htmlFor="own-app-zulip-address" className="sr-only">
                Organization address
              </FieldLabel>
              <Input
                id="own-app-zulip-address"
                placeholder="https://zulip.example.com"
                autoComplete="url"
                spellCheck={false}
                value={address}
                onChange={(e) => editAddress(e.target.value)}
                onBlur={() => submitAddress(false)}
              />
            </Field>
            <Button
              size="sm"
              variant="outline"
              disabled={address.trim() === '' || server.isFetching}
              onClick={() => submitAddress(true)}
            >
              {server.isFetching && <Spinner className="size-3.5" />}
              Continue
            </Button>
          </div>
          {addressProblem !== null && <GuideStatus ok={false}>{addressProblem}</GuideStatus>}
          {submitted !== null && server.isFetching && (
            <p className="flex items-center gap-1.5 text-xs text-foreground-muted">
              <Spinner className="size-3" /> Checking the address with Zulip…
            </p>
          )}
          {submitted !== null && server.data && !server.isFetching && !server.isError && (
            <GuideStatus ok={server.data.supported}>
              {server.data.supported ? (
                <>
                  <b>{server.data.realmName}</b>, at {server.data.realmUrl}, on Zulip{' '}
                  {server.data.zulipVersion}.
                </>
              ) : (
                <>
                  <b>{server.data.realmName}</b> runs Zulip {server.data.zulipVersion}. Switch needs
                  Zulip 11.0 or later, so ask whoever runs your Zulip to upgrade it.
                </>
              )}
            </GuideStatus>
          )}
          {submitted !== null && server.isError && !server.isFetching && (
            <GuideStatus ok={false}>
              {describeError(server.error, 'Could not check that address.')}
            </GuideStatus>
          )}
        </GuideStep>
        {realm === null ? (
          (way === 'make'
            ? ['Give Switch your Zulip account', 'Name the bot']
            : ['Create a Generic bot', "Give Switch the bot's zuliprc", 'Check the bot']
          ).map((title, index) => (
            <GuideStep key={title} n={index + 2} title={title} done={false}>
              {addressFirst}
            </GuideStep>
          ))
        ) : way === 'make' ? (
          <MakeBotSteps key={realm.realmUrl} realm={realm} {...stepsProps} />
        ) : (
          <OwnBotSteps key={realm.realmUrl} realm={realm} {...stepsProps} />
        )}
      </ol>
    </section>
  );
}

/**
 * Switch making its bot: the person's own account, from its zuliprc, checked
 * with Zulip, and the bot's name. The account's email and key and the name go
 * into the form only once the account checks out and Zulip would take the name.
 */
function MakeBotSteps({ host, realm, setField, setInput, readFile }: StepsProps) {
  const { describeError } = host;
  const [account, setAccount] = useState<AccountRead | null>(null);
  const [name, setName] = useState('Switch');
  useClearedOnLeaving(MAKE_FIELDS, setField);

  const given = account?.kind === 'read' ? account.account : null;
  const givenKey = useSecretRevision(given?.apiKey ?? '');
  const accountCheck = useQuery({
    queryKey: ['zulip-own-app-account', host.scope, realm.realmUrl, given?.email, givenKey],
    queryFn: () =>
      host.checkAccount({
        serverUrl: realm.realmUrl,
        email: given?.email ?? '',
        apiKey: given?.apiKey ?? '',
      }),
    enabled: given !== null,
    retry: false,
    gcTime: 0,
    staleTime: Infinity,
  });
  const checked =
    given !== null && !accountCheck.isError && !accountCheck.isFetching
      ? (accountCheck.data ?? null)
      : null;
  const nameRefusal = zulipBotNameRefusal(name);
  const ready = checked !== null && given !== null && nameRefusal === null;

  useEffect(() => {
    setField('owner_email', checked !== null && given !== null ? given.email : null);
    setField('owner_api_key', checked !== null && given !== null ? given.apiKey : null);
  }, [checked, given, setField]);
  useEffect(() => {
    setField('new_bot_name', ready ? name.trim() : null);
    setField('server_url', ready ? realm.realmUrl : null);
  }, [ready, name, realm.realmUrl, setField]);

  const takeAccountZuliprc = (text: string) => {
    if (text.trim() === '') return;
    // A new account is the person changing the form: the last error no longer applies.
    setInput('owner_email', null);
    setAccount(zuliprcAccount(text, 'account', realm));
  };

  return (
    <>
      <GuideStep n={2} title="Give Switch your Zulip account" done={checked !== null}>
        {checked !== null ? (
          <>
            <GuideStatus ok>
              Signed in as <b>{checked.fullName}</b>.
            </GuideStatus>
            <p className="text-xs">{TURN_MODE_TEXT[checked.turnMode]}</p>
            <Button size="sm" variant="outline" onClick={() => setAccount(null)}>
              Use another account
            </Button>
          </>
        ) : given !== null && accountCheck.isFetching ? (
          <p className="flex items-center gap-1.5 text-xs text-foreground-muted">
            <Spinner className="size-3" /> Checking your account with Zulip…
          </p>
        ) : (
          <>
            <p>
              Switch makes its bot with your account, and a bot for each agent, so each agent posts
              under its own name and picture and comes up when people type @.
            </p>
            <p>
              In Zulip, open <b>Personal settings</b>, then <b>Account &amp; privacy</b>. Under{' '}
              <b>API key</b>, Zulip shows your key, asking for your password if you have one, and
              offers <b>Download zuliprc</b>.
            </p>
            <OpenInZulip host={host} realm={realm} hash="#settings/account-and-privacy">
              Open Account &amp; privacy in Zulip
            </OpenInZulip>
            <ZuliprcBox
              id="own-app-account-zuliprc"
              label="Your zuliprc"
              takeText={takeAccountZuliprc}
              takeFile={(file) =>
                void readFile(file, takeAccountZuliprc, (reason) =>
                  setAccount({ kind: 'refused', reason })
                )
              }
            />
            {account?.kind === 'refused' && <GuideStatus ok={false}>{account.reason}</GuideStatus>}
            {given !== null && accountCheck.isError && (
              <>
                <GuideStatus ok={false}>
                  {describeError(accountCheck.error, 'Could not check your account.')}
                </GuideStatus>
                <Button size="sm" variant="outline" onClick={() => void accountCheck.refetch()}>
                  Check again
                </Button>
              </>
            )}
          </>
        )}
        <p className="text-xs text-foreground-muted">
          Your zuliprc is read on this page. Switch keeps your key, encrypted, to make and update
          the agents&apos; bots, which show up in Zulip&apos;s user list as yours. Zulip turns a bot
          off when its owner&apos;s account is deactivated, so use the account of someone
          who&apos;ll stay.
        </p>
      </GuideStep>
      <GuideStep n={3} title="Name the bot" done={ready}>
        <p>People tag this name to reach your agents.</p>
        <Field>
          <FieldLabel htmlFor="own-app-zulip-bot-name" className="sr-only">
            Bot name
          </FieldLabel>
          <Input
            id="own-app-zulip-bot-name"
            autoComplete="off"
            spellCheck={false}
            value={name}
            onChange={(e) => {
              setName(e.target.value);
              // A new name is the person changing the form: the last error no longer applies.
              setInput(
                'new_bot_name',
                checked !== null && zulipBotNameRefusal(e.target.value) === null
                  ? e.target.value.trim()
                  : null
              );
            }}
          />
        </Field>
        {nameRefusal !== null ? (
          <GuideStatus ok={false}>{nameRefusal}</GuideStatus>
        ) : ready ? (
          <GuideStatus ok>
            Connect makes <b>{name.trim()}</b>, a Generic bot you own, with Switch&apos;s picture.
          </GuideStatus>
        ) : null}
      </GuideStep>
    </>
  );
}

/**
 * A bot the person made in Zulip: making a Generic bot there; its zuliprc,
 * read here for the bot's email and key; and a check of the bot, which says
 * how Switch will show an agent at work in this organization. Then, if the
 * person wants it, a person's account that makes one bot per agent, from that
 * account's zuliprc and checked the same way. Its email and key go into the
 * form only once Zulip accepts the account, and Connect waits for an account
 * given until then or until it is removed.
 */
function OwnBotSteps({ host, realm, config, fields, setField, setInput, readFile }: StepsProps) {
  const { describeError } = host;
  const [zuliprc, setZuliprc] = useState<ZuliprcOutcome | null>(null);
  const [agentBotsOwner, setAgentBotsOwner] = useState<AccountRead | null>(null);
  useClearedOnLeaving(OWN_FIELDS, setField);

  const liveEmail = configText(config, 'bot_email');
  const liveKey = configText(config, 'api_key');
  const email = useSettled(liveEmail);
  const key = useSettled(liveKey);
  // What is checked is what the form holds, not what it held a moment ago.
  const settling = email !== liveEmail || key !== liveKey;
  const ready = email !== '' && key !== '' && !settling;
  const botKey = useSecretRevision(key);
  const check = useQuery({
    queryKey: ['zulip-own-app-check', host.scope, realm.realmUrl, email, botKey],
    queryFn: () =>
      host.checkBot({ serverUrl: realm.realmUrl, botEmail: email, apiKey: key, owner: null }),
    enabled: ready,
    retry: false,
    gcTime: 0,
    staleTime: Infinity,
  });
  // A check asked again keeps the answer before it, so a failed or running one is no answer.
  const works = ready && !check.isError && !check.isFetching && !!check.data;

  const owner = agentBotsOwner?.kind === 'read' ? agentBotsOwner.account : null;
  const ownerKey = useSecretRevision(owner?.apiKey ?? '');
  const ownerCheck = useQuery({
    queryKey: [
      'zulip-own-app-owner',
      host.scope,
      realm.realmUrl,
      email,
      botKey,
      owner?.email,
      ownerKey,
    ],
    queryFn: () =>
      host.checkBot({ serverUrl: realm.realmUrl, botEmail: email, apiKey: key, owner }),
    enabled: works && owner !== null,
    retry: false,
    gcTime: 0,
    staleTime: Infinity,
  });
  const ownerName =
    works && owner !== null && !ownerCheck.isError && !ownerCheck.isFetching
      ? (ownerCheck.data?.agentBotsOwnerName ?? null)
      : null;
  const ownerRefusal =
    owner === null || ownerCheck.isFetching
      ? null
      : ownerCheck.isError
        ? describeError(ownerCheck.error, 'Could not check that account.')
        : ownerCheck.data && ownerName === null
          ? "This Switch server didn't check the account, so it can't make agent bots. Remove the account to connect without them."
          : null;
  // An account given is waited for: connecting without it would leave every
  // agent posting through the bot.
  const connectTo = works && (owner === null || ownerName !== null) ? realm.realmUrl : null;
  const ownerEmail = ownerName !== null && owner !== null ? owner.email : null;
  const ownerApiKey = ownerName !== null && owner !== null ? owner.apiKey : null;

  useEffect(() => {
    setField('server_url', connectTo);
  }, [connectTo, setField]);

  useEffect(() => {
    setField('owner_email', ownerEmail);
    setField('owner_api_key', ownerApiKey);
  }, [ownerEmail, ownerApiKey, setField]);

  const takeZuliprc = (text: string) => {
    if (text.trim() === '') return;
    const read = zuliprcAccount(text, 'bot', realm);
    if (read.kind === 'refused') {
      setZuliprc(read);
      return;
    }
    setInput('bot_email', read.account.email);
    setInput('api_key', read.account.apiKey);
    setZuliprc({ kind: 'read', email: read.account.email });
  };

  const takeOwnerZuliprc = (text: string) => {
    if (text.trim() === '') return;
    setAgentBotsOwner(zuliprcAccount(text, 'account', realm));
  };

  // A credential typed by hand is no longer the one the zuliprc gave.
  const typeCredential = (fieldKey: string, value: string | null) => {
    setZuliprc(null);
    setInput(fieldKey, value);
  };
  const credentialProps = { config, fields, setInput: typeCredential };
  return (
    <>
      <GuideStep n={2} title="Create a Generic bot" done={works}>
        <p>
          Open your bots in Zulip and click <b>Add a new bot</b>. Pick <b>Generic bot</b> as its
          type, and give it the name people will tag to reach your agents.
        </p>
        <OpenInZulip host={host} realm={realm} hash="#settings/your-bots">
          Open your bots in Zulip
        </OpenInZulip>
        <p className="text-xs text-foreground-muted">
          Make this bot for Switch alone. Its owner should be someone who&apos;ll stay: Zulip turns
          a bot off when its owner&apos;s account is deactivated.
        </p>
      </GuideStep>
      <GuideStep n={3} title="Give Switch the bot's zuliprc" done={works}>
        <p>
          On the bot&apos;s card, copy its zuliprc and paste it here, or download it and drop the
          file here. It&apos;s read on this page and goes no further.
        </p>
        <ZuliprcBox
          id="own-app-zuliprc"
          label="The bot's zuliprc"
          takeText={takeZuliprc}
          takeFile={(file) =>
            void readFile(file, takeZuliprc, (reason) => setZuliprc({ kind: 'refused', reason }))
          }
        />
        {zuliprc?.kind === 'read' && (
          <GuideStatus ok>
            Read the email and key of <b>{zuliprc.email}</b>.
          </GuideStatus>
        )}
        {zuliprc?.kind === 'refused' && <GuideStatus ok={false}>{zuliprc.reason}</GuideStatus>}
        <p className="pt-1 text-xs text-foreground-muted">Or type them in:</p>
        <CredentialField
          fieldKey="bot_email"
          fallbackLabel="Bot email"
          secret={false}
          {...credentialProps}
        />
        <CredentialField
          fieldKey="api_key"
          fallbackLabel="Bot API key"
          secret
          {...credentialProps}
        />
      </GuideStep>
      <GuideStep n={4} title="Check the bot" done={works}>
        {liveEmail === '' || liveKey === '' ? (
          <p className="text-foreground-muted">
            Switch checks the bot as soon as it has its email and key.
          </p>
        ) : settling || check.isFetching ? (
          <p className="flex items-center gap-1.5 text-xs text-foreground-muted">
            <Spinner className="size-3" /> Checking the bot with Zulip…
          </p>
        ) : check.isError ? (
          <>
            <GuideStatus ok={false}>
              {describeError(check.error, 'Could not check the bot.')}
            </GuideStatus>
            <Button size="sm" variant="outline" onClick={() => void check.refetch()}>
              Check the bot again
            </Button>
          </>
        ) : check.data ? (
          <>
            <GuideStatus ok>
              <b>{check.data.botFullName}</b> ({check.data.botEmail}) works
              {check.data.ownerName !== null && <>, owned by {check.data.ownerName}</>}.
            </GuideStatus>
            <p className="text-xs">{TURN_MODE_TEXT[check.data.turnMode]}</p>
          </>
        ) : null}
      </GuideStep>
      {works && (
        <GuideStep n={5} title="Give each agent its own bot (optional)" done={ownerName !== null}>
          <p>
            With this, Switch makes a Zulip bot for each agent, so each agent posts under its own
            name and picture and comes up when people type @. Skip it, and agents post through the
            bot above, named in bold at the start of each message.
          </p>
          {ownerName !== null ? (
            <>
              <GuideStatus ok>
                Agent bots will be made by <b>{ownerName}</b>.
              </GuideStatus>
              <Button size="sm" variant="outline" onClick={() => setAgentBotsOwner(null)}>
                Remove the account
              </Button>
            </>
          ) : owner !== null && ownerCheck.isFetching ? (
            <p className="flex items-center gap-1.5 text-xs text-foreground-muted">
              <Spinner className="size-3" /> Checking the account with Zulip…
            </p>
          ) : (
            <>
              <p>
                Use the zuliprc of the person who owns the Switch bot, or of an organization admin.
                In Zulip, open <b>Personal settings</b>, then <b>Account &amp; privacy</b>. Under{' '}
                <b>API key</b>, Zulip shows the key, asking for the account&apos;s password if it
                has one, and offers <b>Download zuliprc</b>.
              </p>
              <OpenInZulip host={host} realm={realm} hash="#settings/account-and-privacy">
                Open Account &amp; privacy in Zulip
              </OpenInZulip>
              <ZuliprcBox
                id="own-app-owner-zuliprc"
                label="The account's zuliprc"
                takeText={takeOwnerZuliprc}
                takeFile={(file) =>
                  void readFile(file, takeOwnerZuliprc, (reason) =>
                    setAgentBotsOwner({ kind: 'refused', reason })
                  )
                }
              />
              {agentBotsOwner?.kind === 'refused' && (
                <GuideStatus ok={false}>{agentBotsOwner.reason}</GuideStatus>
              )}
              {ownerRefusal !== null && (
                <>
                  <GuideStatus ok={false}>{ownerRefusal}</GuideStatus>
                  <p className="text-xs text-foreground-muted">
                    Connect waits until the account checks out. Remove it to connect without agent
                    bots.
                  </p>
                  <div className="flex gap-2">
                    <Button size="sm" variant="outline" onClick={() => void ownerCheck.refetch()}>
                      Check the account again
                    </Button>
                    <Button size="sm" variant="outline" onClick={() => setAgentBotsOwner(null)}>
                      Remove the account
                    </Button>
                  </div>
                </>
              )}
            </>
          )}
          <p className="text-xs text-foreground-muted">
            The bots Switch makes show up in Zulip&apos;s user list, owned by that person. Pick
            someone who&apos;ll stay: Zulip turns a bot off when its owner&apos;s account is
            deactivated.
          </p>
        </GuideStep>
      )}
    </>
  );
}
