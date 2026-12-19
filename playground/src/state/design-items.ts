import type { RoomRouting } from "@switch-console/switch-client/client/chats-client";
import type { RoomItem } from "@switch-console/switch-client/contracts/items";
import { makeAutoObservable, runInAction } from "mobx";
import { DESIGN_ITEM_TYPE, DESIGN_PLUGIN } from "../config";
import { describe, designs } from "../switch";

/**
 * Each design room's pages (its items from the design store, one per page),
 * which page it shows, and what went wrong setting a room up, kept live from
 * the chat stream's item frames.
 */
export class DesignItems {
  /** Room → its pages, oldest first; a room loaded with none maps to null. */
  pages = new Map<string, RoomItem[] | null>();
  /** Room → the page it shows, when one was picked or just changed; the first page otherwise. */
  current = new Map<string, string>();
  errors = new Map<string, string>();
  routingErrors = new Map<string, string>();
  setupProblems = new Map<string, string>();
  /** Room → when one of its pages last changed while open here, for the "New version" signal. */
  freshAt = new Map<string, number>();
  /** Room → what a message that names nobody does there: who the designer is, when it is sent to one agent. */
  routing = new Map<string, RoomRouting>();
  /** Page → the newest version of it the person has seen, kept across visits. */
  seen = new Map<string, number>(Object.entries(JSON.parse(localStorage.getItem(SEEN_KEY) ?? "{}") as Record<string, number>));

  constructor() {
    makeAutoObservable(this);
  }

  /** The page the room shows: undefined while unread, null when the room has none. */
  design(roomId: string): RoomItem | null | undefined {
    const pages = this.pages.get(roomId);
    if (pages === undefined) return undefined;
    if (pages === null || pages.length === 0) return null;
    const picked = this.current.get(roomId);
    return pages.find((page) => page.itemId === picked) ?? pages[0];
  }

  /** Shows `itemId` in its room, and counts what it shows as seen. */
  show(roomId: string, itemId: string): void {
    this.current.set(roomId, itemId);
    this.markSeen(roomId);
  }

  /** Something setting the room up failed that the room should say, beside the routing. */
  noteSetupProblem(roomId: string, text: string): void {
    this.setupProblems.set(roomId, text);
  }

  /** The page has a version the person has not looked at yet. */
  pageIsNew(page: RoomItem): boolean {
    const seen = this.seen.get(page.itemId);
    return page.revision > 0 && seen !== undefined && page.revision > seen;
  }

  /** One of the room's pages has a version the person has not looked at yet. */
  hasNewVersion(roomId: string): boolean {
    return (this.pages.get(roomId) ?? []).some((page) => this.pageIsNew(page));
  }

  /** The person has the room open: whatever version its shown page is at is seen. */
  markSeen(roomId: string): void {
    const page = this.design(roomId);
    if (!page || this.seen.get(page.itemId) === page.revision) return;
    this.markSeenAt(page.itemId, page.revision);
  }

  async loadRouting(roomId: string): Promise<void> {
    try {
      const routing = await designs.roomRouting(roomId);
      runInAction(() => {
        this.routing.set(roomId, routing);
        this.routingErrors.delete(roomId);
      });
    } catch (error) {
      runInAction(() =>
        this.routingErrors.set(roomId, `Could not read who messages that name nobody go to: ${describe(error)}`),
      );
    }
  }

  /**
   * Sends every message that names nobody to `agentId`, or, with null, to
   * nobody (an agent then answers only when mentioned). Another agent joining
   * never changes it; only this does.
   */
  async setDefaultAgent(roomId: string, agentId: string | null): Promise<void> {
    const routing = await designs.setRoomRouting(
      roomId,
      agentId === null ? { mode: "mentions_only" } : { mode: "one_agent", agentId },
    );
    runInAction(() => {
      this.routing.set(roomId, routing);
      this.routingErrors.delete(roomId);
    });
  }

  async load(roomId: string): Promise<void> {
    try {
      const loaded = (await designs.listItems(roomId)).filter(isDesign);
      runInAction(() => {
        const held = this.pages.get(roomId) ?? [];
        const pages = loaded.map((page) => {
          if (!this.seen.has(page.itemId)) this.markSeenAt(page.itemId, page.revision);
          const kept = held.find((each) => each.itemId === page.itemId);
          return kept && kept.revision > page.revision ? kept : page;
        });
        this.pages.set(roomId, pages.length > 0 ? pages : null);
        if (pages.length > 0) this.errors.delete(roomId);
      });
    } catch (error) {
      runInAction(() =>
        this.errors.set(roomId, `The design could not be read from Switch: ${describe(error)}`),
      );
    }
  }

  private markSeenAt(itemId: string, revision: number): void {
    this.seen.set(itemId, revision);
    localStorage.setItem(SEEN_KEY, JSON.stringify(Object.fromEntries(this.seen)));
  }

  /**
   * A page made or changed. `live` is false while the stream catches up on
   * what happened before it connected: nothing in that is news. A page added
   * or given a new version live is the one the room shows next, so whoever
   * works on a page brings everyone to it.
   */
  changed(item: RoomItem, live: boolean): void {
    if (!isDesign(item)) return;
    // A page first heard of through a change made while the app is open was
    // seen up to the version before it; one heard of while catching up, up to it.
    if (!this.seen.has(item.itemId)) this.markSeenAt(item.itemId, live ? Math.max(0, item.revision - 1) : item.revision);
    const pages = this.pages.get(item.roomId) ?? [];
    const held = pages.find((page) => page.itemId === item.itemId);
    if (held && held.revision > item.revision) return;
    const isNews = live && (!held || item.revision > held.revision);
    if (held && item.revision > held.revision) this.freshAt.set(item.roomId, Date.now());
    this.pages.set(item.roomId, held ? pages.map((page) => (page.itemId === item.itemId ? item : page)) : [...pages, item]);
    if (isNews) this.current.set(item.roomId, item.itemId);
    this.errors.delete(item.roomId);
  }

  removed(roomId: string, itemId: string): void {
    const pages = (this.pages.get(roomId) ?? []).filter((page) => page.itemId !== itemId);
    this.pages.set(roomId, pages.length > 0 ? pages : null);
    if (this.current.get(roomId) === itemId) this.current.delete(roomId);
  }

  /** Attaches a design to a room made before designs came with their room. */
  async attach(roomId: string, title: string): Promise<void> {
    try {
      const item = await designs.createItem(roomId, { plugin: DESIGN_PLUGIN, type: DESIGN_ITEM_TYPE, title });
      runInAction(() => this.changed(item, true));
    } catch (error) {
      runInAction(() =>
        this.errors.set(
          roomId,
          `The design could not be attached to this room: Switch answered "${describe(error)}". Is the design store registered with Switch?`,
        ),
      );
    }
  }
}

const SEEN_KEY = "playground.seenPages";

function isDesign(item: RoomItem): boolean {
  return item.type === DESIGN_ITEM_TYPE && item.plugin.slug === DESIGN_PLUGIN;
}
