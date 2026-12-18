/** The kind of room the playground keeps to itself: Switch lists only these here, and these only here. */
export const DESIGN_ROOM_KIND = "design";

/** The plug-in that keeps the designs, and its item type, as registered in Switch. */
export const DESIGN_PLUGIN = "design-store";
export const DESIGN_ITEM_TYPE = "design";

/** The name the playground tells Switch it is, on every request. */
export const CLIENT_NAME = "playground";

function designerAgent(): string {
  if (new URLSearchParams(window.location.search).has("sample")) return "designer";
  const name = (import.meta.env.VITE_DESIGNER_AGENT as string | undefined)?.trim();
  if (!name)
    throw new Error(
      "No designer agent is configured. Set VITE_DESIGNER_AGENT in playground/.env to the agent's unique name, then restart the dev server.",
    );
  return name;
}

/** Read when a design is made, so a missing setting shows there rather than blanking the app. */
export const config = { designerAgent };
