import { CircleUser, LogOut, Plus, UserPlus } from "lucide-react";
import {
  Alert,
  Box,
  Dialog,
  DialogContent,
  DialogTitle,
  Divider,
  Menu,
  MenuItem,
  Snackbar,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useState } from "react";
import { Link as RouterLink, useLocation } from "react-router";
import type { MouseEvent } from "react";
import { useAuth } from "../data/AuthContext";
import { CHATS_HOME, chatsScope, useChatsLanding } from "../data/chatsLanding";
import CreateWorkspaceForm from "../pages/onboarding/CreateWorkspaceForm";
import OrganizationSetupForm from "../pages/onboarding/OrganizationSetupForm";
import { type RailItem as RailItemDefinition, railFor } from "../routes/routeTable";
import ThemeModeToggle from "./ThemeModeToggle";
import { useInvitePeople } from "./useInvitePeople";
import { useWebChats } from "../pages/chats/WebChatHost";
import { observer } from "mobx-react-lite";

// The rail follows the window's height: at a laptop's it is sized so an
// operator's eleven labelled items and the account button fit, and it grows
// with the window up to its full size. Shorter still, the items scroll.
const TARGET = "clamp(36px, 4vh, 44px)";
const ICON = "clamp(20px, 2.2vh, 22px)";
const ITEM_GAP = "clamp(4px, 1.4vh, 16px)";
const LABEL = "clamp(0.6875rem, 1.05vh, 0.75rem)";

function RailItem({
  item,
  to,
  active,
  badge,
  tag,
}: {
  item: RailItemDefinition;
  to: string;
  active: boolean;
  badge?: number;
  tag?: string;
}) {
  return (
    // A plain link: NavLink would set aria-current from its own match, which
    // misses the paths an item also stands for (`activeFor`).
    <Box
      component={RouterLink}
      to={to}
      aria-current={active ? "page" : undefined}
      aria-label={item.labelled ? undefined : item.label}
      sx={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        gap: 0.25,
        textDecoration: "none",
        color: "text.primary",
        "&:focus-visible": { outline: "2px solid var(--sw-ring)", outlineOffset: 2, borderRadius: "16px" },
        // Hovering anywhere in the item, its label included, tints the pill;
        // the item already open takes no tint.
        ...(!active && {
          "&:hover .rail-pill": { backgroundColor: "color-mix(in srgb, var(--sw-foreground) 10%, transparent)" },
          "&:active .rail-pill": { backgroundColor: "color-mix(in srgb, var(--sw-foreground) 15%, transparent)" },
        }),
      }}
    >
      <Box
        className="rail-pill"
        sx={{
          position: "relative",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          width: TARGET,
          height: TARGET,
          borderRadius: "12px",
          transition: "background-color 0.15s ease",
          ...(active && {
            backgroundColor: "color-mix(in srgb, var(--sw-card) 80%, transparent)",
            // The dark card barely lifts off the dark canvas, so the open item
            // takes the hover tint two steps brighter instead.
            '[data-mui-color-scheme="dark"] &': {
              backgroundColor: "color-mix(in srgb, var(--sw-foreground) 20%, transparent)",
            },
          }),
        }}
      >
        <item.icon style={{ width: ICON, height: ICON }} />
        {badge !== undefined && badge > 0 && (
          <Box
            sx={{
              position: "absolute",
              top: 2,
              right: 2,
              minWidth: 14,
              height: 14,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              borderRadius: "7px",
              backgroundColor: "primary.main",
              color: "primary.contrastText",
              fontSize: "9px",
              fontWeight: 600,
              px: 0.25,
            }}
            aria-label={`${badge} unread`}
          >
            {badge > 99 ? "99+" : badge}
          </Box>
        )}
      </Box>
      {item.labelled && (
        <Box sx={{ display: "inline-flex", alignItems: "center", gap: 0.35 }}>
          <Typography
            sx={{ fontSize: LABEL, lineHeight: 1, fontWeight: 500, letterSpacing: "-0.01em" }}
          >
            {item.label}
          </Typography>
          {tag && (
            <Box
              component="span"
              sx={{
                fontSize: "8px",
                fontWeight: 700,
                lineHeight: 1,
                letterSpacing: "0.04em",
                px: 0.4,
                py: 0.2,
                borderRadius: "4px",
                bgcolor: "#f8ecc6",
                color: "#8a6412",
                textTransform: "uppercase",
              }}
            >
              {tag}
            </Box>
          )}
        </Box>
      )}
    </Box>
  );
}

/** Invite people from the workspace: a rail button like the items, opening
 * the invitation dialog rather than a page. */
function InviteRailButton({ target, onClick }: { target: string; onClick: () => void }) {
  const label = `Invite people to ${target}`;
  return (
    <Tooltip title={label} placement="right">
      <Box
        component="button"
        onClick={onClick}
        aria-label={label}
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          width: TARGET,
          height: TARGET,
          borderRadius: "12px",
          border: "none",
          cursor: "pointer",
          backgroundColor: "transparent",
          color: "text.primary",
          transition: "background-color 0.15s ease",
          "&:hover": { backgroundColor: "color-mix(in srgb, var(--sw-foreground) 10%, transparent)" },
          "&:active": { backgroundColor: "color-mix(in srgb, var(--sw-foreground) 15%, transparent)" },
          "&:focus-visible": { outline: "2px solid var(--sw-ring)", outlineOffset: 2 },
        }}
      >
        <UserPlus style={{ width: ICON, height: ICON }} />
      </Box>
    </Tooltip>
  );
}

/** What the account button shows: the initials of the first and last words
 * of the person's name, or the first letter of their email when the name
 * gives none. */
export function accountInitials(user: { name: string; email: string } | null): string {
  const words = (user?.name ?? "").split(/\s+/).filter((word) => /^\p{L}/u.test(word));
  const picked = words.length > 1 ? [words[0], words[words.length - 1]] : words;
  const initials = picked.map((word) => Array.from(word)[0]).join("");
  return (initials === "" ? (user?.email ?? "?").charAt(0) : initials).toLocaleUpperCase();
}

const NavRailContent = observer(function NavRailContent() {
  const location = useLocation();
  const { user, session, isOperator, capabilities, logout } = useAuth();
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  // What the menu last failed to do: signing out.
  const [menuError, setMenuError] = useState<string | null>(null);
  const webChats = useWebChats();
  const invite = useInvitePeople();

  // A sign-out that works leaves the dashboard; one that fails says so.
  const signOut = async (action: () => Promise<void>, failure: string) => {
    setAnchor(null);
    try {
      await action();
    } catch (err) {
      setMenuError(`${failure}: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const items = railFor(capabilities);
  // Chats reopens what was last open there.
  const chatsLanding = useChatsLanding(chatsScope(user?.id, session?.tenant?.id));
  const linkFor = (item: RailItemDefinition) => (item.to === CHATS_HOME ? chatsLanding : item.to);
  const isActive = (item: RailItemDefinition) =>
    item.activeFor.some((prefix) => location.pathname.startsWith(prefix));
  const initials = accountInitials(user);

  // Total unread count across all chats for the Chats badge.
  const totalUnread = webChats
    ? Array.from(webChats.chats.chats.values()).reduce(
        (sum, chat) => sum + webChats.chats.unread(chat.roomId),
        0,
      )
    : 0;

  return (
    <Stack
      component="aside"
      sx={{
        width: "var(--nav-rail-width)",
        flexShrink: 0,
        minHeight: 0,
        alignItems: "center",
        py: 1.5,
        color: "text.primary",
      }}
    >
      <Stack component="nav" aria-label="Main" sx={{ width: "100%", flex: 1, minHeight: 0 }}>
        <Stack
          sx={{
            width: "100%",
            alignItems: "center",
            gap: ITEM_GAP,
            // On a window shorter still, the items scroll and the account
            // button stays put; the rail is too narrow for a scrollbar.
            flex: 1,
            minHeight: 0,
            overflowY: "auto",
            overflowX: "hidden",
            scrollbarWidth: "none",
            "&::-webkit-scrollbar": { display: "none" },
          }}
        >
          {items
            .filter((item) => !item.bottom)
            .map((item) => (
              <RailItem
                key={item.to}
                item={item}
                to={linkFor(item)}
                active={isActive(item)}
                badge={item.label === "Chats" ? totalUnread : undefined}
                tag={item.to === "/apps" && capabilities.appsBeta ? "Beta" : undefined}
              />
            ))}
        </Stack>
        {(invite.canInvite || items.some((item) => item.bottom)) && (
          <Stack sx={{ width: "100%", alignItems: "center", gap: ITEM_GAP, pt: 2 }}>
            {invite.canInvite && <InviteRailButton target={invite.target} onClick={invite.open} />}
            {items
              .filter((item) => item.bottom)
              .map((item) => (
                <RailItem
                  key={item.to}
                  item={item}
                  to={linkFor(item)}
                  active={isActive(item)}
                  badge={item.label === "Chats" ? totalUnread : undefined}
                />
              ))}
          </Stack>
        )}
      </Stack>

      <Stack sx={{ width: "100%", alignItems: "center", gap: 2, pt: 2 }}>
        <Box
          component="button"
          onClick={(e: MouseEvent<HTMLElement>) => setAnchor(e.currentTarget)}
          aria-label="Account menu"
          sx={{
            width: TARGET,
            height: TARGET,
            borderRadius: "50%",
            border: "none",
            cursor: "pointer",
            backgroundColor: "primary.main",
            color: "primary.contrastText",
            fontFamily: "inherit",
            fontSize: "0.9375rem",
            fontWeight: 700,
            letterSpacing: "-0.02em",
            "&:focus-visible": { outline: "2px solid var(--sw-ring)", outlineOffset: 2 },
          }}
        >
          {initials}
        </Box>
      </Stack>

      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "top", horizontal: "right" }}
        transformOrigin={{ vertical: "bottom", horizontal: "left" }}
        slotProps={{ paper: { sx: { width: 232, p: 0.5 } } }}
      >
        <Box sx={{ px: 1.5, py: 1 }}>
          <Typography variant="body2" sx={{ fontWeight: 500 }} noWrap>
            {user?.email}
          </Typography>
          {isOperator && (
            <Typography variant="caption" sx={{ color: "text.secondary" }}>
              Platform operator
            </Typography>
          )}
        </Box>
        <Divider sx={{ my: 0.5 }} />
        <MenuItem
          component={RouterLink}
          to="/settings/account"
          onClick={() => setAnchor(null)}
          sx={{ gap: 1 }}
        >
          <CircleUser size={16} />
          Your account
        </MenuItem>
        {/* In the shared account the server decides who may create one. In other modes a person has one organization. */}
        {session?.can_create_workspace &&
          (session.organizations_in_directory || !session.tenants.some((t) => t.organization_id !== null)) && (
            <MenuItem
              onClick={() => {
                setAnchor(null);
                setCreateOpen(true);
              }}
              sx={{ gap: 1 }}
            >
              <Plus size={16} />
              Create organization
            </MenuItem>
          )}
        <Divider sx={{ my: 0.5 }} />
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            px: 1.5,
            py: 0.75,
          }}
        >
          <Typography variant="body2">Theme</Typography>
          <ThemeModeToggle />
        </Box>
        <Divider sx={{ my: 0.5 }} />
        <MenuItem onClick={() => signOut(logout, "Couldn't sign out")} sx={{ gap: 1 }}>
          <LogOut size={16} />
          Sign out
        </MenuItem>
      </Menu>

      {invite.dialog}

      <Dialog open={createOpen} onClose={() => setCreateOpen(false)} maxWidth="xs" fullWidth>
        <DialogTitle>Create an organization</DialogTitle>
        <DialogContent sx={{ pt: "8px !important" }}>
          {session?.organizations_in_directory ? (
            <OrganizationSetupForm landing="/" />
          ) : (
            <CreateWorkspaceForm landing="/" onCancel={() => setCreateOpen(false)} />
          )}
        </DialogContent>
      </Dialog>

      <Snackbar
        open={menuError !== null}
        onClose={() => setMenuError(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      >
        <Alert severity="error" onClose={() => setMenuError(null)}>
          {menuError}
        </Alert>
      </Snackbar>
    </Stack>
  );
});

export default function NavRail() {
  return <NavRailContent />;
}
