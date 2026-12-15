import { Alert, Box, Button, Stack } from "@mui/material";
import { EntranceHeld } from "@switch-console/chat-ui/components/chat-entrance";
import { type ReactNode, Suspense, lazy, useState } from "react";
import { Outlet, useLocation } from "react-router";
import { FreeBetaProvider, useFreeBetaOpeningByItself } from "../components/FreeBeta";
import { useAuth } from "../data/AuthContext";
import { AGENT_MANAGEMENT, HOSTED_AGENTS } from "../data/featureFlags";
import WebChatHost from "../pages/chats/WebChatHost";
import { GET_STARTED, sentToGetStarted } from "../pages/get-started/paths";
import { FULL_WINDOW } from "../routes/roleMatrix";
import { AREAS, enteredArea } from "../routes/routeTable";
import LinkNoticeBanner from "./LinkNoticeBanner";
import NavRail from "./NavRail";
import PageErrorBoundary from "./PageErrorBoundary";
import { TopBarSlotContext } from "./topBarSlot";
import TopBar from "./TopBar";

// Loaded only on a server with cloud machines.
const CloudWarmUp = lazy(() => import("../pages/get-started/CloudWarmUp"));

/** Warms the person's cloud device under every page, where the server has cloud machines. */
function WarmUp() {
  const { capabilities } = useAuth();
  if (!capabilities.features[HOSTED_AGENTS]) return null;
  return (
    <Suspense fallback={null}>
      <CloudWarmUp />
    </Suspense>
  );
}

const FirstVisitGate = lazy(() =>
  import("../pages/get-started/CloudWarmUp").then((module) => ({ default: module.FirstVisitGate })),
);

/**
 * On an arrival that may be someone's first, where the server has cloud
 * machines, shows nothing until it is known whether to open Get
 * started, so they land there rather than on Home first. Settled once, on
 * arrival: the gate deciding marks the visit, and dropping the gate then
 * would remount every page and dialog under it.
 */
function FirstVisit({ children }: { children: ReactNode }) {
  const { user, session, capabilities } = useAuth();
  const { pathname } = useLocation();
  const userId = user?.id ?? null;
  const tenantId = session?.tenant?.id ?? null;
  const [deciding] = useState(
    () =>
      capabilities.features[HOSTED_AGENTS] === true &&
      capabilities.features[AGENT_MANAGEMENT] === true &&
      userId !== null &&
      tenantId !== null &&
      pathname !== GET_STARTED &&
      !sentToGetStarted(userId, tenantId),
  );
  if (!deciding) return <>{children}</>;
  return (
    <Suspense fallback={null}>
      <FirstVisitGate>{children}</FirstVisitGate>
    </Suspense>
  );
}

/** Keeps the person's chats live under every page. */
function WithChats({ children }: { children: ReactNode }) {
  return <WebChatHost>{children}</WebChatHost>;
}

/** Chats wait to bring in their first messages while the Free Beta, opening by itself, covers them. */
function ChatsWaitForFreeBeta({ children }: { children: ReactNode }) {
  return <EntranceHeld.Provider value={useFreeBetaOpeningByItself()}>{children}</EntranceHeld.Provider>;
}

/** Switch Rooms' brand-blue wash, from the top left. Light theme only: on dark
 *  it reads as a colour cast, so dark keeps its flat canvas. */
const SHELL_WASH =
  "radial-gradient(ellipse 80% 100% at 14% 0%, color-mix(in oklch, var(--sw-brand-blue) 28%, transparent) 0%, color-mix(in oklch, var(--sw-brand-blue) 10%, transparent) 100%)";

/** The signature shell: a slim top bar across the top and a narrow icon rail
 *  beneath it, sitting bare on the canvas, framing a single rounded content
 *  surface. Chrome recedes so the content is the hero — an "app within a
 *  surface", not edge-to-edge chrome.
 *  Organization settings are a place of their own, outside the workspace: no
 *  rail there, and the top bar leads back. A settings area draws its own title
 *  bar, menu and padding across the whole surface; one refused is shown like
 *  any other page. */
export default function PageShell() {
  const { pathname } = useLocation();
  return (
    <FirstVisit>
      <FreeBetaProvider mayOpenByItself={!FULL_WINDOW.includes(pathname)}>
        <Shell />
      </FreeBetaProvider>
    </FirstVisit>
  );
}

function Shell() {
  const { pathname } = useLocation();
  const { capabilities } = useAuth();
  const area = enteredArea(pathname, capabilities);
  const withRail = area === null || !AREAS[area].outsideWorkspace;
  const isWorkflowStudio = pathname.startsWith("/workflows");
  const fullBleed = area !== null || isWorkflowStudio;
  const [topBarSlot, setTopBarSlot] = useState<HTMLDivElement | null>(null);
  if (FULL_WINDOW.includes(pathname))
    return (
      <Box component="main" sx={{ height: "100vh" }}>
        <PageErrorBoundary resetKey={pathname}>
          <Outlet />
        </PageErrorBoundary>
      </Box>
    );
  return (
    <TopBarSlotContext.Provider value={topBarSlot}>
      <Stack
        sx={{
          height: "100vh",
          overflow: "hidden",
          backgroundColor: "var(--sw-brand-clarity-white)",
          backgroundImage: SHELL_WASH,
          '[data-mui-color-scheme="dark"] &': {
            backgroundColor: "var(--sw-canvas)",
            backgroundImage: "none",
          },
        }}
      >
        <ChatsWaitForFreeBeta>
          <WithChats>
            <TopBar slotRef={setTopBarSlot} />
            <Box sx={{ display: "flex", flex: 1, minHeight: 0 }}>
              {withRail && <NavRail />}
              <Stack
                component="main"
                sx={{
                  flex: 1,
                  minWidth: 0,
                  minHeight: 0,
                  overflowY: "auto",
                  ml: withRail ? 0 : "var(--surface-gutter)",
                  mr: "var(--surface-gutter)",
                  mb: "var(--surface-gutter)",
                  borderRadius: "16px",
                  backgroundColor: "background.paper",
                  color: "text.primary",
                  boxShadow: "var(--sw-shadow-surface)",
                  ...(!fullBleed ? { p: 4 } : { overflowY: "hidden" }),
                }}
              >
                <Box sx={!fullBleed ? undefined : { px: 3, pt: 3, "&:empty": { display: "none" } }}>
                  <WarmUp />
                  <WorkspaceMismatchBanner />
                  <StaleSessionBanner />
                  <LinkNoticeBanner />
                </Box>
                <PageErrorBoundary resetKey={pathname}>
                  <Outlet />
                </PageErrorBoundary>
              </Stack>
            </Box>
          </WithChats>
        </ChatsWaitForFreeBeta>
      </Stack>
    </TopBarSlotContext.Provider>
  );
}

/** Says so when the session could not be read again on coming back to the
 * tab, rather than carrying on as if what the page shows were current. */
function StaleSessionBanner() {
  const { staleError, recheck } = useAuth();
  if (staleError === null) return null;
  return (
    <Alert
      severity="warning"
      sx={{ mb: 2 }}
      action={
        <Button color="inherit" size="small" onClick={() => void recheck()}>
          Retry
        </Button>
      }
    >
      Could not check your session with Switch: {staleError}. This page may be out of date.
    </Alert>
  );
}

/** Says so when the server refused a write because another tab moved the
 * session to another workspace: everything this page shows is the old one's,
 * so the way on is to reload it. */
export function WorkspaceMismatchBanner() {
  const { workspaceMismatch } = useAuth();
  if (workspaceMismatch === null) return null;
  return (
    <Alert
      severity="warning"
      sx={{ mb: 2 }}
      action={
        <Button color="inherit" size="small" onClick={() => window.location.reload()}>
          Reload
        </Button>
      }
    >
      {workspaceMismatch}
    </Alert>
  );
}
