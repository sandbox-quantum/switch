import { useQuery } from '@tanstack/react-query';
import { ExternalLink, FileUp } from 'lucide-react';
import { type DragEvent, useEffect, useRef, useState } from 'react';
import type {
  BridgeConfigField,
  ZulipAccount,
  ZulipBot,
  ZulipBotChecked,
  ZulipServerInfo,
  ZulipTurnMode,
} from '../contracts/switch-servers';
import {
  readZuliprc,
  sameZulipOrg,
  ZULIPRC_MAX_LENGTH,
  type ZuliprcOf,
  zulipOrgAddress,
} from '../model/zuliprc';
import { Button } from '../primitives/button';
import { Field, FieldLabel } from '../primitives/field';
import { Input } from '../primitives/input';
import { Spinner } from '../primitives/spinner';
import { Textarea } from '../primitives/textarea';
import { configText, GuideStatus, GuideStep, useSettled } from './own-app-guide-parts';

/** What the app showing the guide provides: how it reaches the server and opens links. */
export type ZulipGuideHost = {
  /** Keeps one workspace's lookups apart from another's. */
  scope: string;
  /** `POST /collaborations/setup/zulip/server`. A refusal throws with the server's sentence. */
  checkServer: (serverUrl: string) => Promise<ZulipServerInfo>;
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

/** Where a zuliprc is given: pasted, dropped, or chosen as a file. */
function ZuliprcBox({
  id,
  label,
  takeText,
  takeFile,
}: {
  id: string;
  label: string;
  takeText: (text: string) => void;
  takeFile: (file: File) => void;
}) {
  const [dragging, setDragging] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);

  const drop = (e: DragEvent<HTMLTextAreaElement>) => {
    // Left alone, a file dropped on the page opens in place of the app.
    e.preventDefault();
    setDragging(false);
    const file = e.dataTransfer.files[0];
    if (file) takeFile(file);
    else takeText(e.dataTransfer.getData('text/plain'));
  };

  return (
    <>
      <Field>
        <FieldLabel htmlFor={id} className="sr-only">
          {label}
        </FieldLabel>
        <Textarea
          id={id}
          className={dragging ? 'border-border-primary' : undefined}
          placeholder="Paste the zuliprc, or drop the file here"
          spellCheck={false}
          autoComplete="off"
          // Always empty: what is pasted is read at once and never kept or shown.
          value=""
          onChange={(e) => takeText(e.target.value)}
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={drop}
        />
      </Field>
      <input
        ref={fileInput}
        type="file"
        className="hidden"
        aria-label={`${label} file`}
        onChange={(e) => {
          const file = e.target.files?.[0];
          // Cleared, so choosing the same file again reads it again.
          e.target.value = '';
          if (file) takeFile(file);
        }}
      />
      <Button size="sm" variant="outline" onClick={() => fileInput.current?.click()}>
        <FileUp className="size-3.5" />
        Choose the file
      </Button>
    </>
  );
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

/**
 * Connecting a Zulip bot of your own, one step at a time: the organization's
 * address, checked against its server before anyone makes a bot; making a
 * Generic bot there; its zuliprc, read here in the browser for the bot's email
 * and key; and a check of the bot, which says how Switch will show an agent at
 * work in this organization. The organization's own address is filled in for
 * the form once the bot checks out, so Connect waits for the check.
 *
 * Then, if the person wants it, a person's account that makes one bot per
 * agent, from that account's zuliprc and checked the same way. Its email and
 * key go into the form only once Zulip accepts the account, and Connect waits
 * for an account given until then or until it is removed. Skipped, the form
 * is as it was.
 *
 * The zuliprc's text goes no further than {@link readZuliprc}: it is never
 * kept. The bot's key lives only in the form, masked; the account's is held
 * here, never shown, until it goes into the form.
 */
export function ZulipOwnAppGuide({
  host,
  config,
  fields,
  setField,
  setInput,
}: ZulipOwnAppGuideProps & { host: ZulipGuideHost }) {
  const { openExternal, describeError } = host;
  const [address, setAddress] = useState('');
  const [submitted, setSubmitted] = useState<string | null>(null);
  const [addressProblem, setAddressProblem] = useState<string | null>(null);
  const [zuliprc, setZuliprc] = useState<ZuliprcOutcome | null>(null);
  const [agentBotsOwner, setAgentBotsOwner] = useState<AccountRead | null>(null);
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
  const realm = submitted !== null && server.data?.supported ? server.data : null;

  const liveEmail = configText(config, 'bot_email');
  const liveKey = configText(config, 'api_key');
  const email = useSettled(liveEmail);
  const key = useSettled(liveKey);
  // What is checked is what the form holds, not what it held a moment ago:
  // another organization's bot is still settling for a moment after the
  // address changes, and its key must not go to the new address.
  const settling = email !== liveEmail || key !== liveKey;
  const ready = realm !== null && email !== '' && key !== '' && !settling;
  const check = useQuery({
    queryKey: ['zulip-own-app-check', host.scope, realm?.realmUrl, email, key],
    queryFn: () =>
      host.checkBot({
        serverUrl: realm?.realmUrl ?? '',
        botEmail: email,
        apiKey: key,
        owner: null,
      }),
    enabled: ready,
    retry: false,
    gcTime: 0,
    staleTime: Infinity,
  });
  const works = ready && !!check.data;

  const owner = agentBotsOwner?.kind === 'read' ? agentBotsOwner.account : null;
  const ownerCheck = useQuery({
    queryKey: [
      'zulip-own-app-owner',
      host.scope,
      realm?.realmUrl,
      email,
      key,
      owner?.email,
      owner?.apiKey,
    ],
    queryFn: () =>
      host.checkBot({ serverUrl: realm?.realmUrl ?? '', botEmail: email, apiKey: key, owner }),
    enabled: works && owner !== null,
    retry: false,
    gcTime: 0,
    staleTime: Infinity,
  });
  const ownerName = works && owner !== null ? (ownerCheck.data?.agentBotsOwnerName ?? null) : null;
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
  const connectTo =
    works && realm !== null && (owner === null || ownerName !== null) ? realm.realmUrl : null;
  const ownerEmail = ownerName !== null && owner !== null ? owner.email : null;
  const ownerKey = ownerName !== null && owner !== null ? owner.apiKey : null;

  useEffect(() => {
    setField('server_url', connectTo);
  }, [connectTo, setField]);

  useEffect(() => {
    setField('owner_email', ownerEmail);
    setField('owner_api_key', ownerKey);
  }, [ownerEmail, ownerKey, setField]);

  const submitAddress = () => {
    if (address.trim() === '') return;
    const found = zulipOrgAddress(address);
    if (found.kind === 'refused') {
      setSubmitted(null);
      setAddressProblem(found.reason);
      return;
    }
    setAddressProblem(null);
    if (found.url !== submitted) setSubmitted(found.url);
    else if (!server.isFetching) void server.refetch();
  };

  const editAddress = (next: string) => {
    addressEdits.current += 1;
    setAddress(next);
    setSubmitted(null);
    setAddressProblem(null);
    // An account belongs to one organization: its key is never sent to another.
    setZuliprc(null);
    setInput('bot_email', null);
    setInput('api_key', null);
    setAgentBotsOwner(null);
  };

  const takeZuliprc = (text: string) => {
    if (realm === null || text.trim() === '') return;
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
    if (realm === null || text.trim() === '') return;
    setAgentBotsOwner(zuliprcAccount(text, 'account', realm));
  };

  /** A zuliprc file's text, for `take`, or why it was refused. A file still being read when
   * the address changes is dropped. */
  const readFile = async (
    file: File,
    take: (text: string) => void,
    refuse: (reason: string) => void
  ) => {
    if (file.size > ZULIPRC_MAX_LENGTH) {
      refuse('That file is too big to be a zuliprc.');
      return;
    }
    const startedAt = addressEdits.current;
    let text: string;
    try {
      text = await file.text();
    } catch {
      if (addressEdits.current !== startedAt) return;
      refuse('Could not read that file. Paste its text instead.');
      return;
    }
    if (addressEdits.current !== startedAt) return;
    take(text);
  };

  // A credential typed by hand is no longer the one the zuliprc gave.
  const typeCredential = (fieldKey: string, value: string | null) => {
    setZuliprc(null);
    setInput(fieldKey, value);
  };
  const credentialProps = { config, fields, setInput: typeCredential };
  const addressFirst = (
    <p className="text-foreground-muted">
      {submitted !== null && server.data && !server.data.supported
        ? 'This needs an organization on Zulip 11.0 or later.'
        : "Enter your organization's address first."}
    </p>
  );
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
                onBlur={submitAddress}
              />
            </Field>
            <Button
              size="sm"
              variant="outline"
              disabled={address.trim() === '' || server.isFetching}
              onClick={submitAddress}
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
          {submitted !== null && server.data && !server.isFetching && (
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
        <GuideStep n={2} title="Create a Generic bot" done={works}>
          {realm === null ? (
            addressFirst
          ) : (
            <>
              <p>
                Open your bots in Zulip and click <b>Add a new bot</b>. Pick <b>Generic bot</b> as
                its type, and give it the name people will tag to reach your agents.
              </p>
              <Button
                size="sm"
                variant="outline"
                onClick={() =>
                  void openExternal(`${realm.realmUrl}/#settings/your-bots`, 'Could not open Zulip')
                }
              >
                Open your bots in Zulip
                <ExternalLink className="size-3.5" />
              </Button>
              <p className="text-xs text-foreground-muted">
                Make this bot for Switch alone. Its owner should be someone who&apos;ll stay: Zulip
                turns a bot off when its owner&apos;s account is deactivated.
              </p>
            </>
          )}
        </GuideStep>
        <GuideStep n={3} title="Give Switch the bot's zuliprc" done={works}>
          {realm === null ? (
            addressFirst
          ) : (
            <>
              <p>
                On the bot&apos;s card, copy its zuliprc and paste it here, or download it and drop
                the file here. It&apos;s read on this page and goes no further.
              </p>
              <ZuliprcBox
                id="own-app-zuliprc"
                label="The bot's zuliprc"
                takeText={takeZuliprc}
                takeFile={(file) =>
                  void readFile(file, takeZuliprc, (reason) =>
                    setZuliprc({ kind: 'refused', reason })
                  )
                }
              />
              {zuliprc?.kind === 'read' && (
                <GuideStatus ok>
                  Read the email and key of <b>{zuliprc.email}</b>.
                </GuideStatus>
              )}
              {zuliprc?.kind === 'refused' && (
                <GuideStatus ok={false}>{zuliprc.reason}</GuideStatus>
              )}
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
            </>
          )}
        </GuideStep>
        <GuideStep n={4} title="Check the bot" done={works}>
          {realm === null ? (
            addressFirst
          ) : liveEmail === '' || liveKey === '' ? (
            <p className="text-foreground-muted">
              Switch checks the bot as soon as it has its email and key.
            </p>
          ) : settling || check.isFetching ? (
            <p className="flex items-center gap-1.5 text-xs text-foreground-muted">
              <Spinner className="size-3" /> Checking the bot with Zulip…
            </p>
          ) : check.data ? (
            <>
              <GuideStatus ok>
                <b>{check.data.botFullName}</b> ({check.data.botEmail}) works
                {check.data.ownerName !== null && <>, owned by {check.data.ownerName}</>}.
              </GuideStatus>
              <p className="text-xs">{TURN_MODE_TEXT[check.data.turnMode]}</p>
            </>
          ) : check.isError ? (
            <>
              <GuideStatus ok={false}>
                {describeError(check.error, 'Could not check the bot.')}
              </GuideStatus>
              <Button size="sm" variant="outline" onClick={() => void check.refetch()}>
                Check again
              </Button>
            </>
          ) : null}
        </GuideStep>
        {works && realm !== null && (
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
                  Remove
                </Button>
              </>
            ) : owner !== null && ownerCheck.isFetching ? (
              <p className="flex items-center gap-1.5 text-xs text-foreground-muted">
                <Spinner className="size-3" /> Checking the account with Zulip…
              </p>
            ) : (
              <>
                <p>
                  For this, Switch needs the zuliprc of a person&apos;s account that can create
                  bots, such as yours. In Zulip, open <b>Personal settings</b>, then{' '}
                  <b>Account &amp; privacy</b>. Under <b>API key</b>, Zulip asks for the
                  account&apos;s password, then offers <b>Download zuliprc</b>.
                </p>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() =>
                    void openExternal(
                      `${realm.realmUrl}/#settings/account-and-privacy`,
                      'Could not open Zulip'
                    )
                  }
                >
                  Open Account &amp; privacy in Zulip
                  <ExternalLink className="size-3.5" />
                </Button>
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
                        Check again
                      </Button>
                      <Button size="sm" variant="outline" onClick={() => setAgentBotsOwner(null)}>
                        Remove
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
      </ol>
    </section>
  );
}
