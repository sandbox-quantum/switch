import { Button } from "@switch-console/chat-ui/primitives/button";
import type { ReactNode } from "react";

/** A shared Console dialog's `openExternal` on the web: a new tab, which the browser always opens. */
export function openExternal(url: string): Promise<boolean> {
  window.open(url, "_blank", "noopener,noreferrer");
  return Promise.resolve(true);
}

/** A shared Console dialog's `ConfirmButton` on the web, where nothing has to be confirmed twice. */
export function WebConfirmButton(props: { onClick: () => void; disabled: boolean; children: ReactNode }) {
  return <Button {...props} />;
}
