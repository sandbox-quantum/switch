import { type ReactNode, useState } from 'react';
import { Checkbox } from '../primitives/checkbox';
import { SearchInput } from '../primitives/search-input';
import { Fact } from './connector-profile';

interface Installation {
  account: string;
  repositories: readonly { id: number; name: string }[];
}

/** Past this many repositories, the checklist gets a search above it. */
export const REPOSITORY_SEARCH_FROM = 5;

function counted(count: number): string {
  return `${count} ${count === 1 ? 'repository' : 'repositories'}`;
}

/** What the Switch GitHub App reaches, in a phrase: "7 repositories on octo-dev". */
export function reachSummary(installations: readonly Installation[]): string {
  const total = installations.reduce((n, i) => n + i.repositories.length, 0);
  if (installations.length === 0) return 'No repositories yet';
  if (installations.length === 1) return `${counted(total)} on ${installations[0].account}`;
  return `${counted(total)} across ${installations.length} accounts`;
}

/**
 * The row under a GitHub connector's General facts: every repository the
 * Switch GitHub App reaches, which is the most any agent can be given. It is
 * changed on GitHub, so the action goes there.
 */
export function ConnectorReach({
  summary,
  action,
  note,
}: {
  summary: string;
  action: ReactNode;
  /** Something wrong with what GitHub reports, such as an organization single sign-on hides; null for nothing. */
  note: string | null;
}) {
  return (
    <div className="border-t border-border pt-4">
      <Fact label="Switch can reach">
        <span className="flex flex-wrap items-center gap-x-4 gap-y-1">
          <span>{summary}</span>
          {action}
        </span>
        <span className="mt-1 block text-xs text-foreground-muted">
          Agents can only be given repositories from these.
        </span>
        {note && (
          <span role="alert" className="mt-1 block text-xs text-foreground-warning">
            {note}
          </span>
        )}
      </Fact>
    </div>
  );
}

/**
 * The repositories one agent may use, as a checklist: the ones already chosen
 * first, a search once there are more than a few, and the rest scrolling
 * under a fixed height. The order is set when the list opens, so a box
 * ticked now stays where it was clicked.
 */
export function RepositoryChecklist({
  repositories,
  selected,
  onChange,
  label,
}: {
  repositories: readonly { id: number; name: string }[];
  selected: readonly number[];
  onChange: (selected: number[]) => void;
  label: string;
}) {
  const [query, setQuery] = useState('');
  const [pinned] = useState(() => new Set(selected));
  const ordered = [...repositories].sort(
    (a, b) => Number(pinned.has(b.id)) - Number(pinned.has(a.id))
  );
  const needle = query.trim().toLowerCase();
  const shown =
    needle === '' ? ordered : ordered.filter((r) => r.name.toLowerCase().includes(needle));
  const toggle = (id: number, on: boolean) =>
    onChange(on ? [...selected, id] : selected.filter((other) => other !== id));

  return (
    <fieldset className="flex min-w-0 flex-col gap-2">
      <div className="flex items-baseline justify-between gap-3">
        <legend className="text-sm font-medium text-foreground">{label}</legend>
        <span className="text-xs text-foreground-muted">
          {selected.length} of {repositories.length} selected
        </span>
      </div>
      {repositories.length > REPOSITORY_SEARCH_FROM && (
        <SearchInput
          aria-label="Search repositories"
          placeholder={`Search ${counted(repositories.length)}`}
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
      )}
      {shown.length === 0 ? (
        <p className="px-1 text-xs text-foreground-muted">No repository matches “{query}”.</p>
      ) : (
        <ul className="max-h-60 divide-y divide-border overflow-auto rounded-[10px] border border-border">
          {shown.map((repository) => {
            const checked = selected.includes(repository.id);
            return (
              <li key={repository.id}>
                <label className="flex cursor-pointer items-center gap-2.5 px-3 py-2 text-sm text-foreground hover:bg-[var(--fill)]">
                  <Checkbox checked={checked} onCheckedChange={(on) => toggle(repository.id, on)} />
                  <span className="truncate" title={repository.name}>
                    {repository.name}
                  </span>
                </label>
              </li>
            );
          })}
        </ul>
      )}
    </fieldset>
  );
}
