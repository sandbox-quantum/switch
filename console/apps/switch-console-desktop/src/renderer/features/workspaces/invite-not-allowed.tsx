import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@switch-console/chat-ui/primitives/tooltip';
import type { ReactElement } from 'react';

/**
 * A greyed-out invite control with the reason on hover. The disabled control
 * takes no pointer events, so the wrapper holds the tooltip, and swallows the
 * click so a row the control sits in does not take it as its own. The reason
 * opens to the right, clear of the menu items around the control.
 */
export function InviteNotAllowedTooltip({
  reason,
  children,
}: {
  reason: string;
  children: ReactElement;
}) {
  return (
    <Tooltip>
      <TooltipTrigger
        render={
          <span className="flex" onClick={(event) => event.stopPropagation()}>
            {children}
          </span>
        }
      />
      <TooltipContent side="right">{reason}</TooltipContent>
    </Tooltip>
  );
}
