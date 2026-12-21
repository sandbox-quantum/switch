import type { ChatsClientDeps } from './chats-client';

/** The header the gateway names a list's next page in (`gateway/paging.py`). */
export const NEXT_CURSOR_HEADER = 'X-Next-Cursor';

/**
 * Every row of a paged gateway list, following `X-Next-Cursor` from page to
 * page. `path` may carry a query of its own; the cursor is added to it.
 */
export async function allPages(
  call: ChatsClientDeps['call'],
  path: string,
  what: string
): Promise<unknown[]> {
  const rows: unknown[] = [];
  let cursor: string | null = null;
  do {
    const page: string =
      cursor === null
        ? path
        : `${path}${path.includes('?') ? '&' : '?'}${new URLSearchParams({ cursor })}`;
    const response = await call(page, {});
    const body: unknown = await response.json();
    if (!Array.isArray(body))
      throw new Error(`Switch answered ${what} with something other than a list.`);
    rows.push(...body);
    cursor = response.headers.get(NEXT_CURSOR_HEADER);
  } while (cursor !== null);
  return rows;
}
