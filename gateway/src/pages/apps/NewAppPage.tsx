import { Alert, Box } from "@mui/material";
import { ExternalLink, Link2, Upload } from "lucide-react";
import { type ChangeEvent, type ReactNode, useEffect, useState } from "react";
import { Link as RouterLink, useNavigate } from "react-router";
import type { InstalledApp, AppVersion } from "@switch-console/switch-client/contracts/apps";
import { useAuth } from "../../data/AuthContext";
import { appsClient } from "../../data/clients";
import { formatBytes } from "../resources/templateFormat";
import { TILES, Tile } from "./AppArt";
import { CoverField, Crumb, Swatches } from "./AppPage";
import { CARD_SX } from "./AppsPage";
import { SecretDialog, describe, parseManifest } from "./appDialogs";
import {
  AppButton,
  FIELD_HINT_SX,
  FIELD_INPUT_SX,
  FIELD_LABEL_SX,
  INK,
  INK_2,
  INK_3,
  LINE,
  LINE_2,
  PageTitle,
  SectionTitle,
  StateChip,
  WASH,
} from "./appLook";
import type { TileColor } from "./appModel";

type How = "upload" | "self";

const HOW: Record<How, { icon: ReactNode; color: TileColor; title: string; text: string }> = {
  upload: {
    icon: <Upload size={22} />,
    color: "green",
    title: "Upload a build",
    text: "You already have the web app as a zip. Switch hosts it.",
  },
  self: {
    icon: <Link2 size={22} />,
    color: "blue",
    title: "Connect one I host",
    text: "You run the app yourself. Give Switch its manifest, which names its address.",
  },
};

const STEPS: Record<How, string[]> = {
  upload: ["How to start", "Name and look", "Try the draft", "Make it live"],
  self: ["How to start", "Connect it"],
};

/** The picture a file gives, as an address the page can show; null for no file. */
function usePreview(file: File | null): string | null {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    if (!file) {
      setUrl(null);
      return;
    }
    const made = URL.createObjectURL(file);
    setUrl(made);
    return () => URL.revokeObjectURL(made);
  }, [file]);
  return url;
}

/**
 * A new app, in steps. Uploaded as a build: anyone starts one, names it and
 * gives it a look, and it stays a draft only they and the workspace's admins
 * see until an admin makes it live. Hosted by whoever built it: an admin
 * gives its manifest, and it is live at once.
 */
export default function NewAppPage() {
  const auth = useAuth();
  const admin = auth.capabilities.administersWorkspace;
  const workspace = auth.session?.tenant?.name ?? "the workspace";
  const navigate = useNavigate();
  const [step, setStep] = useState(1);
  const [how, setHow] = useState<How>("upload");
  const [name, setName] = useState("");
  const [color, setColor] = useState<TileColor>("lilac");
  const [cover, setCover] = useState<File | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [note, setNote] = useState("");
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [draft, setDraft] = useState<{ version: AppVersion; name: string } | null>(null);
  const [live, setLive] = useState(false);
  const [installed, setInstalled] = useState<InstalledApp | null>(null);
  const coverUrl = usePreview(cover);
  const shownName = draft?.name ?? (name.trim() || "Untitled app");

  const run = async (work: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await work();
    } catch (failure) {
      setError(describe(failure));
    }
    setBusy(false);
  };

  const createDraft = () =>
    run(async () => {
      if (!file) return;
      const version = await appsClient.publishPackage(file, note.trim() || undefined);
      // The package is kept from here on: what follows only dresses it, so a failure there still moves on.
      let named = name.trim();
      try {
        const made = (await appsClient.drafts()).find((entry) => entry.slug === version.slug);
        named = named || made?.name || version.slug;
        await appsClient.changeDetails(version.slug, {
          name: named,
          description: made?.description ?? null,
          color,
        });
        if (cover) await appsClient.setCover(version.slug, cover);
      } catch (failure) {
        setError(`The draft is created, but its name and look were not saved: ${describe(failure)}`);
      }
      setDraft({ version, name: named || version.slug });
      setStep(3);
    });

  const connect = () => {
    const manifest = parseManifest(text);
    if (typeof manifest === "string") {
      setError(manifest);
      return;
    }
    void run(async () => {
      const made = await appsClient.install(manifest);
      if (made.secret !== null) setInstalled(made);
      else navigate(`/apps/${made.app.slug}`);
    });
  };

  const makeLive = () =>
    run(async () => {
      if (!draft) return;
      const made = await appsClient.makeLive(draft.version.slug, draft.version.version);
      setLive(true);
      if (made.secret !== null) setInstalled(made);
    });

  const readFile = async (event: ChangeEvent<HTMLInputElement>) => {
    const chosen = event.target.files?.[0];
    if (chosen) setText(await chosen.text());
  };

  const tile = (state?: ReactNode) => (
    <Tile color={color} image={coverUrl} glyph={64} sx={{ aspectRatio: "16 / 10", borderRadius: 0 }}>
      {state}
    </Tile>
  );
  const card = (caption: string | null, state?: ReactNode) => (
    <Box sx={CARD_SX}>
      {tile(state)}
      <Box sx={{ padding: "16px 18px 18px", display: "flex", flexDirection: "column", gap: "4px" }}>
        <Box component="h3" sx={{ m: 0, fontSize: 16.5, fontWeight: 600, overflowWrap: "anywhere" }}>
          {shownName}
        </Box>
        {caption && (
          <Box component="p" sx={{ m: 0, fontSize: 13.5, color: INK_2 }}>
            {caption}
          </Box>
        )}
      </Box>
    </Box>
  );

  if (live && draft)
    return (
      <Box sx={{ maxWidth: 560, textAlign: "center", m: "30px auto 0" }}>
        <Box sx={{ width: 280, m: "0 auto 22px" }}>{card(null, <StateChip tone="live" onArt>Live</StateChip>)}</Box>
        <SectionTitle sx={{ justifyContent: "center" }}>{shownName} is live</SectionTitle>
        <Box component="p" sx={{ color: INK_2, m: "10px auto 22px" }}>
          Everyone in {workspace} can now open it from Apps.
        </Box>
        <Box sx={{ display: "flex", gap: "10px", justifyContent: "center" }}>
          <AppButton component={RouterLink} to="/apps">
            Back to Apps
          </AppButton>
          <AppButton component={RouterLink} to={`/apps/${draft.version.slug}`} tone="primary">
            Open its page
          </AppButton>
        </Box>
        {installed && <SecretDialog installed={installed} onClose={() => setInstalled(null)} />}
      </Box>
    );

  const steps = STEPS[how];
  let body: ReactNode;
  let foot: ReactNode;
  if (step === 1) {
    body = (
      <>
        <SectionTitle>How do you want to start?</SectionTitle>
        <Box component="p" sx={{ color: INK_2, maxWidth: "62ch", m: "10px 0 22px" }}>
          A build you upload stays a draft, visible to nobody else, until it is made live. An app you host yourself is
          live as soon as it is connected.
        </Box>
        <Box role="radiogroup" aria-label="How the app starts" sx={{ display: "grid", gap: "14px", maxWidth: 620 }}>
          {(Object.keys(HOW) as How[]).map((key) => {
            const choice = HOW[key];
            const on = how === key;
            return (
              <Box
                key={key}
                component="button"
                type="button"
                role="radio"
                aria-checked={on}
                onClick={() => {
                  setHow(key);
                  setError(null);
                }}
                sx={{
                  display: "flex",
                  gap: 2,
                  alignItems: "flex-start",
                  textAlign: "left",
                  padding: "18px",
                  border: "1.5px solid",
                  borderColor: on ? INK : LINE,
                  borderRadius: "16px",
                  bgcolor: "#fff",
                  width: "100%",
                  font: "inherit",
                  color: INK,
                  cursor: "pointer",
                  "&:hover": { borderColor: on ? INK : LINE_2 },
                }}
              >
                <Box
                  sx={{
                    width: 44,
                    height: 44,
                    borderRadius: "12px",
                    bgcolor: TILES[choice.color].background,
                    color: TILES[choice.color].ink,
                    display: "grid",
                    placeItems: "center",
                    flex: "none",
                  }}
                >
                  {choice.icon}
                </Box>
                <span>
                  <Box component="b" sx={{ display: "block", fontWeight: 600 }}>
                    {choice.title}
                  </Box>
                  <Box component="span" sx={{ fontSize: 14, color: INK_2 }}>
                    {choice.text}
                  </Box>
                </span>
              </Box>
            );
          })}
        </Box>
      </>
    );
    foot = (
      <AppButton tone="primary" onClick={() => setStep(2)}>
        Continue
      </AppButton>
    );
  } else if (step === 2 && how === "upload") {
    body = (
      <>
        <SectionTitle>Name and look</SectionTitle>
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: { xs: "1fr", lg: "minmax(0, 1fr) 280px" },
            gap: "40px",
            alignItems: "start",
            mt: "22px",
          }}
        >
          <Box sx={{ maxWidth: 620, display: "grid", gap: "20px" }}>
            <Box>
              <Box component="label" htmlFor="new-app-name" sx={FIELD_LABEL_SX}>
                Name
              </Box>
              <Box
                component="input"
                id="new-app-name"
                type="text"
                value={name}
                disabled={busy}
                placeholder="Release notes"
                onChange={(event) => setName(event.target.value)}
                sx={FIELD_INPUT_SX}
              />
              <Box sx={FIELD_HINT_SX}>Left empty, the app takes the name its build gives it.</Box>
            </Box>
            <Box>
              <Box component="span" sx={FIELD_LABEL_SX}>
                Tile colour
              </Box>
              <Swatches value={color} disabled={busy} onChange={setColor} />
            </Box>
            <CoverField
              thumb={<Tile color={color} image={coverUrl} glyph={44} sx={{ aspectRatio: "16 / 10", borderRadius: "12px" }} />}
              has={cover !== null}
              busy={busy}
              onPick={setCover}
              onRemove={() => setCover(null)}
            />
            <Box>
              <Box component="span" sx={FIELD_LABEL_SX}>
                Build
              </Box>
              <Box sx={{ display: "flex", gap: "12px", alignItems: "center", flexWrap: "wrap" }}>
                <AppButton component="label" icon={<Upload />} disabled={busy}>
                  {file ? "Choose another file" : "Choose a file"}
                  <input
                    hidden
                    type="file"
                    accept=".zip,application/zip"
                    onChange={(event) => {
                      setFile(event.target.files?.[0] ?? null);
                      event.target.value = "";
                    }}
                  />
                </AppButton>
                {file && (
                  <Box sx={{ fontSize: 14, overflowWrap: "anywhere" }}>
                    {file.name}{" "}
                    <Box component="span" sx={{ color: INK_3 }}>
                      · {formatBytes(file.size)}
                    </Box>
                  </Box>
                )}
              </Box>
              <Box sx={FIELD_HINT_SX}>
                A zip of the web app and its manifest: <code>app.json</code> at the top, saying{" "}
                <code>{'"screens": {"hosted": true}'}</code>, and the built app under <code>ui/</code>.
              </Box>
            </Box>
            <Box>
              <Box component="label" htmlFor="new-app-note" sx={FIELD_LABEL_SX}>
                Note (optional)
              </Box>
              <Box
                component="input"
                id="new-app-note"
                type="text"
                value={note}
                disabled={busy}
                onChange={(event) => setNote(event.target.value)}
                sx={FIELD_INPUT_SX}
              />
              <Box sx={FIELD_HINT_SX}>What this version is, shown in the list of versions.</Box>
            </Box>
          </Box>
          {card("How it will look on the Apps page")}
        </Box>
      </>
    );
    foot = (
      <>
        <AppButton disabled={busy} onClick={() => setStep(1)}>
          Back
        </AppButton>
        <AppButton tone="primary" disabled={busy || !file} onClick={() => void createDraft()}>
          {busy ? "Uploading…" : "Create draft"}
        </AppButton>
      </>
    );
  } else if (step === 2) {
    body = (
      <>
        <SectionTitle>Connect it</SectionTitle>
        {admin ? (
          <Box sx={{ maxWidth: 720, mt: "10px" }}>
            <Box component="p" sx={{ color: INK_2, m: "0 0 18px" }}>
              Paste the app's manifest (its <code>app.json</code>), or read it from a file. It is live for everyone
              in {workspace} as soon as it is connected. An app with a store gets a secret to share with it, shown
              once.
            </Box>
            <AppButton component="label" small icon={<Upload />} sx={{ mb: "10px" }}>
              Read from a file
              <input hidden type="file" accept="application/json,.json" onChange={(event) => void readFile(event)} />
            </AppButton>
            <Box
              component="textarea"
              aria-label="Manifest"
              value={text}
              spellCheck={false}
              onChange={(event) => setText(event.target.value)}
              sx={{ ...FIELD_INPUT_SX, display: "block", minHeight: 280, fontFamily: "monospace", fontSize: 13 }}
            />
          </Box>
        ) : (
          <Alert severity="info" sx={{ mt: 2, maxWidth: 720 }}>
            An app you host yourself has no draft: it is live for everyone as soon as it is connected, so only a
            workspace admin can connect one. Ask an admin, or upload a build instead.
          </Alert>
        )}
      </>
    );
    foot = (
      <>
        <AppButton disabled={busy} onClick={() => setStep(1)}>
          Back
        </AppButton>
        {admin && (
          <AppButton tone="primary" disabled={busy || text.trim() === ""} onClick={connect}>
            {busy ? "Connecting…" : "Connect app"}
          </AppButton>
        )}
      </>
    );
  } else if (step === 3 && draft) {
    const address = draft.version.previewUrl;
    body = (
      <>
        <SectionTitle>Your draft is ready</SectionTitle>
        <Box component="p" sx={{ color: INK_2, maxWidth: "62ch", m: "10px 0 22px" }}>
          Open it at its own address and check it works.
        </Box>
        <Box sx={{ border: `1px solid ${LINE_2}`, borderRadius: "14px", overflow: "hidden", bgcolor: "#fff", maxWidth: 720 }}>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1,
              padding: "9px 12px",
              bgcolor: WASH,
              borderBottom: `1px solid ${LINE}`,
              fontSize: 13,
              color: INK_2,
              "& i": { width: 9, height: 9, borderRadius: "50%", bgcolor: LINE_2, flex: "none" },
            }}
          >
            <i />
            <i />
            <i />
            <Box
              className="mono"
              sx={{
                flex: 1,
                bgcolor: "#fff",
                borderRadius: "7px",
                padding: "3px 10px",
                ml: "6px",
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              }}
            >
              {address ? address.split("?")[0] : "No address: Switch has none set to serve apps at"}
            </Box>
          </Box>
          <Box
            sx={{
              height: 220,
              bgcolor: TILES[color].background,
              color: TILES[color].ink,
              display: "grid",
              placeItems: "center",
              alignContent: "center",
              gap: "14px",
              fontWeight: 500,
            }}
          >
            {shownName} · draft {draft.version.version}
            {address && (
              <AppButton component="a" href={address} target="_blank" rel="noreferrer" icon={<ExternalLink />}>
                Open the draft
              </AppButton>
            )}
          </Box>
        </Box>
        <Box
          component="ul"
          sx={{
            listStyle: "none",
            p: 0,
            m: "18px 0 0",
            display: "grid",
            gap: 1,
            fontSize: 14.5,
            color: INK_2,
            "& li::before": { content: '"✓"', color: "#1f8a4c", fontWeight: 700, mr: "10px" },
          }}
        >
          <li>Only you and the workspace's admins can open this address</li>
          <li>It doesn't show on anyone else's Apps page</li>
          <li>You can upload as many drafts as you like</li>
        </Box>
      </>
    );
    foot = (
      <>
        <AppButton tone="primary" onClick={() => setStep(4)}>
          Continue
        </AppButton>
        <AppButton component={RouterLink} to={`/apps/${draft.version.slug}`} tone="ghost">
          Keep as draft
        </AppButton>
      </>
    );
  } else if (draft) {
    body = (
      <>
        <SectionTitle>Make it live for everyone in {workspace}?</SectionTitle>
        <Box component="p" sx={{ color: INK_2, maxWidth: "62ch", m: "10px 0 22px" }}>
          It appears on everyone's Apps page and they can start rooms in it. You can go back to an earlier version, or
          remove the app, at any time.
        </Box>
        <Box sx={{ width: 260 }}>{card("How it will look on the Apps page")}</Box>
      </>
    );
    foot = (
      <>
        <AppButton disabled={busy} onClick={() => setStep(3)}>
          Back
        </AppButton>
        <AppButton tone="primary" disabled={busy} onClick={() => void makeLive()}>
          {busy ? "Making it live…" : "Make live"}
        </AppButton>
        <AppButton component={RouterLink} to={`/apps/${draft.version.slug}`} tone="ghost">
          Keep as draft
        </AppButton>
      </>
    );
  }

  return (
    <Box>
      <Crumb />
      <Box sx={{ mb: "30px" }}>
        <Box sx={{ display: "flex", alignItems: "center", gap: 1.5, flexWrap: "wrap" }}>
          <PageTitle>New app</PageTitle>
          {auth.capabilities.appsBeta && <StateChip tone="beta">Beta</StateChip>}
        </Box>
        {auth.capabilities.appsBeta && (
          <Box component="p" sx={{ color: INK_2, m: "8px 0 0", fontSize: 14 }}>
            Apps built during Beta are private to your workspace—anonymous public access is disabled.
          </Box>
        )}
      </Box>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", md: "220px minmax(0, 1fr)" },
          gap: { xs: 3, md: "56px" },
          maxWidth: 1100, fontSize: 15, lineHeight: 1.45,
        }}
      >
        <Box component="ol" sx={{ listStyle: "none", m: "6px 0 0", p: 0 }}>
          {steps.map((label, index) => {
            const at = index + 1;
            const state = at === step ? "on" : at < step ? "done" : "todo";
            return (
              <Box
                component="li"
                key={label}
                aria-current={state === "on" ? "step" : undefined}
                sx={{
                  display: "flex",
                  gap: "12px",
                  alignItems: "center",
                  padding: "9px 0",
                  fontWeight: 500,
                  color: state === "on" ? INK : state === "done" ? INK_2 : INK_3,
                }}
              >
                <Box
                  aria-hidden
                  sx={{
                    width: 26,
                    height: 26,
                    borderRadius: "50%",
                    border: "1.5px solid",
                    display: "grid",
                    placeItems: "center",
                    fontSize: 13,
                    flex: "none",
                    borderColor: state === "on" ? INK : state === "done" ? "transparent" : LINE_2,
                    bgcolor: state === "on" ? INK : state === "done" ? "#dff3e3" : "transparent",
                    color: state === "on" ? "#fff" : state === "done" ? "#1f8a4c" : "inherit",
                  }}
                >
                  {state === "done" ? "✓" : at}
                </Box>
                {label}
              </Box>
            );
          })}
        </Box>
        <Box sx={{ minWidth: 0 }}>
          {body}
          {error && (
            <Alert severity="error" sx={{ mt: 2, maxWidth: 720, overflowWrap: "anywhere" }}>
              {error}
            </Alert>
          )}
          <Box sx={{ display: "flex", gap: "10px", mt: "30px", flexWrap: "wrap" }}>{foot}</Box>
        </Box>
      </Box>
      {installed && (
        <SecretDialog
          installed={installed}
          onClose={() => {
            const { slug } = installed.app;
            setInstalled(null);
            navigate(`/apps/${slug}`);
          }}
        />
      )}
    </Box>
  );
}
