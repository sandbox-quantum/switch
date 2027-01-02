import { Alert, Box, CircularProgress, Link } from "@mui/material";
import { ChevronLeft, ExternalLink, Upload } from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { Link as RouterLink, useNavigate, useParams, useSearchParams } from "react-router";
import type {
  InstalledApp,
  AppManifest,
  AppSetup,
  AppVersion,
} from "@switch-console/switch-client/contracts/apps";
import ConfirmDialog from "../../components/ConfirmDialog";
import { useAuth } from "../../data/AuthContext";
import { appsClient } from "../../data/clients";
import { useAgents } from "../../data/hooks";
import AppArt, { TILES } from "./AppArt";
import { UploadVersionDialog, UploadedDialog, VersionsPanel, goLiveQuestion } from "./AppVersions";
import { EditDialog, SecretDialog, describe, safeHttpUrl } from "./appDialogs";
import {
  AppButton,
  Banner,
  FIELD_HINT_SX,
  FIELD_INPUT_SX,
  FIELD_LABEL_SX,
  INK,
  INK_2,
  INK_3,
  LINE,
  PAGE_SX,
  PageTitle,
  SectionTitle,
  StateChip,
  WASH,
} from "./appLook";
import { type AppEntry, TILE_COLORS, type TileColor, madeByLabel, tileColor, useApps } from "./appModel";

type TabKey = "about" | "versions" | "settings" | "advanced";

const TAB_LABELS: Record<TabKey, string> = {
  about: "About",
  versions: "Versions",
  settings: "Settings",
  advanced: "Advanced",
};

/** The tabs `app` has for the signed-in person: About for everyone, the rest for whoever manages it. */
function tabsOf(app: AppEntry): TabKey[] {
  const hosted = app.draft !== null || app.app?.hosted === true;
  const tabs: TabKey[] = ["about"];
  if (app.canManage && hosted) tabs.push("versions");
  if (app.canManage) tabs.push("settings");
  if (app.app !== null || app.canManage) tabs.push("advanced");
  return tabs;
}

/**
 * One app: what it is (About) and, for a workspace admin or whoever made it,
 * its versions, how it is shown and set up, and the details its builders need.
 */
export default function AppPage() {
  const { slug = "" } = useParams();
  // The tab is in the query, not the path: under `/apps/`, a longer path is a hosted app's own address.
  const tab = useSearchParams()[0].get("tab");
  const { data: apps, error, loading, refetch } = useApps();
  const app = apps?.find((entry) => entry.slug === slug) ?? null;

  return (
    <Box sx={PAGE_SX}>
      <Crumb />
      {loading && !apps && <CircularProgress size={24} />}
      {error && <Alert severity="error">Could not read the workspace's apps: {error}</Alert>}
      {apps && app === null && (
        <Alert severity="info">
          There is no app <code>{slug}</code> in this workspace, or it is a draft only its maker and the workspace's
          admins can see.
        </Alert>
      )}
      {app && <AppView app={app} tab={tab} onChanged={() => void refetch()} />}
    </Box>
  );
}

/** The way back to the list of apps, above a page's title. */
export function Crumb() {
  return (
    <Box
      component={RouterLink}
      to="/apps"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: "6px",
        fontSize: 14,
        color: INK_2,
        mb: "18px",
        textDecoration: "none",
        "&:hover": { color: INK },
      }}
    >
      <ChevronLeft size={14} />
      Apps
    </Box>
  );
}

function AppView({ app, tab, onChanged }: { app: AppEntry; tab: string | null; onChanged: () => void }) {
  const { capabilities } = useAuth();
  const tabs = tabsOf(app);
  const current = tabs.find((key) => key === tab) ?? "about";
  const installed = app.app;
  const open =
    !app.disabledByOperator && installed && installed.urls.length > 0
      ? safeHttpUrl(installed.urls[0])
      : null;
  const by = madeByLabel(app);
  const hasDraft =
    app.draft !== null || (installed?.hosted === true && installed.liveVersion === null);
  const offlineAgentSlots = app.setup.filter(
    (slot) => slot.type === "agent" && slot.value && (slot.agentStatus === "offline" || slot.agentStatus === "missing"),
  );

  return (
    <Box sx={PAGE_SX}>
      <Box sx={{ display: "flex", gap: 3, alignItems: "center", mb: "26px", flexWrap: "wrap" }}>
        <AppArt app={app} glyph={44} picture={false} sx={{ width: 148, height: 106, flex: "none" }} />
        <Box sx={{ flex: 1, minWidth: 260 }}>
          <PageTitle size={36}>{app.name}</PageTitle>
          <Box
            sx={{
              display: "flex",
              gap: 1,
              alignItems: "center",
              flexWrap: "wrap",
              mt: "10px",
              fontSize: 13.5,
              color: INK_3,
            }}
          >
            {installed ? <StateChip tone="live">Live</StateChip> : <StateChip tone="draft">Draft · not live yet</StateChip>}
            {app.official && <StateChip tone="official">Official</StateChip>}
            {capabilities.appsBeta && <StateChip tone="beta">Beta</StateChip>}
            {app.visibility === "admins" && <StateChip tone="plain">Admins only</StateChip>}
            {app.disabledByOperator && <StateChip tone="need">Disabled by operator</StateChip>}
            {app.needsSetup > 0 && <StateChip tone="need">Needs setup</StateChip>}
            <span>
              {!installed
                ? "Not live yet"
                : installed.hosted && installed.liveVersion !== null
                  ? `v${installed.liveVersion}`
                  : "Live"}
            </span>
            {by && (
              <>
                <span>·</span>
                <span>By {by}</span>
              </>
            )}
          </Box>
        </Box>
        {open && (
          <AppButton component="a" href={open} target="_blank" rel="noreferrer" tone="primary" icon={<ExternalLink />}>
            Open app
          </AppButton>
        )}
      </Box>
      {app.disabledByOperator && (
        <Alert severity="error" sx={{ mb: "20px", maxWidth: 980 }}>
          This app has been temporarily disabled by a Switch operator and cannot be opened right now.
        </Alert>
      )}
      {!app.disabledByOperator && offlineAgentSlots.length > 0 && (
        <Banner
          tone="draft"
          title="Designated agent is offline"
          actions={
            tabs.includes("settings") && (
              <AppButton component={RouterLink} to={`/apps/${app.slug}?tab=settings`}>
                Review setup
              </AppButton>
            )
          }
        >
          {offlineAgentSlots.map((slot) => `${slot.label} (${slot.value})`).join(", ")} is currently{" "}
          {offlineAgentSlots[0].agentStatus === "missing" ? "missing from this workspace" : "offline"}. Start the
          agent or pick another one in Settings.
        </Banner>
      )}
      <Box role="tablist" sx={{ display: "flex", gap: "26px", borderBottom: `1px solid ${LINE}`, mb: "26px" }}>
        {tabs.map((key) => (
          <Box
            key={key}
            component={RouterLink}
            role="tab"
            aria-selected={key === current}
            to={key === "about" ? `/apps/${app.slug}` : `/apps/${app.slug}?tab=${key}`}
            sx={{
              padding: "10px 0 11px",
              fontWeight: 500,
              fontSize: 15,
              textDecoration: "none",
              color: key === current ? INK : INK_3,
              borderBottom: "2px solid",
              borderColor: key === current ? INK : "transparent",
              mb: "-1px",
              display: "inline-flex",
              alignItems: "center",
              gap: "6px",
            }}
          >
            {TAB_LABELS[key]}
            {key === "versions" && hasDraft && (
              <StateChip tone="draft" small>
                Draft
              </StateChip>
            )}
            {key === "settings" && app.needsSetup > 0 && (
              <StateChip tone="need" small>
                {app.needsSetup} to fill
              </StateChip>
            )}
          </Box>
        ))}
      </Box>
      {current === "about" && <AboutTab app={app} canSetUp={tabs.includes("settings")} />}
      {current === "versions" && <VersionsTab app={app} onChanged={onChanged} />}
      {current === "settings" && <SettingsTab key={app.slug} app={app} onChanged={onChanged} />}
      {current === "advanced" && <AdvancedTab app={app} onChanged={onChanged} />}
    </Box>
  );
}

function Facts({ children }: { children: ReactNode }) {
  return (
    <Box
      component="dl"
      sx={{
        m: 0,
        "& > div": { padding: "11px 0", borderTop: `1px solid ${LINE}` },
        "& > div:first-of-type": { borderTop: 0, paddingTop: 0 },
        "& dt": { fontSize: 12.5, color: INK_3 },
        "& dd": { m: "2px 0 0", fontSize: 14.5, overflowWrap: "anywhere" },
      }}
    >
      {children}
    </Box>
  );
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div>
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function AboutTab({ app, canSetUp }: { app: AppEntry; canSetUp: boolean }) {
  const installed = app.app;
  const by = madeByLabel(app);
  const steps = app.about.howItWorks;
  const agents = installed?.agents ?? [];
  return (
    <Box>
      {app.needsSetup > 0 && (
        <Banner
          tone="draft"
          title={`${app.name} needs setup`}
          actions={
            canSetUp && (
              <AppButton component={RouterLink} to={`/apps/${app.slug}?tab=settings`}>
                Go to Settings
              </AppButton>
            )
          }
        >
          {app.needsSetup} {app.needsSetup === 1 ? "thing" : "things"} to fill in before it can start new rooms.
          {!canSetUp && " A workspace admin fills them in."}
        </Banner>
      )}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", lg: "minmax(0, 1fr) 300px" },
          gap: "44px",
          maxWidth: 1180,
        }}
      >
        <Box sx={{ minWidth: 0 }}>
          <SectionTitle sx={{ mb: "10px" }}>About</SectionTitle>
          <Box
            component="p"
            sx={{ fontSize: 16.5, lineHeight: 1.55, color: INK_2, maxWidth: "62ch", m: "0 0 12px" }}
          >
            {app.description ?? "This app has no description yet."}
          </Box>
          {steps.length > 0 && (
            <>
              <SectionTitle sx={{ mt: "34px" }}>How it works</SectionTitle>
              <Box
                component="ol"
                sx={{ listStyle: "none", m: "14px 0 0", p: 0, display: "grid", gap: "12px", maxWidth: "62ch" }}
              >
                {steps.map((step, index) => (
                  <Box
                    component="li"
                    key={`${index}:${step}`}
                    sx={{ display: "flex", gap: "14px", alignItems: "center", fontSize: 15.5, color: INK }}
                  >
                    <Box
                      aria-hidden
                      sx={{
                        flex: "none",
                        width: 30,
                        height: 30,
                        borderRadius: "50%",
                        border: `1px solid ${LINE}`,
                        display: "grid",
                        placeItems: "center",
                        fontSize: 14,
                        fontWeight: 600,
                        color: INK_2,
                      }}
                    >
                      {index + 1}
                    </Box>
                    {step}
                  </Box>
                ))}
              </Box>
            </>
          )}
        </Box>
        <Box component="aside">
          <Facts>
            {by && <Fact label="Made by">{by}</Fact>}
            <Fact label="Live version">
              {!installed
                ? "None yet · only you and the workspace's admins see it"
                : installed.hosted
                  ? installed.liveVersion === null
                    ? "None yet"
                    : `v${installed.liveVersion}`
                  : "Served by whoever built it"}
            </Fact>
            {installed && (
              <Fact label="Agents it brings into a room">
                {agents.length === 0 ? "None" : agents.map((agent) => agent.key).join(", ")}
              </Fact>
            )}
          </Facts>
        </Box>
      </Box>
    </Box>
  );
}

function VersionsTab({ app, onChanged }: { app: AppEntry; onChanged: () => void }) {
  const admin = useAuth().capabilities.administersWorkspace;
  const [reloadKey, setReloadKey] = useState(0);
  const [uploading, setUploading] = useState(false);
  const [uploaded, setUploaded] = useState<AppVersion | null>(null);
  const [goingLive, setGoingLive] = useState<{ version: AppVersion; liveVersion: number | null } | null>(null);
  const [secret, setSecret] = useState<InstalledApp | null>(null);
  const liveVersion = app.app?.liveVersion ?? null;

  const changed = () => {
    setReloadKey((key) => key + 1);
    onChanged();
  };

  // The question outlives `goingLive`, so the dialog still reads right while it closes.
  const question = useRef<ReturnType<typeof goLiveQuestion> | null>(null);
  if (goingLive) question.current = goLiveQuestion(app.name, goingLive.version.version, goingLive.liveVersion);

  return (
    <Box>
      <VersionsPanel
        slug={app.slug}
        name={app.name}
        reloadKey={reloadKey}
        canMakeLive={admin}
        onUpload={() => setUploading(true)}
        onMakeLive={(version, live) => setGoingLive({ version, liveVersion: live })}
        onDeleted={changed}
      />
      {uploading && (
        <UploadVersionDialog
          name={app.name}
          onClose={() => setUploading(false)}
          onDone={(version) => {
            setUploading(false);
            setUploaded(version);
            changed();
          }}
        />
      )}
      {uploaded && !goingLive && (
        <UploadedDialog
          version={uploaded}
          name={app.name}
          liveVersion={liveVersion}
          onMakeLive={admin ? () => setGoingLive({ version: uploaded, liveVersion }) : null}
          onClose={() => setUploaded(null)}
        />
      )}
      <ConfirmDialog
        open={goingLive !== null}
        title={question.current?.title ?? ""}
        description={question.current?.description}
        confirmLabel={question.current?.confirmLabel ?? "Make live"}
        tone="plain"
        onConfirm={async () => {
          if (!goingLive) return;
          const installed = await appsClient.makeLive(goingLive.version.slug, goingLive.version.version);
          setUploaded(null);
          setGoingLive(null);
          if (installed.secret !== null) setSecret(installed);
          changed();
        }}
        onClose={() => setGoingLive(null)}
      />
      {secret && <SecretDialog installed={secret} onClose={() => setSecret(null)} />}
    </Box>
  );
}

/** The five tile colours to pick from, the chosen one ringed. */
export function Swatches({
  value,
  disabled,
  onChange,
}: {
  value: TileColor;
  disabled?: boolean;
  onChange: (color: TileColor) => void;
}) {
  return (
    <Box role="radiogroup" aria-label="Tile colour" sx={{ display: "flex", gap: "10px" }}>
      {TILE_COLORS.map((color) => (
        <Box
          key={color}
          component="button"
          type="button"
          role="radio"
          aria-checked={color === value}
          aria-label={color}
          disabled={disabled}
          onClick={() => onChange(color)}
          sx={{
            width: 44,
            height: 32,
            borderRadius: "9px",
            border: "2px solid",
            borderColor: color === value ? INK : "transparent",
            bgcolor: TILES[color].background,
            outline: "1px solid rgba(16,18,20,.08)",
            cursor: "pointer",
            p: 0,
          }}
        />
      ))}
    </Box>
  );
}

/** The cover image's field: the picture as it is, and the buttons to give one or take it away. */
export function CoverField({
  thumb,
  has,
  busy,
  onPick,
  onRemove,
}: {
  thumb: ReactNode;
  /** There is an image to replace or remove. */
  has: boolean;
  busy: boolean;
  onPick: (file: File) => void;
  onRemove: () => void;
}) {
  return (
    <Box>
      <Box component="span" sx={FIELD_LABEL_SX}>
        Cover image
      </Box>
      <Box sx={{ display: "flex", gap: 2, alignItems: "flex-start", flexWrap: "wrap" }}>
        <Box sx={{ width: 168, flex: "none" }}>{thumb}</Box>
        <Box sx={{ flex: 1, minWidth: 220 }}>
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
            <AppButton component="label" small icon={<Upload />} disabled={busy}>
              {has ? "Replace image" : "Add an image"}
              <input
                hidden
                type="file"
                accept="image/png,image/jpeg,image/webp"
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  event.target.value = "";
                  if (file) onPick(file);
                }}
              />
            </AppButton>
            {has && (
              <AppButton small tone="ghost" disabled={busy} onClick={onRemove}>
                Remove
              </AppButton>
            )}
          </Box>
          <Box sx={FIELD_HINT_SX}>
            Shown on the app's card on the Apps page. PNG, JPEG or WebP, at most 2 MB; a screenshot works well: it is framed
            on the tile colour and cut off at the right and bottom. Without one, the card shows the tile colour and icon.
          </Box>
        </Box>
      </Box>
    </Box>
  );
}

function SettingsTab({ app, onChanged }: { app: AppEntry; onChanged: () => void }) {
  const [name, setName] = useState(app.name);
  const [description, setDescription] = useState(app.description ?? "");
  const [color, setColor] = useState<TileColor>(tileColor(app));
  const [busy, setBusy] = useState(false);
  const [coverBusy, setCoverBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  const unchanged =
    name.trim() === app.name && description.trim() === (app.description ?? "") && color === tileColor(app);

  const save = async () => {
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      await appsClient.changeDetails(app.slug, {
        name: name.trim(),
        description: description.trim() || null,
        color,
      });
      setSaved(true);
      onChanged();
    } catch (failure) {
      setError(describe(failure));
    }
    setBusy(false);
  };

  const cover = async (work: () => Promise<void>) => {
    setCoverBusy(true);
    setError(null);
    try {
      await work();
      onChanged();
    } catch (failure) {
      setError(describe(failure));
    }
    setCoverBusy(false);
  };

  return (
    <Box>
      <SectionTitle>About</SectionTitle>
      <Box sx={{ maxWidth: 620, display: "grid", gap: "20px", mt: 2 }}>
        <Box>
          <Box component="label" htmlFor="app-name" sx={FIELD_LABEL_SX}>
            Name
          </Box>
          <Box
            component="input"
            id="app-name"
            type="text"
            value={name}
            onChange={(event) => setName(event.target.value)}
            sx={FIELD_INPUT_SX}
          />
        </Box>
        <Box>
          <Box component="label" htmlFor="app-description" sx={FIELD_LABEL_SX}>
            Description
          </Box>
          <Box
            component="textarea"
            id="app-description"
            value={description}
            onChange={(event) => setDescription(event.target.value)}
            sx={{ ...FIELD_INPUT_SX, minHeight: 84, resize: "vertical", display: "block" }}
          />
          <Box sx={FIELD_HINT_SX}>Shown on the Apps page and on the app's own page.</Box>
        </Box>
        <CoverField
          thumb={
            <AppArt
              app={{ slug: app.slug, about: { ...app.about, color } }}
              glyph={44}
              picture
              sx={{ aspectRatio: "16 / 10", borderRadius: "12px" }}
            />
          }
          has={app.about.cover !== null}
          busy={coverBusy}
          onPick={(file) => void cover(() => appsClient.setCover(app.slug, file))}
          onRemove={() => void cover(() => appsClient.removeCover(app.slug))}
        />
        <Box>
          <Box component="span" sx={FIELD_LABEL_SX}>
            Tile colour
          </Box>
          <Swatches value={color} onChange={setColor} />
          <Box sx={FIELD_HINT_SX}>Behind the cover image, and behind the icon where the app has none.</Box>
        </Box>
        {error && (
          <Alert severity="error" sx={{ overflowWrap: "anywhere" }}>
            {error}
          </Alert>
        )}
        {saved && unchanged && <Alert severity="success">Saved.</Alert>}
        <Box>
          <AppButton tone="primary" onClick={() => void save()} disabled={busy || unchanged || name.trim() === ""}>
            {busy ? "Saving…" : "Save changes"}
          </AppButton>
        </Box>
      </Box>
      <SetupSection app={app} onChanged={onChanged} />
      <AccessAndUpdatesSection app={app} onChanged={onChanged} />
    </Box>
  );
}

function AccessAndUpdatesSection({ app, onChanged }: { app: AppEntry; onChanged: () => void }) {
  const admin = useAuth().capabilities.administersWorkspace;
  const installed = app.app;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!admin || !installed) return null;

  const pinned = installed.officialPinnedVersion !== null && installed.officialPinnedVersion !== undefined;

  const run = async (work: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await work();
      onChanged();
    } catch (failure) {
      setError(describe(failure));
    }
    setBusy(false);
  };

  return (
    <Box sx={{ mt: "44px", pt: "32px", borderTop: `1px solid ${LINE}`, maxWidth: 760 }}>
      <SectionTitle>Access</SectionTitle>
      {error && (
        <Alert severity="error" sx={{ mt: 1.5, mb: 1.5 }}>
          {error}
        </Alert>
      )}
      <Box sx={{ border: `1px solid ${LINE}`, borderRadius: "16px", bgcolor: "#fff", mt: 2 }}>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 2,
            p: "16px 18px",
            flexWrap: "wrap",
          }}
        >
          <Box>
            <Box sx={{ fontWeight: 600 }}>Who can open {app.name}</Box>
            <Box sx={{ fontSize: 13.5, color: INK_2 }}>
              Restricting to workspace admins hides this app from non-admin members.
            </Box>
          </Box>
          <Box
            role="radiogroup"
            aria-label="App visibility"
            sx={{ display: "inline-flex", bgcolor: WASH, borderRadius: "9px", p: "3px", gap: "2px" }}
          >
            {(
              [
                { key: "workspace", label: "Everyone" },
                { key: "admins", label: "Admins only" },
              ] as const
            ).map((opt) => {
              const active = app.visibility === opt.key;
              return (
                <Box
                  key={opt.key}
                  component="button"
                  type="button"
                  role="radio"
                  aria-checked={active}
                  disabled={busy || active}
                  onClick={() => void run(() => appsClient.setVisibility(app.slug, opt.key))}
                  sx={{
                    border: 0,
                    padding: "5px 12px",
                    borderRadius: "7px",
                    font: "inherit",
                    fontSize: 13.5,
                    fontWeight: 500,
                    cursor: active ? "default" : "pointer",
                    color: active ? INK : INK_2,
                    bgcolor: active ? "#fff" : "transparent",
                    boxShadow: active ? "0 1px 2px rgba(16,18,20,.1)" : "none",
                  }}
                >
                  {opt.label}
                </Box>
              );
            })}
          </Box>
        </Box>
        {app.official && (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 2,
              p: "16px 18px",
              borderTop: `1px solid ${LINE}`,
              flexWrap: "wrap",
            }}
          >
            <Box>
              <Box sx={{ fontWeight: 600 }}>Official updates</Box>
              <Box sx={{ fontSize: 13.5, color: INK_2 }}>
                {pinned
                  ? `Pinned to v${installed.officialPinnedVersion}. Switch will not auto-update this app.`
                  : "Automatically receives new official releases while keeping your workspace setup."}
              </Box>
            </Box>
            <Box
              role="radiogroup"
              aria-label="Official updates"
              sx={{ display: "inline-flex", bgcolor: WASH, borderRadius: "9px", p: "3px", gap: "2px" }}
            >
              {(
                [
                  { key: false, label: "Auto-update" },
                  { key: true, label: `Pin v${installed.liveVersion ?? 1}` },
                ] as const
              ).map((opt) => {
                const active = pinned === opt.key;
                return (
                  <Box
                    key={String(opt.key)}
                    component="button"
                    type="button"
                    role="radio"
                    aria-checked={active}
                    disabled={busy || active}
                    onClick={() => void run(() => appsClient.setOfficialPin(app.slug, opt.key))}
                    sx={{
                      border: 0,
                      padding: "5px 12px",
                      borderRadius: "7px",
                      font: "inherit",
                      fontSize: 13.5,
                      fontWeight: 500,
                      cursor: active ? "default" : "pointer",
                      color: active ? INK : INK_2,
                      bgcolor: active ? "#fff" : "transparent",
                      boxShadow: active ? "0 1px 2px rgba(16,18,20,.1)" : "none",
                    }}
                  >
                    {opt.label}
                  </Box>
                );
              })}
            </Box>
          </Box>
        )}
      </Box>
    </Box>
  );
}

const SETUP_KINDS: Record<AppSetup["type"], string> = { agent: "Agent", choice: "Choice", text: "Text" };

/** What the app asks the workspace to fill in, filled in here once for every new room. */
export function SetupSection({
  app,
  onChanged,
  compact = false,
}: {
  app: AppEntry;
  onChanged: () => void;
  compact?: boolean;
}) {
  const [error, setError] = useState<string | null>(null);
  const [creatingSlot, setCreatingSlot] = useState<string | null>(null);
  const [createdAgentKey, setCreatedAgentKey] = useState<{ name: string; apiKey: string | null } | null>(null);
  const agents = useAgents();
  const names = (agents.data ?? []).map((agent) => agent.name).sort((a, b) => a.localeCompare(b));

  const fill = async (key: string, value: string) => {
    setError(null);
    try {
      await appsClient.fillSetup(app.slug, { [key]: value });
      onChanged();
    } catch (failure) {
      setError(describe(failure));
    }
  };

  const createRecommended = async (slot: AppSetup) => {
    setCreatingSlot(slot.key);
    setError(null);
    try {
      const created = await appsClient.createSetupAgent(app.slug, { setupKey: slot.key });
      setCreatedAgentKey({ name: created.agentName, apiKey: created.apiKey ?? null });
      await agents.refetch();
      onChanged();
    } catch (failure) {
      setError(describe(failure));
    }
    setCreatingSlot(null);
  };

  return (
    <Box
      sx={
        compact
          ? { maxWidth: 760 }
          : { mt: "44px", pt: "32px", borderTop: `1px solid ${LINE}`, maxWidth: 760 }
      }
    >
      {!compact && (
        <SectionTitle>
          Setup
          {app.needsSetup > 0 && <StateChip tone="need">{app.needsSetup} to fill</StateChip>}
        </SectionTitle>
      )}
      <Box component="p" sx={{ color: INK_2, maxWidth: "62ch", m: compact ? "0 0 16px" : "6px 0 18px" }}>
        What {app.name} needs to run. The app declares this list; you fill it in once for the workspace, and every new
        room starts with it.
      </Box>
      {app.needsSetup > 0 && (
        <Banner tone="draft" title={`${app.name} can't start new rooms yet`} maxWidth={760}>
          Fill in what's marked below. Rooms that already exist keep working.
        </Banner>
      )}
      {createdAgentKey && (
        <Alert severity="success" sx={{ mb: 2, overflowWrap: "anywhere" }} onClose={() => setCreatedAgentKey(null)}>
          Created and bound agent <strong>{createdAgentKey.name}</strong>.
          {createdAgentKey.apiKey && (
            <>
              {" "}
              Connect it with API key: <code>{createdAgentKey.apiKey}</code> (shown once).
            </>
          )}
        </Alert>
      )}
      {error && (
        <Alert severity="error" sx={{ mb: 2, overflowWrap: "anywhere" }}>
          {error}
        </Alert>
      )}
      {app.setup.length === 0 ? (
        <Box component="p" sx={{ color: INK_3, m: 0 }}>
          This app needs nothing set up.
        </Box>
      ) : (
        <Box sx={{ border: `1px solid ${LINE}`, borderRadius: "16px", bgcolor: "#fff" }}>
          {app.setup.map((slot) => (
            <Box
              key={slot.key}
              sx={{
                display: "grid",
                gridTemplateColumns: compact ? "1fr" : { xs: "1fr", md: "minmax(0, 1fr) minmax(0, 300px)" },
                gap: compact ? 1.5 : 3,
                padding: "18px",
                borderTop: `1px solid ${LINE}`,
                alignItems: "start",
                "&:first-of-type": { borderTop: 0 },
              }}
            >
              <Box>
                <Box sx={{ fontWeight: 600, display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
                  <span>{slot.label}</span>
                  {!slot.required && (
                    <Box component="span" sx={{ fontSize: 12, fontWeight: 500, color: INK_3 }}>
                      Optional
                    </Box>
                  )}
                  {slot.type === "agent" && slot.agentStatus && (
                    <StateChip tone={slot.agentStatus === "online" ? "live" : "draft"} small>
                      {slot.agentStatus === "online"
                        ? "Online"
                        : slot.agentStatus === "missing"
                          ? "Missing"
                          : "Offline"}
                    </StateChip>
                  )}
                </Box>
                <Box sx={{ fontSize: 13.5, color: INK_2, mt: "2px" }}>{slot.description}</Box>
                <Box
                  component="span"
                  sx={{
                    display: "inline-block",
                    mt: 1,
                    fontSize: 12,
                    color: INK_3,
                    border: `1px solid ${LINE}`,
                    borderRadius: 999,
                    padding: "1px 8px",
                  }}
                >
                  {SETUP_KINDS[slot.type]}
                </Box>
              </Box>
              <Box sx={{ display: "grid", gap: 1 }}>
                <SetupControl slot={slot} agents={names} onFill={(value) => void fill(slot.key, value)} />
                {slot.type === "agent" && !slot.value && app.app !== null && (
                  <AppButton
                    small
                    disabled={creatingSlot !== null}
                    onClick={() => void createRecommended(slot)}
                  >
                    {creatingSlot === slot.key ? "Creating agent…" : "Create recommended agent"}
                  </AppButton>
                )}
              </Box>
            </Box>
          ))}
        </Box>
      )}
    </Box>
  );
}

function SetupControl({
  slot,
  agents,
  onFill,
}: {
  slot: AppSetup;
  agents: string[];
  onFill: (value: string) => void;
}) {
  const [text, setText] = useState(slot.value);
  useEffect(() => setText(slot.value), [slot.value]);
  const empty = slot.required && slot.value === "";
  const emptySx = empty ? { borderColor: "#e9a987", bgcolor: "#fff8f4", color: "#a2431a" } : {};

  if (slot.type === "agent") {
    // An agent the workspace no longer has stays listed, so the choice is not silently lost.
    const options = slot.value && !agents.includes(slot.value) ? [slot.value, ...agents] : agents;
    return (
      <Box
        component="select"
        aria-label={slot.label}
        value={slot.value}
        onChange={(event) => onFill(event.target.value)}
        sx={{ ...FIELD_INPUT_SX, padding: "9px 12px", ...emptySx }}
      >
        <option value="">Choose an agent…</option>
        {options.map((name) => (
          <option key={name} value={name}>
            {name}
          </option>
        ))}
      </Box>
    );
  }
  if (slot.type === "choice")
    return (
      <Box sx={{ display: "flex", justifyContent: { xs: "flex-start", md: "flex-end" } }}>
        <Box
          role="radiogroup"
          aria-label={slot.label}
          sx={{ display: "inline-flex", bgcolor: WASH, borderRadius: "9px", padding: "3px", gap: "2px" }}
        >
          {slot.options.map((option) => (
            <Box
              key={option}
              component="button"
              type="button"
              role="radio"
              aria-checked={option === slot.value}
              onClick={() => onFill(option)}
              sx={{
                border: 0,
                padding: "5px 12px",
                borderRadius: "7px",
                font: "inherit",
                fontSize: 13.5,
                fontWeight: 500,
                cursor: "pointer",
                color: option === slot.value ? INK : INK_2,
                bgcolor: option === slot.value ? "#fff" : "transparent",
                boxShadow: option === slot.value ? "0 1px 2px rgba(16,18,20,.1)" : "none",
              }}
            >
              {option}
            </Box>
          ))}
        </Box>
      </Box>
    );
  return (
    <Box
      component="input"
      type="text"
      aria-label={slot.label}
      value={text}
      placeholder={slot.placeholder ?? ""}
      onChange={(event) => setText(event.target.value)}
      onBlur={() => {
        if (text !== slot.value) onFill(text);
      }}
      sx={{ ...FIELD_INPUT_SX, padding: "9px 12px", ...emptySx }}
    />
  );
}

/** A folding section of the Advanced tab. */
function Fold({ title, open, children }: { title: string; open?: boolean; children: ReactNode }) {
  return (
    <Box
      component="details"
      open={open}
      sx={{
        maxWidth: 620,
        border: `1px solid ${LINE}`,
        borderRadius: "16px",
        bgcolor: "#fff",
        "& + details": { mt: "12px" },
        "& > summary": { padding: "14px 18px", fontWeight: 500, cursor: "pointer" },
      }}
    >
      <summary>{title}</summary>
      <Box sx={{ padding: "0 18px 18px", display: "grid", gap: "14px" }}>{children}</Box>
    </Box>
  );
}

function ManifestText({ slug }: { slug: string }) {
  const [manifest, setManifest] = useState<AppManifest | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let dropped = false;
    appsClient
      .manifest(slug)
      .then((read) => {
        if (!dropped) setManifest(read);
      })
      .catch((failure: unknown) => {
        if (!dropped) setError(describe(failure));
      });
    return () => {
      dropped = true;
    };
  }, [slug]);
  if (error) return <Alert severity="error">Could not read the manifest: {error}</Alert>;
  if (!manifest) return <CircularProgress size={20} />;
  return (
    <Box
      component="pre"
      sx={{
        m: 0,
        padding: "14px",
        bgcolor: "#15181a",
        color: "#dfe6e4",
        borderRadius: "12px",
        fontSize: 12.5,
        overflow: "auto",
        maxHeight: 420,
      }}
    >
      {JSON.stringify(manifest, null, 2)}
    </Box>
  );
}

function AdvancedTab({ app, onChanged }: { app: AppEntry; onChanged: () => void }) {
  const admin = useAuth().capabilities.administersWorkspace;
  const navigate = useNavigate();
  const installed = app.app;
  const [editing, setEditing] = useState(false);
  const [rotating, setRotating] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [secret, setSecret] = useState<InstalledApp | null>(null);
  const [manifestKey, setManifestKey] = useState(0);
  const ownStore = installed?.store != null && !installed.store.kept;

  const written = (result: InstalledApp) => {
    if (result.secret !== null) setSecret(result);
    setManifestKey((key) => key + 1);
    onChanged();
  };

  return (
    <Box>
      <Box component="p" sx={{ color: INK_2, maxWidth: "62ch", m: "0 0 20px" }}>
        The details the people who build the app need.
      </Box>
      <Fold title="Identity and address" open>
        <Facts>
          <Fact label="App id">
            <Box component="span" className="mono" sx={{ fontSize: 13 }}>
              {app.slug}
            </Box>
          </Fact>
          <Fact label="Hosting">
            {!installed
              ? "Hosted by Switch, once a version is live"
              : installed.hosted
                ? "Hosted by Switch"
                : "Served by whoever built it"}
          </Fact>
          {installed && (
            <>
              <Fact label="Address">
                {installed.urls.length === 0
                  ? installed.hosted
                    ? "None: Switch has no address set to serve apps at"
                    : "None"
                  : installed.urls.map((url) => {
                      const href = safeHttpUrl(url);
                      return (
                        <Box key={url} className="mono" sx={{ fontSize: 13 }}>
                          {href ? (
                            <Link href={href} target="_blank" rel="noreferrer">
                              {url}
                            </Link>
                          ) : (
                            url
                          )}
                        </Box>
                      );
                    })}
              </Fact>
              <Fact label="Room kinds">
                <Box component="span" className="mono" sx={{ fontSize: 13 }}>
                  {installed.roomKinds.join(", ") || "None"}
                </Box>
              </Fact>
              <Fact label="What people start from it">
                {installed.actions.length === 0 ? "Nothing" : installed.actions.map((action) => action.title).join(", ")}
              </Fact>
              <Fact label="Items">
                {installed.store
                  ? `${installed.store.kept || installed.store.baseUrl === null ? "Kept by Switch" : installed.store.baseUrl} · ${installed.store.itemTypes.map((type) => type.name).join(", ")}`
                  : "None"}
              </Fact>
            </>
          )}
        </Facts>
      </Fold>
      {ownStore && admin && (
        <Fold title="Secret">
          <Box component="p" sx={{ color: INK_3, m: 0 }}>
            The app's store uses this to talk to Switch. Making a new one stops the old one at once.
          </Box>
          <Box>
            <AppButton small onClick={() => setRotating(true)}>
              Make a new secret
            </AppButton>
          </Box>
        </Fold>
      )}
      {installed && app.canManage && (
        <Fold title="Manifest (JSON)">
          <ManifestText key={manifestKey} slug={app.slug} />
          {admin && (
            <Box>
              <AppButton small onClick={() => setEditing(true)}>
                Edit the manifest
              </AppButton>
            </Box>
          )}
        </Fold>
      )}
      {(installed ? admin : app.canManage) && (
        <Box
          sx={{
            maxWidth: 620,
            mt: "34px",
            padding: "18px",
            border: "1px solid #e7b9b5",
            borderRadius: "16px",
            display: "flex",
            gap: 2,
            alignItems: "center",
            flexWrap: "wrap",
          }}
        >
          <Box sx={{ flex: 1, minWidth: 220 }}>
            <Box component="b" sx={{ fontWeight: 600 }}>
              {app.official ? `Hide ${app.name}` : `Remove ${app.name}`}
            </Box>
            <Box component="p" sx={{ m: "2px 0 0", fontSize: 13.5, color: INK_2 }}>
              {app.official
                ? "Hides this official app from the workspace. You can restore it any time from the Apps page."
                : installed
                  ? "Its rooms stay, but nobody can start new ones and its pages stop opening."
                  : "Every version uploaded for it is deleted."}
            </Box>
          </Box>
          <AppButton tone="danger" onClick={() => setRemoving(true)}>
            {app.official ? "Hide app" : "Remove app"}
          </AppButton>
        </Box>
      )}
      {editing && installed && (
        <EditDialog
          app={installed}
          onClose={() => setEditing(false)}
          onDone={(result) => {
            setEditing(false);
            written(result);
          }}
        />
      )}
      {secret && <SecretDialog installed={secret} onClose={() => setSecret(null)} />}
      <ConfirmDialog
        open={rotating}
        title={`A new secret for ${app.name}?`}
        description="Its store stops working with the old secret at once: put the new one in its configuration straight away."
        confirmLabel="Make a new secret"
        tone="destructive"
        onConfirm={async () => {
          const result = await appsClient.rotateSecret(app.slug);
          setRotating(false);
          written(result);
        }}
        onClose={() => setRotating(false)}
      />
      <ConfirmDialog
        open={removing}
        title={app.official ? `Hide ${app.name}?` : `Remove ${app.name}?`}
        description={
          app.official
            ? "This official app will be hidden from everyone in this workspace. Existing rooms stay, and a workspace admin can restore it at any time from the Apps page."
            : installed
              ? "Every item its store keeps in a room is taken out of the room. The rooms stay, but nobody can start new ones through it, and signing in no longer lands on its addresses." +
                (installed.hosted ? " Switch stops serving it, and every version uploaded for it is deleted." : "")
              : "Every version uploaded for it is deleted, and its preview addresses stop working. It cannot be brought back."
        }
        confirmLabel={app.official ? "Hide" : "Remove"}
        tone="destructive"
        onConfirm={async () => {
          if (app.official) await appsClient.hideOfficial(app.slug);
          else await appsClient.remove(app.slug);
          setRemoving(false);
          navigate("/apps");
        }}
        onClose={() => setRemoving(false)}
      />
    </Box>
  );
}
