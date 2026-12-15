import { createContext, useContext } from "react";

/** Portal target in the center of Gateway's top chrome bar so full-bleed views
 *  (such as the Workflow Studio) can place minimal navigation & mode controls
 *  there instead of stacking a second header bar inside the content surface. */
export const TopBarSlotContext = createContext<HTMLDivElement | null>(null);

export function useTopBarSlot(): HTMLDivElement | null {
  return useContext(TopBarSlotContext);
}
