import type { RoomRouting } from "@switch-console/switch-client/client/chats-client";
import type { RoomItem } from "@switch-console/switch-client/contracts/items";
import { makeAutoObservable, runInAction } from "mobx";
import { DESIGN_ITEM_TYPE, DESIGN_PLUGIN } from "../config";
import { describe, designs } from "../switch";

/**
 * Each design room's design (its item from the design store) and what went
 * wrong setting a room up, kept live from the chat stream's item frames.
 */
export class DesignItems {
  /** Room → its design item; a room loaded with none maps to null. */
  designs = new Map<string, RoomItem | null>();
  errors = new Map<string, string>();
  routingErrors = new Map<string, string>();
  setupProblems = new Map<string, string>();
  /** Room → when its design last changed while open here, for the "New version" signal. */
  freshAt = new Map<string, number>();
  /** Room → what a message that names nobody does there: who the designer is, when it is sent to one agent. */
  routing = new Map<string, RoomRouting>();
  /** Room → the newest version of its design the person has seen, kept across visits. */
  seen = new Map<string, number>(Object.entries(JSON.parse(localStorage.getItem(SEEN_KEY) ?? "{}") as Record<string, number>));

  constructor() {
    makeAutoObservable(this);
  }

  /** Something setting the room up failed that the room should say, beside the routing. */
  noteSetupProblem(roomId: string, text: string): void {
    this.setupProblems.set(roomId, text);
  }

  /** The room's design has a version the person has not looked at yet. */
  hasNewVersion(roomId: string): boolean {
    const design = this.designs.get(roomId);
    const seen = this.seen.get(roomId);
    return !!design && design.revision > 0 && seen !== undefined && design.revision > seen;
  }

  /** The person has the room open: whatever version it shows is seen. */
  markSeen(roomId: string): void {
    const revision = this.designs.get(roomId)?.revision;
    if (revision === undefined || this.seen.get(roomId) === revision) return;
    this.seen.set(roomId, revision);
    localStorage.setItem(SEEN_KEY, JSON.stringify(Object.fromEntries(this.seen)));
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
      const items = await designs.listItems(roomId);
      const design = items.find(isDesign) ?? null;
      runInAction(() => {
        if (design && !this.seen.has(roomId)) this.markSeenAt(roomId, design.revision);
        const held = this.designs.get(roomId);
        if (!held || !design || held.revision <= design.revision) this.designs.set(roomId, design);
        if (design) this.errors.delete(roomId);
      });
    } catch (error) {
      runInAction(() =>
        this.errors.set(roomId, `The design could not be read from Switch: ${describe(error)}`),
      );
    }
  }

  private markSeenAt(roomId: string, revision: number): void {
    this.seen.set(roomId, revision);
    localStorage.setItem(SEEN_KEY, JSON.stringify(Object.fromEntries(this.seen)));
  }

  /**
   * An item made or changed. `live` is false while the stream catches up on
   * what happened before it connected: nothing in that is news.
   */
  changed(item: RoomItem, live: boolean): void {
    if (!isDesign(item)) return;
    // A design first heard of through a change made while the app is open was
    // seen up to the version before it; one heard of while catching up, up to it.
    if (!this.seen.has(item.roomId)) this.markSeenAt(item.roomId, live ? Math.max(0, item.revision - 1) : item.revision);
    const held = this.designs.get(item.roomId);
    if (held && held.revision > item.revision) return;
    if (held && item.revision > held.revision) this.freshAt.set(item.roomId, Date.now());
    this.designs.set(item.roomId, item);
    this.errors.delete(item.roomId);
  }

  removed(roomId: string, itemId: string): void {
    if (this.designs.get(roomId)?.itemId === itemId) this.designs.set(roomId, null);
  }

  /**
   * Makes a new design room what the playground needs: every message that
   * names nobody goes to the designer (another agent still answers when
   * named), and the design is attached. Each failure is kept for the room to
   * show, since the room itself exists.
   */
  async setUp(roomId: string, title: string, designerId: string | null): Promise<void> {
    await Promise.all([this.routeToDesigner(roomId, designerId), this.attach(roomId, title)]);
  }

  async routeToDesigner(roomId: string, designerId: string | null): Promise<void> {
    try {
      await this.setDefaultAgent(roomId, designerId);
    } catch (error) {
      runInAction(() =>
        this.routingErrors.set(
          roomId,
          `Messages that name nobody may not reach the designer: Switch refused to send them all to it (${describe(error)}).`,
        ),
      );
    }
  }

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

const SEEN_KEY = "playground.seenVersions";

function isDesign(item: RoomItem): boolean {
  return item.type === DESIGN_ITEM_TYPE && item.plugin.slug === DESIGN_PLUGIN;
}
