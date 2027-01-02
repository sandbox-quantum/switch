import { KeyRound } from 'lucide-react';
import { type ComponentType, type ReactNode, useState } from 'react';
import type { BridgeConfigField } from '../contracts/switch-servers';
import { isMissingRequired } from '../model/connect-messaging-app';
import { Button } from '../primitives/button';
import { DialogContentArea, DialogFooter, DialogHeader, DialogTitle } from '../primitives/dialog';
import { Field, FieldGroup, FieldLabel } from '../primitives/field';
import { Input } from '../primitives/input';

/** How a replacement went: saved, or refused with a sentence for the person. */
export type TokensReplaced = { kind: 'replaced' } | { kind: 'refused'; message: string };

/** What the app showing the dialog provides: how it reaches the server. */
export type ReplaceTokenHost = {
  /**
   * Put the tokens on the connection: `PATCH /gateway/collaborations/{id}`
   * with them as its `connection_config`. A refusal the server wrote for a
   * person resolves as `refused` with its sentence; anything else throws.
   */
  replace: (tokens: Record<string, string>) => Promise<TokensReplaced>;
  /**
   * Check a Slack app's two tokens with Slack (`POST
   * /gateway/collaborations/setup/slack/check`), throwing with which one is
   * wrong. The server checks a bot token when it is saved, but not the
   * app-level token, which only fails later when Socket Mode cannot connect.
   */
  checkSlackTokens: (botToken: string, appToken: string) => Promise<void>;
  describeError: (error: unknown, fallback: string) => string;
  /** Keeps the dialog open while the tokens are saved. */
  setCloseGuard: (active: boolean) => void;
  ConfirmButton: ComponentType<{ onClick: () => void; disabled: boolean; children: ReactNode }>;
};

export type ReplaceTokenDialogProps = {
  host: ReplaceTokenHost;
  /** The connection's name. */
  displayName: string;
  /** The connection's platform, as its type. */
  platform: string;
  /** The platform's name, as people know it. */
  platformLabel: string;
  /** The platform's token fields, from `tokenFields`. */
  fields: readonly BridgeConfigField[];
  /** Once the tokens are replaced, with what to tell the person. */
  onReplaced: (said: string) => void;
  onClose: () => void;
};

/**
 * Put a new token on a messaging app connection, after the old one was rotated
 * or leaked. Disconnecting and connecting again would do it too, at the cost
 * of every room on the connection; this edits the connection in place, and the
 * server restarts it with the new token.
 *
 * Every token field is asked for, none prefilled: the server never sends a
 * stored credential back, and a token left as it was is not one replaced.
 */
export function ReplaceTokenDialog({
  host,
  displayName,
  platform,
  platformLabel,
  fields,
  onReplaced,
  onClose,
}: ReplaceTokenDialogProps) {
  const { ConfirmButton, describeError } = host;
  const noun = fields.length === 1 ? 'token' : 'tokens';
  const [values, setValues] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const canSubmit = !saving && !fields.some((field) => isMissingRequired(field, values));

  const submit = async () => {
    if (!canSubmit) return;
    setSaving(true);
    setError(null);
    host.setCloseGuard(true);
    const tokens: Record<string, string> = {};
    for (const field of fields) tokens[field.key] = (values[field.key] ?? '').trim();
    try {
      if (platform === 'slack') {
        try {
          await host.checkSlackTokens(tokens.bot_token ?? '', tokens.app_token ?? '');
        } catch (cause) {
          setError(describeError(cause, 'Could not check the tokens with Slack.'));
          return;
        }
      }
      const outcome = await host.replace(tokens);
      if (outcome.kind === 'refused') {
        setError(outcome.message);
        return;
      }
      onReplaced(
        `Replaced the ${platformLabel} ${noun}. ${displayName} restarted with the new ${noun}.`
      );
    } catch (cause) {
      setError(describeError(cause, `Could not replace the ${noun}.`));
    } finally {
      setSaving(false);
      host.setCloseGuard(false);
    }
  };

  return (
    <>
      <DialogHeader showCloseButton={false}>
        <div className="flex items-center gap-2">
          <KeyRound className="size-4 text-foreground-muted" />
          <DialogTitle>
            Replace {platformLabel} {noun}
          </DialogTitle>
        </div>
      </DialogHeader>
      <DialogContentArea className="space-y-3 pt-0">
        <p className="text-sm text-foreground-muted">
          {displayName} reconnects with the new {noun}. Your rooms and conversations stay as they
          are.
        </p>

        <FieldGroup>
          {fields.map((field, index) => (
            <Field key={field.key}>
              <FieldLabel htmlFor={`replace-token-${field.key}`}>{field.label}</FieldLabel>
              <Input
                id={`replace-token-${field.key}`}
                type="password"
                autoComplete="new-password"
                spellCheck={false}
                value={values[field.key] ?? ''}
                onChange={(e) => {
                  const { value } = e.target;
                  setValues((prev) => ({ ...prev, [field.key]: value }));
                  setError(null);
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && canSubmit) void submit();
                }}
                autoFocus={index === 0}
              />
              {field.description && (
                <p className="mt-1 text-xs text-foreground-muted">{field.description}</p>
              )}
            </Field>
          ))}
        </FieldGroup>

        {error && (
          <p role="alert" className="text-xs text-destructive">
            {error}
          </p>
        )}
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" onClick={onClose} disabled={saving}>
          Cancel
        </Button>
        <ConfirmButton onClick={() => void submit()} disabled={!canSubmit}>
          {saving ? 'Replacing…' : `Replace ${noun}`}
        </ConfirmButton>
      </DialogFooter>
    </>
  );
}
