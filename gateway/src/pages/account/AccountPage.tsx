import { Lock, LogOut } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  FormControl,
  InputLabel,
  OutlinedInput,
  Stack,
  Typography,
} from "@mui/material";
import { type ReactNode, useEffect, useId, useState } from "react";
import EditableField from "../../components/EditableField";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import { useAuth } from "../../data/AuthContext";
import type { Me } from "@switch-console/switch-client/contracts/account";
import { fetchAuthConfig } from "../../data/signIn";
import { accountClient } from "../../data/clients";
import ChangePasswordDialog from "../../layout/ChangePasswordDialog";
import { tokenVar } from "../../theme/tokens";
import DeleteAccountDialog from "./DeleteAccountDialog";
import YourOrganizations from "./YourOrganizations";

// What `PATCH /auth/me` accepts.
const NAME_MAX = 255;
// How wide the two fields are, as the design has them.
const FIELD_WIDTH = 360;

/** Your account: the signed-in person, not the workspace, and the same for
 * every role. The display name is edited in place and the email only shown,
 * since it is how the person signs in; under them, one card per thing to do
 * with the account. */
export default function AccountPage() {
  const [me, setMe] = useState<Me | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    let current = true;
    accountClient.me()
      .then((read) => current && setMe(read))
      .catch((err) => current && setLoadError(err instanceof Error ? err.message : String(err)));
    return () => {
      current = false;
    };
  }, []);

  return (
    <Box>
      <Typography variant="h5" sx={{ mb: 1 }}>
        Your account
      </Typography>
      <Typography variant="body2" sx={{ color: "text.secondary", mb: 3 }}>
        About you, not this workspace — the same in every workspace you're in.
      </Typography>
      {loadError ? (
        <Alert severity="error">Couldn't load your account: {loadError}</Alert>
      ) : me === null ? (
        <CircularProgress size={24} />
      ) : (
        <AccountSections me={me} onRenamed={setMe} />
      )}
    </Box>
  );
}

function AccountSections({ me, onRenamed }: { me: Me; onRenamed: (me: Me) => void }) {
  const { logout, recheck } = useAuth();
  const [passwordOpen, setPasswordOpen] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState<"delete" | "reset" | null>(null);
  const [accountDeletionEnabled, setAccountDeletionEnabled] = useState(false);
  const [testServer, setTestServer] = useState(false);
  const [configError, setConfigError] = useState<string | null>(null);
  useEffect(() => {
    let current = true;
    fetchAuthConfig().then(
      (config) => {
        if (!current) return;
        setConfigError(null);
        setAccountDeletionEnabled(config?.account_deletion_enabled === true);
        setTestServer(config?.test_account_reset_enabled === true);
      },
      (err) => {
        if (!current) return;
        setAccountDeletionEnabled(false);
        setTestServer(false);
        setConfigError(err instanceof Error ? err.message : String(err));
      },
    );
    return () => {
      current = false;
    };
  }, []);
  const [notice, setNotice] = useState<string | null>(null);
  // A sign-out that fails says so here, and this browser stays signed in.
  const [signingOut, setSigningOut] = useState(false);
  const [signOutError, setSignOutError] = useState<string | null>(null);

  // The session is read again for everywhere else the name shows.
  const rename = async (draft: string) => {
    const renamed = await accountClient.changeMyName(draft);
    onRenamed(renamed);
    await recheck();
    setNotice(`Display name changed to ${renamed.name}.`);
  };

  // A sign-out that works leaves the page, so only a failure comes back here.
  const signOut = async () => {
    setSigningOut(true);
    setSignOutError(null);
    try {
      await logout();
    } catch (err) {
      setSignOutError(`Couldn't sign out: ${err instanceof Error ? err.message : String(err)}`);
      setSigningOut(false);
    }
  };

  return (
    <>
      <Stack spacing={2.5}>
        <EditableField
          label="Display name"
          value={me.name}
          canEdit
          readOnlyHelper=""
          editLabel="Change display name"
          maxLength={NAME_MAX}
          width={FIELD_WIDTH}
          onSave={rename}
        />
        <ReadOnlyField label="Email" value={me.email} />
      </Stack>

      <Stack spacing={2} sx={{ mt: 4 }}>
        <YourOrganizations />
        {/* An account made through single sign-on has no password here. */}
        {me.has_password && (
          <AccountCard
            title="Password"
            description="Change the password you sign in with. Other devices are signed out."
            error={null}
          >
            <Button
              variant="outlined"
              startIcon={<Lock size="1em" />}
              onClick={() => setPasswordOpen(true)}
            >
              Change password
            </Button>
          </AccountCard>
        )}
        <AccountCard
          title="Sign out"
          description="Ends this browser session. Your agents keep running."
          error={signOutError}
        >
          <Button
            variant="outlined"
            startIcon={<LogOut size="1em" />}
            onClick={() => void signOut()}
            loading={signingOut}
          >
            Sign out
          </Button>
        </AccountCard>
        {configError && (
          <Alert severity="warning">
            Couldn&apos;t load account options ({configError}); some actions may be hidden.
          </Alert>
        )}
        {accountDeletionEnabled && (
          <AccountCard
            title="Delete account"
            description="Removes you from every workspace you're in, and deletes the agents you own and the connector accounts you connected."
            error={null}
          >
            <Button variant="outlined" color="error" onClick={() => setDeleteOpen("delete")}>
              Delete account
            </Button>
          </AccountCard>
        )}
        {testServer && (
          <AccountCard
            title="Reset test account"
            description="For testing only: wipes this account and everything it owns, so signing in again starts as someone new."
            error={null}
          >
            <Button variant="outlined" color="error" onClick={() => setDeleteOpen("reset")}>
              Reset test account
            </Button>
          </AccountCard>
        )}
      </Stack>

      <ChangePasswordDialog open={passwordOpen} onClose={() => setPasswordOpen(false)} />
      <DeleteAccountDialog
        open={deleteOpen !== null}
        email={me.email}
        mode={deleteOpen ?? "delete"}
        onClose={() => setDeleteOpen(null)}
      />
      <SuccessSnackbar message={notice} onClose={() => setNotice(null)} />
    </>
  );
}

/** A value nobody can change here, drawn as the design system draws one:
 * the cream fill, the border kept, no shadow, still selectable. The email is
 * how the person signs in, so it needs no caption saying so. */
function ReadOnlyField({ label, value }: { label: string; value: string }) {
  const id = useId();
  return (
    <FormControl sx={{ maxWidth: FIELD_WIDTH }} fullWidth>
      <InputLabel htmlFor={id}>{label}</InputLabel>
      <OutlinedInput
        id={id}
        value={value}
        readOnly
        size="small"
        sx={{
          backgroundColor: tokenVar("field-readonly"),
          boxShadow: "none",
          "&:hover .MuiOutlinedInput-notchedOutline": { borderColor: tokenVar("field-border") },
        }}
      />
    </FormControl>
  );
}

/** One thing to do with the account: what it is on the left, its buttons on
 * the right, and under them why the last attempt failed, if it did. */
function AccountCard({
  title,
  description,
  error,
  children,
}: {
  title: string;
  description: string;
  error: string | null;
  children: ReactNode;
}) {
  return (
    <Box
      component="section"
      aria-label={title}
      sx={{
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: 2,
        p: 2,
        border: `1px solid ${tokenVar("border")}`,
        borderRadius: "16px",
        backgroundColor: tokenVar("widget"),
      }}
    >
      <Box sx={{ flex: "1 1 320px", minWidth: 0 }}>
        <Typography variant="body2" sx={{ fontWeight: 500 }}>
          {title}
        </Typography>
        <Typography variant="body2" sx={{ color: "text.secondary" }}>
          {description}
        </Typography>
      </Box>
      <Stack
        direction="row"
        sx={{ flexWrap: "wrap", gap: 1, flexShrink: 0, maxWidth: "100%", "& > *": { whiteSpace: "nowrap" } }}
      >
        {children}
      </Stack>
      {error && (
        <Alert severity="error" sx={{ flexBasis: "100%", overflowWrap: "anywhere" }}>
          {error}
        </Alert>
      )}
    </Box>
  );
}
