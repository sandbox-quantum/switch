import type { GetStartedFrameProps } from '@switch-console/chat-ui/components/get-started';

/**
 * A Get started page drawn inside a dialog rather than the first-run window:
 * what buddy says as plain lines, the page's card, then its buttons. For the
 * setup dialog, which sets buddy up on a cloud box with the pages Meet
 * switch-buddy uses.
 */
export function DialogGetStartedFrame({ title, lines, actions, children }: GetStartedFrameProps) {
  return (
    <section aria-label={title} className="flex flex-col gap-4">
      {lines.length > 0 && (
        <div className="flex flex-col gap-1 text-sm text-foreground-muted">
          {lines.map((line) => (
            <p key={line}>{line}</p>
          ))}
        </div>
      )}
      {children}
      {actions && <div className="flex flex-wrap justify-end gap-2">{actions}</div>}
    </section>
  );
}
