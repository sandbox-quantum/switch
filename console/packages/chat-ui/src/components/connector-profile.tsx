import { ArrowLeft, TriangleAlert } from 'lucide-react';
import type { ReactNode } from 'react';
import {
  type CatalogCategory,
  type ConnectorIcon,
  type ConnectorTag,
  TONE_BADGE,
} from '../contracts/connectors';
import { Alert, AlertDescription, AlertTitle } from '../primitives/alert';
import { Badge } from '../primitives/badge';
import { Button } from '../primitives/button';

/**
 * The top of a connector's page: the way back to where it was opened from,
 * its logo, name and state, what it is, the lines about the person's
 * connection to it, and its actions at the right.
 */
export function ConnectorProfileHeader({
  Icon,
  slug,
  name,
  iconUrl,
  beta = false,
  badge,
  tags,
  description,
  back,
  actions,
  children,
}: {
  Icon: ConnectorIcon;
  slug: string;
  name: string;
  /** Its own logo (a custom connector's); null to draw the app's mark. */
  iconUrl: string | null;
  /** Whether the connector is currently in Beta. */
  beta?: boolean;
  badge: ConnectorTag | null;
  /** A custom connector's tags, after the badge; none for the catalogue's. */
  tags: ConnectorTag[];
  description: string;
  back: { label: string; onBack: () => void };
  actions: ReactNode;
  /** The lines under the description: who the person is connected as, and why it can't be used. */
  children: ReactNode;
}) {
  return (
    <div className="flex flex-col gap-4">
      <Button variant="ghost" size="sm" className="-ml-2 w-fit" onClick={back.onBack}>
        <ArrowLeft className="size-4" />
        {back.label}
      </Button>
      <header className="flex flex-col gap-4 sm:flex-row sm:items-start">
        <div className="flex min-w-0 flex-1 items-start gap-4">
          <Icon slug={slug} name={name} size="xl" iconUrl={iconUrl} />
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="truncate text-3xl font-semibold tracking-tight text-foreground">
                {name}
              </h1>
              {beta && (
                <Badge
                  variant="outline"
                  className="shrink-0 border-border-warning bg-background-warning/60 text-foreground-warning"
                >
                  Beta
                </Badge>
              )}
              {[badge, ...tags].map(
                (tag) =>
                  tag && (
                    <Badge key={tag.label} variant={TONE_BADGE[tag.tone]}>
                      {tag.label}
                    </Badge>
                  )
              )}
            </div>
            <p className="text-sm text-foreground-muted">{description}</p>
            {children}
          </div>
        </div>
        <div className="flex shrink-0 flex-wrap gap-2">{actions}</div>
      </header>
    </div>
  );
}

/** Why the connector can't be used in this workspace, with the fix for whoever may make it. */
export function ConnectorNotice({ children, action }: { children: ReactNode; action: ReactNode }) {
  return (
    <div className="flex items-center gap-3 rounded-lg border border-border p-3">
      <p className="flex-1 text-sm">{children}</p>
      {action}
    </div>
  );
}

/**
 * The connector's General section: its category, where it has one, and the
 * facts the app lists after it, three to a row, and a note under them.
 */
export function ConnectorGeneral({
  category,
  categories,
  facts,
  note,
  more,
}: {
  category: string | null;
  /** Resolved browse categories (primary first); falls back to `category` on older servers. */
  categories?: readonly CatalogCategory[];
  facts: { label: string; value: ReactNode }[];
  note: string | null;
  /** More about it, under the facts; null for nothing more. */
  more: ReactNode;
}) {
  const categoryLabels =
    categories && categories.length > 0
      ? categories.map((item) => item.label)
      : category
        ? [category]
        : [];
  return (
    <section className="flex flex-col gap-4">
      <h2 className="text-sm font-semibold text-foreground">General</h2>
      <div className="grid grid-cols-1 gap-6 sm:grid-cols-3">
        {categoryLabels.length > 0 && (
          <Fact label={categoryLabels.length > 1 ? 'Categories' : 'Category'}>
            <div className="flex flex-wrap gap-1.5">
              {categoryLabels.map((label) => (
                <span
                  key={label}
                  className="inline-flex items-center rounded-md border border-border px-2 py-0.5 text-sm"
                >
                  {label}
                </span>
              ))}
            </div>
          </Fact>
        )}
        {facts.map((fact) => (
          <Fact key={fact.label} label={fact.label}>
            {fact.value}
          </Fact>
        ))}
      </div>
      {note && <p className="text-sm text-foreground-muted">{note}</p>}
      {more}
    </section>
  );
}

export function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div>
      <h3 className="text-xs font-medium tracking-wide text-foreground-muted uppercase">{label}</h3>
      <div className="mt-1.5 text-sm text-foreground">{children}</div>
    </div>
  );
}

/**
 * Before someone signs in through the server's own app while the vendor is
 * still reviewing it: the vendor's consent page will warn that the app is
 * unverified, so this names the warning and the link that goes on past it.
 * It names the link's wording, never where it sits, because the vendor
 * rearranges that page.
 */
export function AppInReviewNotice({ vendor }: { vendor: string }) {
  return (
    <Alert className="border-border *:[svg]:text-foreground-warning" data-testid="app-in-review">
      <TriangleAlert aria-hidden />
      <AlertTitle>{vendor} will warn that this app isn&apos;t verified</AlertTitle>
      <AlertDescription>
        <div>
          {vendor} is still reviewing Switch&apos;s app, so it shows a warning page before you sign
          in. To continue, choose the link that starts <span className="font-medium">Go to</span>{' '}
          and ends <span className="font-medium">(unsafe)</span>. If you don&apos;t see it, look
          under <span className="font-medium">Advanced</span>.
        </div>
      </AlertDescription>
    </Alert>
  );
}
