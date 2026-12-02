import { Alert, Box, Button, CircularProgress } from "@mui/material";
import { useState } from "react";
import {
  Navigate,
  Route,
  RouterProvider,
  Routes,
  createBrowserRouter,
  useLocation,
} from "react-router";
import { AuthProvider, useAuth } from "./data/AuthContext";
import {
  appView,
  dashboardLocation,
  nextAfterSignIn,
  readPendingInvite,
} from "./data/sessionState";
import { DevRoleCorner } from "./layout/DevRoleSlot";
import PageShell from "./layout/PageShell";
import { renderRoutes } from "./routes/renderRoutes";
import { NotFoundPage } from "./routes/StatusPages";
import BrowserHandoffPage from "./pages/auth/BrowserHandoffPage";
import LoginPage from "./pages/auth/LoginPage";
import AcceptInvitePage from "./pages/onboarding/AcceptInvitePage";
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

/** Signed in on sign-in: on to where it was asked to come back to. */
function FromSignIn() {
  const { search } = useLocation();
  return <Navigate to={dashboardLocation(new URLSearchParams(search).get("next")) ?? "/"} replace />;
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
        <Route path="*" element={<ToSignIn />} />
      </Routes>
    );
  }

  if (view !== "ready") {
    const screen =
      view === "accept_invite" && pendingInvite !== null ? (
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
          <Route path="/" element={screen} />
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
          <Route path="*" element={<NotFoundPage />} />
        </Route>
        <Route path="/invite" element={<InviteCapture />} />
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
