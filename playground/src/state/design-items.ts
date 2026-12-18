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
  /** Room → when its design last changed while open here, for the "New version" signal. */
  freshAt = new Map<string, number>();

  constructor() {
    makeAutoObservable(this);
  }

  async load(roomId: string): Promise<void> {
    try {
      const items = await designs.listItems(roomId);
      const design = items.find(isDesign) ?? null;
      runInAction(() => {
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

  changed(item: RoomItem): void {
    if (!isDesign(item)) return;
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
  async setUp(roomId: string, title: string, designerId: string): Promise<void> {
    await Promise.all([this.routeToDesigner(roomId, designerId), this.attach(roomId, title)]);
  }

  async routeToDesigner(roomId: string, designerId: string): Promise<void> {
    try {
      await designs.setRoomRouting(roomId, { mode: "one_agent", agentId: designerId });
      runInAction(() => this.routingErrors.delete(roomId));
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
      runInAction(() => this.changed(item));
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

function isDesign(item: RoomItem): boolean {
  return item.type === DESIGN_ITEM_TYPE && item.plugin.slug === DESIGN_PLUGIN;
}
