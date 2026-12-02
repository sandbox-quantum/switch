import { CircleAlert, Eye, EyeOff, MoreHorizontal } from 'lucide-react';
import { type FormEvent, useId, useRef, useState } from 'react';
import {
  OPENAI_KEY_ERRORS,
  OPENAI_KEYS_PAGE,
  type OpenAiKeyOutcome,
  looksLikeOpenAiKey,
  tidyOpenAiKey,
} from '../model/openai-key';
import { Button } from '../primitives/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../primitives/dialog';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '../primitives/dropdown-menu';
import { Input } from '../primitives/input';
import { Spinner } from '../primitives/spinner';

/**
 * Codex on Switch Cloud takes an OpenAI API key, or a ChatGPT sign-in made in
 * a browser: the panel a person types the key into, to connect Codex or
 * replace its key.
 *
 * `connect` seals the key to the box, has the box check it with OpenAI, and
 * makes it the box's login only once that passes, so a key OpenAI turns down
 * is never saved and never replaces one that works. The field is cleared as
 * soon as `connect` starts (no plain copy stays here), and is hidden by
 * default and whenever the panel opens again: it holds nothing once closed.
 * No message here ever repeats the key.
 */
export function OpenAiKeyPanel({
  mode,
  connect,
  onConnected,
  onCancel,
}: {
  /** `add` connects Codex; `replace` swaps the login it has (a key or a ChatGPT sign-in) for a key. */
  mode: 'add' | 'replace';
  /** Seals the key, has the box check it, and saves it once it passes. Never rejects. */
  connect: (key: string) => Promise<Exclude<OpenAiKeyOutcome, 'looks-wrong'>>;
  onConnected: () => void;
  onCancel: () => void;
}) {
  const ids = { help: useId(), error: useId(), field: useId() };
  const field = useRef<HTMLInputElement>(null);
  const [value, setValue] = useState('');
  const [shown, setShown] = useState(false);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<Exclude<OpenAiKeyOutcome, 'ok'> | null>(null);
  const empty = tidyOpenAiKey(value) === '';

  const fail = (why: Exclude<OpenAiKeyOutcome, 'ok'>) => {
    setChecking(false);
    setError(why);
    // After the field is enabled again, so it can take focus.
    setTimeout(() => field.current?.focus(), 0);
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (checking || empty) return;
    const key = tidyOpenAiKey(value);
    if (!looksLikeOpenAiKey(key)) return fail('looks-wrong');
    setError(null);
    setChecking(true);
    const given = connect(key).catch((): OpenAiKeyOutcome => 'unreachable');
    // Being sealed and sent: no plain copy stays in this page.
    setValue('');
    setShown(false);
    const outcome = await given;
    if (outcome === 'ok') {
      setChecking(false);
      onConnected();
    } else fail(outcome);
  };

  return (
    <form className="flex flex-col gap-3" onSubmit={(event) => void submit(event)} noValidate>
      <div className="space-y-1">
        <p className="text-sm font-medium text-foreground">
          {mode === 'add'
            ? 'Connect Codex with an API key'
            : 'Replace Codex’s login with an API key'}
        </p>
        <p className="text-xs text-foreground-muted">
          Give Codex on Switch Cloud an OpenAI API key. Switch Cloud checks it with OpenAI before it
          is saved.
        </p>
      </div>
      <div className="space-y-1">
        <label htmlFor={ids.field} className="text-xs font-medium text-foreground">
          OpenAI API key
        </label>
        <div className="flex items-center gap-2">
          <Input
            ref={field}
            id={ids.field}
            type={shown ? 'text' : 'password'}
            autoFocus
            autoComplete="off"
            autoCorrect="off"
            autoCapitalize="off"
            spellCheck={false}
            data-1p-ignore
            data-lpignore="true"
            placeholder="sk-…"
            value={value}
            disabled={checking}
            aria-invalid={error !== null}
            aria-describedby={error ? `${ids.error} ${ids.help}` : ids.help}
            onChange={(event) => {
              setValue(event.target.value);
              if (error) setError(null);
            }}
          />
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-pressed={shown}
            aria-label={shown ? 'Hide key' : 'Show key'}
            onClick={() => setShown((now) => !now)}
            disabled={checking}
          >
            {shown ? <EyeOff className="size-3.5" /> : <Eye className="size-3.5" />}
          </Button>
        </div>
        <div aria-live="polite">
          {error && (
            <p id={ids.error} className="flex items-start gap-1.5 text-xs text-destructive">
              <CircleAlert className="mt-0.5 size-3.5 shrink-0" aria-hidden />
              <span>{OPENAI_KEY_ERRORS[error]}</span>
            </p>
          )}
        </div>
        <div id={ids.help} className="space-y-1 text-xs text-foreground-muted">
          <p>
            Create one at platform.openai.com → API keys. Usage is billed to that OpenAI account.
            Switch keeps your key encrypted so only your cloud box can use it. It’s never shown
            again.
          </p>
          <p>Tip: use a project key with a spending limit.</p>
        </div>
        <a
          href={OPENAI_KEYS_PAGE}
          target="_blank"
          rel="noopener noreferrer"
          className="text-xs text-foreground underline underline-offset-2"
        >
          Where do I get one?
        </a>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button type="submit" disabled={empty || checking}>
          {checking && <Spinner className="size-3.5" />}
          {checking ? 'Checking…' : mode === 'add' ? 'Connect Codex' : 'Save new key'}
        </Button>
        <Button
          type="button"
          variant="outline"
          disabled={checking}
          onClick={() => {
            setValue('');
            setShown(false);
            onCancel();
          }}
        >
          Cancel
        </Button>
      </div>
    </form>
  );
}

/**
 * The Codex card's menu once it is connected. Switch can't tell a key from a
 * ChatGPT sign-in (both reach it sealed), so it speaks of a login.
 */
export function OpenAiKeyMenu({
  onReplace,
  onRemove,
}: {
  onReplace: () => void;
  onRemove: () => void;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        className="flex size-6 items-center justify-center rounded-md text-foreground-tertiary-muted hover:bg-background-tertiary-2"
        aria-label="Codex login actions"
      >
        <MoreHorizontal className="size-3.5" />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuItem onClick={onReplace}>Replace login</DropdownMenuItem>
        <DropdownMenuItem onClick={onRemove}>Remove login</DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/**
 * Asks before Codex's login is taken off the box: Codex agents there stop
 * until it is given one again, and a key still works at OpenAI until revoked.
 */
export function RemoveOpenAiKeyDialog({
  open,
  remove,
  onClose,
}: {
  open: boolean;
  /** Takes the login off the box. */
  remove: () => Promise<void>;
  onClose: () => void;
}) {
  const [removing, setRemoving] = useState(false);
  const [failed, setFailed] = useState(false);
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next && !removing) onClose();
      }}
    >
      <DialogContent>
        <DialogHeader showCloseButton={!removing}>
          <DialogTitle>Remove Codex’s login?</DialogTitle>
        </DialogHeader>
        <div className="space-y-2 px-6 pb-6">
          <DialogDescription>
            Codex agents on your cloud box stop working until you sign in or add a key again. This
            doesn’t delete an API key at OpenAI; revoke it there if it may have leaked.
          </DialogDescription>
          <div aria-live="polite">
            {failed && (
              <p className="flex items-start gap-1.5 text-xs text-destructive">
                <CircleAlert className="mt-0.5 size-3.5 shrink-0" aria-hidden />
                <span>We couldn’t remove the login just now. Try again in a moment.</span>
              </p>
            )}
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" disabled={removing} onClick={onClose}>
            Cancel
          </Button>
          <Button
            variant="destructive"
            disabled={removing}
            onClick={() => {
              setRemoving(true);
              setFailed(false);
              remove().then(
                () => {
                  setRemoving(false);
                  onClose();
                },
                () => {
                  setRemoving(false);
                  setFailed(true);
                }
              );
            }}
          >
            {removing && <Spinner className="size-3.5" />}
            Remove login
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
