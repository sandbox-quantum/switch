import { buddyAgentName, findBuddy } from './buddy';

export type BuddyAgent = {
  agentId: string;
  name: string;
  template?: { id: string; key: string; revision?: number | null } | null;
};

export type TemplateRunResult =
  | { kind: 'created'; agentId: string; name: string }
  | { kind: 'name_taken' }
  /** The person already has a switch-buddy in this workspace (`buddy_exists`): the server makes one each. */
  | { kind: 'buddy_exists' }
  /** The Switch Cloud box is starting or coming back (`machine_starting`): try again shortly. */
  | { kind: 'starting' }
  /**
   * Another run making this person's switch-buddy is still going and the
   * server stopped waiting for it (`buddy_being_created`): it is looked for
   * among their agents, and this run tried again shortly.
   */
  | { kind: 'being_created' }
  | { kind: 'failed'; message: string };

export type CreateBuddyDeps = {
  listAgents: () => Promise<readonly BuddyAgent[]>;
  getTemplate: () => Promise<{ content: string; name: string }>;
  runTemplate: (input: {
    content: string;
    name: string;
    agentName: string;
    provider: string;
    machine: string;
  }) => Promise<TemplateRunResult>;
  recordRun?: () => Promise<void>;
  /** Waits `ms` between tries while a cloud box gets ready; a test passes its own. */
  sleep?: (ms: number) => Promise<void>;
  /** The clock for that wait; a test passes its own. */
  now?: () => number;
};

const NAME_ATTEMPTS = 5;
/** How long making switch-buddy waits for a Switch Cloud box that's getting ready, and how often it tries. */
export const BOX_READY_WAIT_MS = 2 * 60 * 1000;
export const BOX_READY_RETRY_MS = 5 * 1000;
/** The designer's words when the box didn't come back in time (10a, copy v1). */
export const BOX_NOT_READY_MESSAGE =
  "We couldn't get your cloud box ready. Try again, or contact us if it keeps happening.";

/** What creating switch-buddy says when another run making it never finished in time. */
export const BUDDY_BEING_CREATED_MESSAGE =
  'switch-buddy is still being created elsewhere and did not appear in time. Try again in a moment.';

/** What creating switch-buddy says when the server has one for the person that their agents do not list. */
export const BUDDY_EXISTS_UNLISTED_MESSAGE =
  'Switch says you already have a switch-buddy in this workspace, but it is not among your agents yet. Try again in a moment.';

/**
 * Creates the person's switch-buddy from the template, retrying with the next
 * name when one is taken. Returns the buddy they already have, or the one just
 * created.
 *
 * A buddy made meanwhile elsewhere (the dashboard, another Console) is found
 * again rather than made twice: the server refuses a second one
 * (`buddy_exists`), and a taken name may be the person's own buddy, so both
 * read the person's agents again and answer the buddy found there.
 */
export async function createBuddy(
  person: { name: string | null; email: string | null },
  provider: string,
  machine: string,
  deps: CreateBuddyDeps
): Promise<{ agentId: string; name: string }> {
  const existing = await deps.listAgents();
  const mine = findBuddy(existing);
  if (mine) return { agentId: mine.agentId, name: mine.name };
  const template = await deps.getTemplate();
  const taken = new Set(existing.map((agent) => agent.name));
  const now = deps.now ?? Date.now;
  const sleep = deps.sleep ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)));
  const giveUpAt = now() + BOX_READY_WAIT_MS;
  for (let attempt = 0; attempt < NAME_ATTEMPTS; attempt++) {
    const name = buddyAgentName(person, taken);
    const run = () =>
      deps.runTemplate({
        content: template.content,
        name: template.name,
        agentName: name,
        provider,
        machine,
      });
    // A Switch Cloud box still starting or coming back can't take switch-buddy
    // yet: wait for it, trying again, rather than failing with "never connected".
    // Another run making the buddy (another window, the dashboard) is waited
    // out the same way, answering its buddy as soon as it is listed.
    let result = await run();
    while ((result.kind === 'starting' || result.kind === 'being_created') && now() < giveUpAt) {
      if (result.kind === 'being_created') {
        const found = findBuddy(await deps.listAgents());
        if (found) return { agentId: found.agentId, name: found.name };
      }
      await sleep(BOX_READY_RETRY_MS);
      result = await run();
    }
    if (result.kind === 'starting') throw new Error(BOX_NOT_READY_MESSAGE);
    if (result.kind === 'being_created') {
      const found = findBuddy(await deps.listAgents());
      if (found) return { agentId: found.agentId, name: found.name };
      throw new BuddyTemplateRefused(BUDDY_BEING_CREATED_MESSAGE);
    }
    if (result.kind === 'created') {
      void deps.recordRun?.();
      return { agentId: result.agentId, name: result.name };
    }
    if (result.kind === 'buddy_exists' || result.kind === 'name_taken') {
      const listed = await deps.listAgents();
      const found = findBuddy(listed);
      if (found) return { agentId: found.agentId, name: found.name };
      if (result.kind === 'buddy_exists')
        throw new BuddyTemplateRefused(BUDDY_EXISTS_UNLISTED_MESSAGE);
      taken.add(name);
      for (const agent of listed) taken.add(agent.name);
      continue;
    }
    throw new BuddyTemplateRefused(result.message);
  }
  throw new BuddyNamesTaken(
    'Every name tried for switch-buddy is already taken in this workspace.'
  );
}

/** The template run that makes switch-buddy refused, in its own words. */
export class BuddyTemplateRefused extends Error {
  override name = 'BuddyTemplateRefused';
}

/** Every name tried for switch-buddy is already taken. */
export class BuddyNamesTaken extends Error {
  override name = 'BuddyNamesTaken';
}
