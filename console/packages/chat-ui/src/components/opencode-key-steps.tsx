import { ChevronRight, ExternalLink } from 'lucide-react';
import { buttonVariants } from '../primitives/button';

/** Where an OpenCode account's API keys are made, and OpenCode's own word on them. */
export const OPENCODE_CONSOLE_URL = 'https://opencode.ai/console';
export const OPENCODE_KEYS_DOC_URL = 'https://opencode.ai/docs/console/api#personal-api-keys';

/** Whether a login hint is OpenCode's API key, told as `OpenCodeKeySteps` rather than a line. */
export function isOpenCodeKey(provider: string, kind: string): boolean {
  return provider === 'opencode' && kind === 'api-key';
}

/**
 * How to make the OpenCode Go API key OpenCode is given: a personal API key,
 * made in the person's OpenCode console. A personal key works on every Go
 * plan, where Go Teams does not cover a service account's, and any member
 * may make one. The links open in a new tab (Console sends those to the
 * browser).
 */
export function OpenCodeKeySteps() {
  const sep = <ChevronRight aria-hidden className="mx-0.5 inline size-3 align-[-1px]" />;
  return (
    <div className="space-y-2 text-xs text-foreground">
      <p>Make a personal API key in your OpenCode account:</p>
      <ol className="list-decimal space-y-1.5 pl-5">
        <li>
          <a
            className={buttonVariants({ variant: 'outline', size: 'sm' })}
            href={OPENCODE_CONSOLE_URL}
            target="_blank"
            rel="noopener noreferrer"
          >
            <ExternalLink className="size-3.5" />
            Open the OpenCode console
          </a>
        </li>
        <li>
          <b>Account</b>
          {sep}
          <b>Personal API keys</b>
          {sep}
          <b>Add API key</b>. Pick your workspace, then <b>Create</b>.
        </li>
        <li>Copy the key (it’s only shown once) and paste it here.</li>
      </ol>
      <p className="text-foreground-muted">
        OpenCode then uses your OpenCode Go subscription.{' '}
        <a
          className="text-foreground underline underline-offset-2"
          href={OPENCODE_KEYS_DOC_URL}
          target="_blank"
          rel="noopener noreferrer"
        >
          About OpenCode API keys
        </a>
      </p>
    </div>
  );
}
