import { ChevronRight } from "lucide-react";
import {
  Box,
  Divider,
  List,
  ListItem,
  ListItemButton,
  ListItemText,
  NativeSelect,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { type ReactNode, useEffect } from "react";
import { Navigate, NavLink, Outlet, useLocation, useNavigate } from "react-router";
import { useAuth } from "../data/AuthContext";
import {
  type SettingsArea,
  clearLandingAfterSwitch,
  landingCarriedAcross,
  rememberedSettingsPage,
  rememberSettingsPage,
} from "../data/settingsLanding";
import { AREAS, accessTo, menuOf } from "./routeTable";
import { NoAccessPage } from "./StatusPages";

/** A settings area: a title bar naming it across the surface, and its
 * section menu, in a column of its own that scrolls on its own, beside the
 * page. The menu lists only the pages this person may open; the area
 * remembers the page they were on. Who may enter the area at all is checked
 * here, so a refused area shows no menu of pages they cannot use.
 *
 * On a narrow window (under `NARROW_SETTINGS`, a phone's width) the menu is
 * a dropdown at the top instead, with the same rows in the same groups, and
 * the page takes the whole width below it.
 *
 * Each group of the menu sits below a rule: the area's own pages, headed
 * "This workspace" in the workspace's area, then the pages about the person
 * (Your account), then, for whoever may enter organization settings, the way
 * into them, which leaves this area. Organization settings has no way back in
 * its menu: the top bar's "Back to workspace" is the one way out. */
export function SettingsLayout({ area }: { area: SettingsArea }) {
  const { capabilities } = useAuth();
  const { pathname } = useLocation();
  const narrow = useMediaQuery(NARROW_SETTINGS);
  const definition = AREAS[area];
  const entry = definition.access(capabilities);
  const allowedHere = accessTo(pathname, capabilities)?.allowed === true;

  useEffect(() => {
    if (entry.allowed && allowedHere) rememberSettingsPage(area, pathname);
  }, [area, pathname, entry.allowed, allowedHere]);

  if (!entry.allowed) return <NoAccessPage access={entry} />;

  const menu = menuOf(area, capabilities);
  const own = menu.filter((item) => !item.personal);
  const personal = menu.filter((item) => item.personal);
  const intoOrganization =
    area === "workspace" && accessTo("/settings/org", capabilities)?.allowed === true;

  return (
    <Stack sx={{ minHeight: 0, flexGrow: 1 }}>
      <Box
        sx={{
          height: 57,
          flexShrink: 0,
          display: "flex",
          alignItems: "center",
          pl: 3,
          borderBottom: 1,
          borderColor: "divider",
        }}
      >
        <Typography component="h1" variant="subtitle1" sx={{ fontWeight: 600 }}>
          {definition.title}
        </Typography>
      </Box>
      {narrow && (
        <SettingsPicker
          title={definition.title}
          groups={[
            { label: area === "workspace" ? "This workspace" : definition.title, items: own },
            { label: "Your account", items: personal },
            {
              label: "Organization",
              items: intoOrganization
                ? [{ label: "Organization settings", path: "/settings/org" }]
                : [],
            },
          ]}
          pathname={pathname}
        />
      )}
      <Stack direction="row" sx={{ minHeight: 0, flexGrow: 1 }}>
        {!narrow && (
          <Box
            component="nav"
            aria-label={definition.title}
            sx={{
              width: 240,
              flexShrink: 0,
              overflowY: "auto",
              borderRight: 1,
              borderColor: "divider",
              px: 2,
              pt: 2.5,
              pb: 2.5,
            }}
          >
            {area === "workspace" && (
              <Typography variant="overline" sx={{ color: "text.secondary", px: 2 }}>
                This workspace
              </Typography>
            )}
            <List dense sx={{ pb: 0, ...(area !== "workspace" && { pt: 0 }) }}>
              {own.map((item) => menuRow(item, pathname, null))}
            </List>
            {personal.length > 0 && (
              <>
                <Divider sx={{ my: 2 }} />
                <List dense disablePadding>
                  {personal.map((item) => menuRow(item, pathname, null))}
                </List>
              </>
            )}
            {intoOrganization && (
              <>
                <Divider sx={{ my: 2 }} />
                <List dense disablePadding>
                  {menuRow(
                    { label: "Organization settings", path: "/settings/org" },
                    pathname,
                    <ChevronRight size={18} style={{ color: "var(--mui-palette-text-secondary)" }} />,
                  )}
                </List>
              </>
            )}
          </Box>
        )}
        <Box
          sx={{
            flexGrow: 1,
            minWidth: 0,
            overflowY: "auto",
            p: narrow ? 2 : 3,
            display: "flex",
            flexDirection: "column",
          }}
        >
          <Outlet />
        </Box>
      </Stack>
    </Stack>
  );
}

/** Under this width the settings menu is a dropdown above the page rather
 * than a column beside it, which would leave a phone's page a word wide. */
export const NARROW_SETTINGS = "(max-width:719.95px)";

type MenuGroup = { label: string; items: { label: string; path: string }[] };

/** The settings menu as a dropdown, for a narrow window: the same rows in the
 * same groups, the current page chosen. Picking a row opens its page. A
 * native select, so a phone shows its own picker and the keyboard works as
 * everywhere. */
function SettingsPicker({
  title,
  groups,
  pathname,
}: {
  title: string;
  groups: MenuGroup[];
  pathname: string;
}) {
  const navigate = useNavigate();
  const rows = groups.flatMap((group) => group.items);
  // The row whose page this is: the longest path the address sits under.
  const current =
    rows
      .filter((row) => pathname === row.path || pathname.startsWith(`${row.path}/`))
      .sort((a, b) => b.path.length - a.path.length)[0]?.path ?? "";
  const shown = groups.filter((group) => group.items.length > 0);
  return (
    <Box
      component="nav"
      aria-label={title}
      sx={{ px: 2, py: 1.5, borderBottom: 1, borderColor: "divider", flexShrink: 0 }}
    >
      <NativeSelect
        fullWidth
        value={current}
        onChange={(event) => {
          if (event.target.value) navigate(event.target.value);
        }}
        inputProps={{ "aria-label": `${title}: page` }}
      >
        {current === "" && (
          <option value="" disabled>
            Choose a page
          </option>
        )}
        {shown.length === 1
          ? options(shown[0].items)
          : shown.map((group) => (
              <optgroup key={group.label} label={group.label}>
                {options(group.items)}
              </optgroup>
            ))}
      </NativeSelect>
    </Box>
  );
}

function options(items: { label: string; path: string }[]) {
  return items.map((item) => (
    <option key={item.path} value={item.path}>
      {item.label}
    </option>
  ));
}

function menuRow(item: { label: string; path: string }, pathname: string, trailing: ReactNode) {
  return (
    <ListItem key={item.path} disablePadding>
      <ListItemButton
        component={NavLink}
        to={item.path}
        selected={pathname === item.path || pathname.startsWith(`${item.path}/`)}
        sx={{ borderRadius: 1 }}
      >
        <ListItemText primary={item.label} />
        {trailing}
      </ListItemButton>
    </ListItem>
  );
}

/** An area opened without naming a page. After a workspace switch from a
 * settings page, that page; otherwise the page last open in the area. Either
 * only when this person may open it in this workspace, and the area's first
 * page when not, so a switch or a change of role never lands someone on a
 * page they cannot use. A page named in the URL is different: it shows why it
 * is refused (`Guarded`). */
export function SettingsIndex({ area }: { area: SettingsArea }) {
  const { capabilities } = useAuth();
  const definition = AREAS[area];
  const entry = definition.access(capabilities);
  // Only the workspace area is where a switch lands.
  const carried = area === "workspace" ? landingCarriedAcross() : null;
  useEffect(() => {
    if (area === "workspace") clearLandingAfterSwitch();
  }, [area]);

  if (!entry.allowed) return <NoAccessPage access={entry} />;

  const candidates = [carried, rememberedSettingsPage(area)].filter(
    (path): path is string => path !== null,
  );
  // The area's first page, unless this person may not open it: then the
  // first of its menu they may.
  const fallbacks = [definition.first, ...menuOf(area, capabilities).map((item) => item.path)];
  const landing =
    [...candidates, ...fallbacks].find(
      (path) => accessTo(path, capabilities)?.allowed === true,
    ) ?? definition.first;
  return <Navigate to={landing} replace />;
}
