import { Alert, Box, Button, CircularProgress } from "@mui/material";
import { signInErrorMessage } from "@switch-console/chat-ui/model/sign-in-options";
import { useState } from "react";
import {
  Navigate,
  Route,
  RouterProvider,
  Routes,
  createBrowserRouter,
  useLocation,
  useNavigate,
} from "react-router";
import { AuthProvider, useAuth } from "./data/AuthContext";
import {
  appView,
  dashboardLocation,
  nextAfterSignIn,
  readPendingEmailConfirmation,
  readPendingInvite,
} from "./data/sessionState";
import { DevRoleCorner } from "./layout/DevRoleSlot";
import PageShell from "./layout/PageShell";
import { OpenConsoleLink } from "./routes/OpenConsoleLink";
import { renderRoutes } from "./routes/renderRoutes";
import { NotFoundPage } from "./routes/StatusPages";
import BrowserHandoffPage from "./pages/auth/BrowserHandoffPage";
import LoginPage from "./pages/auth/LoginPage";
import AcceptInvitePage from "./pages/onboarding/AcceptInvitePage";
import ConfirmEmailCapture from "./pages/onboarding/ConfirmEmailCapture";
import ConfirmEmailPage from "./pages/onboarding/ConfirmEmailPage";
import InviteCapture from "./pages/onboarding/InviteCapture";
import OnboardingPage from "./pages/onboarding/OnboardingPage";
import SetupGate from "./pages/onboarding/SetupGate";
import WorkspacePickerPage from "./pages/onboarding/WorkspacePickerPage";
import { ReportPageViews } from "./telemetry/pageRoute";

function FullScreen({ children }: { children: React.ReactNode }) {
  return (
    <Box
      sx={{
        display: "flex",
        height: "100vh",
        alignItems: "center",
        justifyContent: "center",
      }}
    >
      {children}
    </Box>
  );
}

/** Signed out anywhere but sign-in: to sign-in, saying where to come back to. */
function ToSignIn() {
  const { pathname, search } = useLocation();
  const next = nextAfterSignIn(pathname, search);
  return (
    <Navigate to={next === null ? "/login" : `/login?${new URLSearchParams({ next })}`} replace />
  );
}

/** Signed in on sign-in: on to where it was asked to come back to. A sign-in
 * that failed while an earlier session still stands (signing in again for a
 * change to the organization, say) says why first, rather than being dropped
 * on the way. */
function FromSignIn() {
  const { search } = useLocation();
  const query = new URLSearchParams(search);
  const onward = dashboardLocation(query.get("next")) ?? "/";
  const failed = query.get("sign_in_error");
  if (failed === null) return <Navigate to={onward} replace />;
  return <SignInStillStands code={failed} onward={onward} />;
}

function SignInStillStands({ code, onward }: { code: string; onward: string }) {
  const navigate = useNavigate();
  return (
    <FullScreen>
      <Box sx={{ maxWidth: 520, display: "flex", flexDirection: "column", gap: 2, px: 2 }}>
        <Alert severity="warning">
          {signInErrorMessage(code)} You're still signed in as before, so anything that needed
          the new sign-in hasn't been done.
        </Alert>
        <Button variant="contained" onClick={() => navigate(onward, { replace: true })}>
          Continue
        </Button>
      </Box>
    </FullScreen>
  );
}

export function AppRoutes() {
  const { session, loading, loadError } = useAuth();

  if (loading) {
    return (
      <FullScreen>
        <CircularProgress />
      </FullScreen>
    );
  }

  if (loadError !== null) {
    return (
      <FullScreen>

        <Alert
          severity="error"
          action={
            <Button color="inherit" size="small" onClick={() => window.location.reload()}>
              Retry
            </Button>
          }
        >
          Could not load your session: {loadError}
        </Alert>
      </FullScreen>
    );
  }

  const pendingInvite = readPendingInvite();
  const view = appView(session, pendingInvite);

  if (view === "signed_out") {
    return (
      <Routes>
        <Route path="/login" element={<LoginPage />} />
        <Route path="/invite" element={<InviteCapture />} />
        <Route path="/confirm-email" element={<ConfirmEmailCapture />} />
        <Route path="*" element={<ToSignIn />} />
      </Routes>
    );
  }

  // Confirming the address comes first: an invitation waiting in this tab may
  // be one only a confirmed address can accept.
  const pendingConfirmation = readPendingEmailConfirmation();
  if (view !== "ready" || pendingConfirmation !== null) {
    const screen =
      pendingConfirmation !== null ? (
        <ConfirmEmailPage token={pendingConfirmation} />
      ) : view === "accept_invite" && pendingInvite !== null ? (
        <AcceptInvitePage token={pendingInvite} />
      ) : view === "needs_selection" ? (
        <WorkspacePickerPage />
      ) : (
        <OnboardingPage />
      );
    return (
      <>
        <Routes>
          <Route path="/invite" element={<InviteCapture />} />
          <Route path="/confirm-email" element={<ConfirmEmailCapture />} />
          <Route path="/" element={screen} />
          <Route path="/login" element={<FromSignIn />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
        <DevRoleCorner />
      </>
    );
  }

  return (
    <SetupGate>
      <Routes>
        <Route element={<PageShell />}>
          {renderRoutes()}
          {/* A link to a Switch Console page, sent here from a chat app. */}
          <Route path="/open/*" element={<OpenConsoleLink />} />
          <Route path="*" element={<NotFoundPage />} />
        </Route>
        <Route path="/invite" element={<InviteCapture />} />
        <Route path="/confirm-email" element={<ConfirmEmailCapture />} />
        <Route path="/login" element={<FromSignIn />} />
      </Routes>
    </SetupGate>
  );
}

function Root() {
  // The sign-in link Switch Console opens stands outside the session and both
  // layouts, beside the sign-in page: it reads its code off the address before
  // anything else runs, and replaces whatever session this browser holds.
  return (
    <>
      <ReportPageViews />
      <Routes>
        <Route path="/auth/handoff" element={<BrowserHandoffPage />} />
        <Route
          path="*"
          element={
            <AuthProvider>
              <AppRoutes />
            </AuthProvider>
          }
        />
      </Routes>
    </>
  );
}

export default function App() {
  // A data router, so a page with unsaved changes can ask before it is left.
  const [router] = useState(() => createBrowserRouter([{ path: "*", Component: Root }]));
  return <RouterProvider router={router} />;
}
