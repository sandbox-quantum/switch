import { Button, Link, Stack, Typography } from "@mui/material";
import { CONSOLE_LINK_PREFIX } from "@switch-console/chat-ui/model/console-links";
import { ExternalLink } from "lucide-react";
import { Navigate, Link as RouterLink, useLocation } from "react-router";
import { webLinkTarget } from "../pages/chats/consoleLinkOnWeb";
import { GET_SWITCH_CONSOLE_URL } from "../pages/templates/OpenInConsoleDialog";

const PREFIX = "/open/";

/** The Switch Console link (`switchdash://open/…`) a `/open/…` address
 * stands for. */
export function consoleLinkAt(pathname: string, search: string): string {
  return `${CONSOLE_LINK_PREFIX}${pathname.slice(PREFIX.length)}${search}`;
}

/**
 * `/open/<page>?<query>`: where switch-core sends the https form of a link
 * to a Switch Console page that a chat app was given, on a server with a web
 * dashboard. It opens the page here that does the same job; a page only
 * Switch Console has is offered there, with the way to get it, and a link
 * that names no page says why rather than landing nowhere.
 */
export function OpenConsoleLink() {
  const { pathname, search } = useLocation();
  const link = consoleLinkAt(pathname, search);
  // A bare `/open` names no page, which is not the same as naming a wrong one.
  const target = pathname.length > PREFIX.length ? webLinkTarget(link) : null;
  if (target?.kind === "page") return <Navigate replace to={target.path} />;
  if (target?.kind === "console-only") return <InConsoleOnly link={link} />;
  return (
    <Stack spacing={2} sx={{ maxWidth: 560 }}>
      <Typography variant="h5">Could not open that link</Typography>
      <Typography>
        {target?.kind === "unreadable" ? target.reason : "It doesn't name a Switch page."}
      </Typography>
      <div>
        <Button component={RouterLink} to="/" variant="outlined">
          Go to the start page
        </Button>
      </div>
    </Stack>
  );
}

function InConsoleOnly({ link }: { link: string }) {
  return (
    <Stack spacing={2} sx={{ maxWidth: 560 }}>
      <Typography variant="h5">That page is in Switch Console</Typography>
      <Typography>It has no page in the web dashboard yet.</Typography>
      <div>
        <Button
          component="a"
          href={link}
          variant="contained"
          endIcon={<ExternalLink size="1em" />}
        >
          Open in Switch Console
        </Button>
      </div>
      <Typography variant="body2" sx={{ color: "text.secondary" }}>
        Don’t have Switch Console?{" "}
        <Link href={GET_SWITCH_CONSOLE_URL} target="_blank" rel="noreferrer">
          Get Switch Console
        </Link>
      </Typography>
    </Stack>
  );
}
