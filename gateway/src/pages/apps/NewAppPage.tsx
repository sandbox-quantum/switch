import { Alert, Box, Button, Stack, TextField, Typography } from "@mui/material";
import { ChevronLeft } from "lucide-react";
import { type ChangeEvent, useState } from "react";
import { Link as RouterLink, useNavigate } from "react-router";
import type { InstalledPlugin } from "@switch-console/switch-client/contracts/plugins";
import { useAuth } from "../../data/AuthContext";
import { pluginsClient } from "../../data/clients";
import { PackageFields } from "./AppVersions";
import { HostChoice, SecretDialog, describe, parseManifest } from "./appDialogs";

/**
 * A new app, after saying where it runs. Hosted by Switch: anyone uploads its
 * package, which stays a draft only they and the workspace's admins see until
 * an admin makes it live. Hosted by whoever built it: an admin gives its
 * manifest, and it is live at once.
 */
export default function NewAppPage() {
  const admin = useAuth().capabilities.administersWorkspace;
  const navigate = useNavigate();
  const [host, setHost] = useState<"switch" | "self">("switch");
  const [file, setFile] = useState<File | null>(null);
  const [note, setNote] = useState("");
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [installed, setInstalled] = useState<InstalledPlugin | null>(null);

  const readFile = async (event: ChangeEvent<HTMLInputElement>) => {
    const chosen = event.target.files?.[0];
    if (chosen) setText(await chosen.text());
  };

  const choose = (next: "switch" | "self") => {
    if (busy) return;
    setHost(next);
    setError(null);
  };

  const create = async () => {
    let work: () => Promise<void>;
    if (host === "switch") {
      if (!file) return;
      work = async () => {
        const version = await pluginsClient.publishPackage(file, note.trim() || undefined);
        navigate(`/apps/${version.slug}/versions`);
      };
    } else {
      const manifest = parseManifest(text);
      if (typeof manifest === "string") {
        setError(manifest);
        return;
      }
      work = async () => {
        const made = await pluginsClient.install(manifest);
        if (made.secret !== null) setInstalled(made);
        else navigate(`/apps/${made.plugin.slug}`);
      };
    }
    setBusy(true);
    setError(null);
    try {
      await work();
    } catch (failure) {
      setError(describe(failure));
    }
    setBusy(false);
  };

  const ready = host === "switch" ? file !== null : admin && text.trim() !== "";

  return (
    <Box sx={{ maxWidth: 860 }}>
      <Button
        component={RouterLink}
        to="/apps"
        size="small"
        startIcon={<ChevronLeft size={16} />}
        sx={{ mb: 2, color: "text.secondary" }}
      >
        Apps
      </Button>
      <Typography variant="h5" sx={{ mb: 1 }}>
        New app
      </Typography>
      <Typography sx={{ color: "text.secondary", mb: 3 }}>How do you want to start?</Typography>
      <Stack
        role="radiogroup"
        aria-label="How the app starts"
        direction={{ xs: "column", sm: "row" }}
        spacing={2}
        sx={{ mb: 3 }}
      >
        <HostChoice selected={host === "switch"} title="Upload a build" onSelect={() => choose("switch")}>
          You have the web app as a package. Switch hosts it at an address of its own.
        </HostChoice>
        <HostChoice selected={host === "self"} title="Connect one I host" onSelect={() => choose("self")}>
          The app runs on your own server. Switch only needs its manifest, which names its address.
        </HostChoice>
      </Stack>
      {host === "switch" && (
        <>
          <PackageFields file={file} note={note} disabled={busy} onFile={setFile} onNote={setNote} />
          <Typography variant="body2" sx={{ color: "text.secondary", mt: 2 }}>
            The package is kept as a draft, version 1 of a new app: only you and the workspace's admins see it, and
            you can try it at its own address.{" "}
            {admin ? "You make it live when it is ready." : "A workspace admin makes it live for everyone."}
          </Typography>
        </>
      )}
      {host === "self" && !admin && (
        <Alert severity="info">
          An app you host yourself has no draft: it is live for everyone as soon as it is connected, so only a
          workspace admin can connect one. Ask an admin, or upload a build instead.
        </Alert>
      )}
      {host === "self" && admin && (
        <>
          <Typography variant="body2" sx={{ color: "text.secondary", mb: 2 }}>
            Paste the app's manifest (its <code>plugin.json</code>), or read it from a file. It is live for everyone
            in the workspace as soon as it is connected. An app with a store gets a secret to share with it, shown
            once.
          </Typography>
          <Button component="label" size="small" sx={{ mb: 1 }}>
            Read from a file
            <input hidden type="file" accept="application/json,.json" onChange={(event) => void readFile(event)} />
          </Button>
          <TextField
            label="Manifest"
            value={text}
            onChange={(event) => setText(event.target.value)}
            multiline
            minRows={12}
            maxRows={24}
            fullWidth
            slotProps={{ htmlInput: { style: { fontFamily: "monospace", fontSize: 13 }, spellCheck: false } }}
          />
        </>
      )}
      {error && (
        <Alert severity="error" sx={{ mt: 2, overflowWrap: "anywhere" }}>
          {error}
        </Alert>
      )}
      <Stack direction="row" spacing={1} sx={{ mt: 3 }}>
        <Button variant="contained" onClick={() => void create()} disabled={busy || !ready}>
          {host === "switch" ? (busy ? "Uploading…" : "Create draft") : busy ? "Connecting…" : "Connect app"}
        </Button>
        <Button component={RouterLink} to="/apps" disabled={busy}>
          Cancel
        </Button>
      </Stack>
      {installed && (
        <SecretDialog
          installed={installed}
          onClose={() => {
            const { slug } = installed.plugin;
            setInstalled(null);
            navigate(`/apps/${slug}`);
          }}
        />
      )}
    </Box>
  );
}
