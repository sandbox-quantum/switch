import { Bot, ExternalLink } from 'lucide-react';
import { type ComponentType, type ReactNode, useState } from 'react';
import type { ZulipAccount } from '../contracts/switch-servers';
import { type AgentBotsOwnerRead, agentBotsOwnerFrom } from '../model/zulip-agent-bots';
import { Button } from '../primitives/button';
import { DialogContentArea, DialogFooter, DialogHeader, DialogTitle } from '../primitives/dialog';
import { GuideStatus } from './own-app-guide-parts';
import { ZuliprcBox, zuliprcFileText } from './zuliprc-box';

/** How a change of the agent bots owner went: saved, or refused with the server's sentence. */
export type AgentBotsSaved = { kind: 'saved' } | { kind: 'refused'; message: string };

/** What the app showing the dialog provides: how it reaches the server and opens links. */
export type ZulipAgentBotsHost = {
  /**
   * Name the account that makes the agents' bots, or with null turn agent bots
   * off: `PATCH /gateway/collaborations/{id}` with `zulipAgentBotsBody` from
   * `client/zulip-setup-wire`.
   * A refusal the server wrote for a person resolves as `refused` with its
   * sentence; anything else throws.
   */
  setOwner: (owner: ZulipAccount | null) => Promise<AgentBotsSaved>;
  openExternal: (url: string, failureTitle: string) => Promise<boolean>;
  describeError: (error: unknown, fallback: string) => string;
  /** Keeps the dialog open while a change is saved. */
  setCloseGuard: (active: boolean) => void;
  ConfirmButton: ComponentType<{ onClick: () => void; disabled: boolean; children: ReactNode }>;
};

export type ZulipAgentBotsDialogProps = {
  host: ZulipAgentBotsHost;
  /** The connection's name. */
  displayName: string;
  /** The Zulip organization's address, the connection's `home_url`; null while it is not running. */
  orgUrl: string | null;
  /** Once a change is saved, with what to tell the person. */
  onSaved: (said: string) => void;
  onClose: () => void;
};

/**
 * Agent bots on a Zulip connection that already exists: give the zuliprc of
 * the account that makes them (a new one, or the same one with a new key), or
 * turn them off, after a confirm step.
 *
 * Switch never sends a connection's stored settings back, so the dialog cannot
 * say whose account makes the bots now; an account given replaces it. The
 * zuliprc's text goes no further than {@link agentBotsOwnerFrom}, and the
 * account's key is held here, never shown, only until it has been sent once.
 */
export function ZulipAgentBotsDialog({
  host,
  displayName,
  orgUrl,
  onSaved,
  onClose,
}: ZulipAgentBotsDialogProps) {
  const { ConfirmButton, describeError } = host;
  const [read, setRead] = useState<AgentBotsOwnerRead | null>(null);
  const [confirmingOff, setConfirmingOff] = useState(false);
  const [saving, setSaving] = useState<'owner' | 'off' | null>(null);
  const [refusal, setRefusal] = useState<string | null>(null);

  const owner = read?.kind === 'read' ? read.account : null;

  const takeText = (text: string) => {
    if (orgUrl === null || text.trim() === '') return;
    setRefusal(null);
    setRead(agentBotsOwnerFrom(text, orgUrl));
  };

  const takeFile = async (file: File) => {
    const text = await zuliprcFileText(file);
    if (text.kind === 'refused') setRead({ kind: 'refused', reason: text.reason });
    else takeText(text.text);
  };

  const save = async (next: ZulipAccount | null) => {
    setSaving(next === null ? 'off' : 'owner');
    setRefusal(null);
    // Sent once: a refused account is given again rather than kept for a retry.
    setRead(null);
    host.setCloseGuard(true);
    try {
      const outcome = await host.setOwner(next);
      if (outcome.kind === 'refused') {
        setRefusal(outcome.message);
        return;
      }
      onSaved(
        next === null
          ? `Agent bots are off on ${displayName}. Agents post through the Switch bot now.`
          : `Switch makes the agents' bots on ${displayName} with ${next.email} now.`
      );
    } catch (cause) {
      setRefusal(
        describeError(
          cause,
          next === null ? 'Could not turn agent bots off.' : 'Could not save the account.'
        )
      );
    } finally {
      setSaving(null);
      host.setCloseGuard(false);
    }
  };

  const refusalLine = refusal !== null && (
    <p role="alert" className="text-xs text-destructive">
      {refusal}
    </p>
  );

  return (
    <>
      <DialogHeader showCloseButton={false}>
        <div className="flex items-center gap-2">
          <Bot className="size-4 text-foreground-muted" />
          <DialogTitle>Agent bots on {displayName}</DialogTitle>
        </div>
      </DialogHeader>
      {confirmingOff ? (
        <>
          <DialogContentArea className="space-y-2 pt-0 text-sm">
            <p className="font-semibold">Turn off agent bots?</p>
            <p>
              Agents go back to posting through the Switch bot, with their name in bold at the start
              of each message. The bots Switch already made stay in Zulip until someone deactivates
              them.
            </p>
            {refusalLine}
          </DialogContentArea>
          <DialogFooter>
            <Button
              variant="outline"
              disabled={saving !== null}
              onClick={() => {
                setConfirmingOff(false);
                setRefusal(null);
              }}
            >
              Back
            </Button>
            <Button
              variant="destructive"
              disabled={saving !== null}
              onClick={() => void save(null)}
            >
              {saving === 'off' ? 'Turning off…' : 'Turn off agent bots'}
            </Button>
          </DialogFooter>
        </>
      ) : (
        <>
          <DialogContentArea className="space-y-2 pt-0 text-sm">
            <p>
              Each agent posts in Zulip as a bot of its own, with its own name and picture. Switch
              makes the bots with a person&apos;s account. They show in Zulip&apos;s user list owned
              by that person, and Zulip turns them off if that account is deactivated.
            </p>
            <p className="text-foreground-muted">
              Switch doesn&apos;t show which account it uses now. One given here takes its place. If
              it&apos;s an organization admin&apos;s, Switch moves the bots it already made over to
              them. If not, a Zulip admin has to move them, and until then those agents post through
              the Switch bot.
            </p>
            {orgUrl === null ? (
              <GuideStatus ok={false}>
                Switch can&apos;t tell which Zulip organization {displayName} is in while it
                isn&apos;t running, so it can&apos;t take an account now. Restart it, then try
                again.
              </GuideStatus>
            ) : (
              <>
                <p>
                  Use the zuliprc of the person who owns the Switch bot, or of an organization
                  admin. In Zulip, open <b>Personal settings</b>, then <b>Account &amp; privacy</b>.
                  Under <b>API key</b>, Zulip asks for the account&apos;s password, then offers{' '}
                  <b>Download zuliprc</b>.
                </p>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() =>
                    void host.openExternal(
                      `${orgUrl}/#settings/account-and-privacy`,
                      'Could not open Zulip'
                    )
                  }
                >
                  Open Account &amp; privacy in Zulip
                  <ExternalLink className="size-3.5" />
                </Button>
                <ZuliprcBox
                  id="agent-bots-zuliprc"
                  label="The account's zuliprc"
                  takeText={takeText}
                  takeFile={(file) => void takeFile(file)}
                />
                {read?.kind === 'read' && (
                  <GuideStatus ok>
                    Read the email and key of <b>{read.account.email}</b>.
                  </GuideStatus>
                )}
                {read?.kind === 'refused' && <GuideStatus ok={false}>{read.reason}</GuideStatus>}
              </>
            )}
            {refusalLine}
          </DialogContentArea>
          <DialogFooter>
            <Button
              variant="outline"
              className="sm:mr-auto"
              disabled={saving !== null}
              onClick={() => {
                setConfirmingOff(true);
                setRefusal(null);
                setRead(null);
              }}
            >
              Turn off agent bots…
            </Button>
            <Button variant="outline" onClick={onClose} disabled={saving !== null}>
              Cancel
            </Button>
            <ConfirmButton
              onClick={() => {
                if (owner !== null) void save(owner);
              }}
              disabled={owner === null || saving !== null}
            >
              {saving === 'owner' ? 'Saving…' : 'Save'}
            </ConfirmButton>
          </DialogFooter>
        </>
      )}
    </>
  );
}
