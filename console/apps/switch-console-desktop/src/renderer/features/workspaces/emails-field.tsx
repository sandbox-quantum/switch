import { Badge } from '@switch-console/chat-ui/primitives/badge';
import { Field, FieldDescription, FieldLabel } from '@switch-console/chat-ui/primitives/field';
import { X } from 'lucide-react';
import { useRef } from 'react';

// Loose on purpose: the server has the last word on what an address is.
export const LOOKS_LIKE_EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

/** The addresses in what was typed or pasted: separated by commas,
 * semicolons or white space. */
export function splitEmails(text: string): string[] {
  return text
    .split(/[\s,;]+/)
    .map((part) => part.trim())
    .filter((part) => part !== '');
}

export function addEmails(current: string[], added: string[]): string[] {
  const seen = new Set(current.map((email) => email.toLowerCase()));
  const next = [...current];
  for (const email of added) {
    if (seen.has(email.toLowerCase())) continue;
    seen.add(email.toLowerCase());
    next.push(email);
  }
  return next;
}

/**
 * The addresses to invite, as chips: a separator typed, or a list pasted,
 * turns what came before it into one. Enter on an empty box submits.
 */
export function EmailsField({
  id,
  emails,
  setEmails,
  typing,
  setTyping,
  invalid,
  disabled,
  onSubmit,
}: {
  id: string;
  emails: string[];
  setEmails: (update: (current: string[]) => string[]) => void;
  typing: string;
  setTyping: (value: string) => void;
  /** The addresses that do not look like one, said under the box. */
  invalid: string[];
  disabled: boolean;
  onSubmit: () => void;
}) {
  const input = useRef<HTMLInputElement>(null);

  const takeTyped = (value: string) => {
    if (/[\s,;]/.test(value)) {
      const parts = value.split(/[\s,;]+/);
      const rest = /[\s,;]$/.test(value) ? '' : (parts.pop() ?? '');
      setEmails((current) =>
        addEmails(
          current,
          parts.filter((p) => p !== '')
        )
      );
      setTyping(rest);
    } else {
      setTyping(value);
    }
  };

  return (
    <Field>
      <FieldLabel htmlFor={id}>Emails</FieldLabel>
      <div
        className="border-input focus-within:ring-ring/50 flex min-h-9 flex-wrap items-center gap-1.5 rounded-md border px-2 py-1.5 focus-within:ring-2"
        onClick={() => input.current?.focus()}
      >
        {emails.map((email) => (
          <Badge
            key={email}
            variant={LOOKS_LIKE_EMAIL.test(email) ? 'outline' : 'destructive'}
            data-testid="invite-email-chip"
            className="gap-1"
          >
            {email}
            <button
              type="button"
              aria-label={`Remove ${email}`}
              onClick={() => setEmails((current) => current.filter((e) => e !== email))}
              disabled={disabled}
            >
              <X className="size-3" />
            </button>
          </Badge>
        ))}
        <input
          ref={input}
          id={id}
          type="text"
          inputMode="email"
          className="min-w-40 flex-1 bg-transparent py-0.5 text-sm outline-none placeholder:text-foreground-muted"
          value={typing}
          onChange={(e) => takeTyped(e.target.value)}
          onBlur={() => {
            setEmails((current) => addEmails(current, splitEmails(typing)));
            setTyping('');
          }}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault();
              if (typing.trim() !== '') takeTyped(`${typing} `);
              else onSubmit();
            } else if (e.key === 'Backspace' && typing === '' && emails.length > 0) {
              setEmails((current) => current.slice(0, -1));
            }
          }}
          placeholder={emails.length === 0 ? 'name@example.com' : 'Add another email…'}
          autoFocus
          disabled={disabled}
        />
      </div>
      {invalid.length > 0 && (
        <FieldDescription>
          <span className="text-destructive">Not an email address: {invalid.join(', ')}</span>
        </FieldDescription>
      )}
    </Field>
  );
}
