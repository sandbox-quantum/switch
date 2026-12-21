import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearPendingInvite, storePendingInvite } from "../../data/sessionState";
import { ApiError } from "../../data/gatewayCall";
import { report } from "../../telemetry/report";
import LoginPage from "./LoginPage";

vi.mock("../../telemetry/report");

const api = vi.hoisted(() => ({
  fetchAuthConfig: vi.fn(),
}));
const account = vi.hoisted(() => ({
  license: vi.fn(),
}));
vi.mock("../../data/signIn", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../data/signIn")>()),
  fetchAuthConfig: api.fetchAuthConfig,
}));
vi.mock("../../data/clients", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../data/clients")>();
  Object.assign(actual.accountClient, { license: account.license });
  return actual;
});

const auth = vi.hoisted(() => ({ login: vi.fn(), signUp: vi.fn(), refresh: vi.fn() }));
vi.mock("../../data/AuthContext", () => ({ useAuth: () => auth }));

function config(webSignup: boolean, overrides: Record<string, unknown> = {}) {
  return {
    password_login_enabled: true,
    web_signup_enabled: webSignup,
    oidc_enabled: false,
    oidc_provider_label: null,
    oidc_login_options: [],
    signup_mode: "default_tenant",
    ...overrides,
  };
}

const realLocation = window.location;

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  Object.defineProperty(window, "location", { value: realLocation, configurable: true });
});

/** Where the page sends the browser, kept rather than followed. */
function captureNavigation(): { href: string } {
  const location = { href: "" };
  Object.defineProperty(window, "location", { value: location, configurable: true });
  return location;
}

/** The page, at /login, as the app's router has it. */
function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/login"]}>
      <LoginPage />
    </MemoryRouter>,
  );
}

function type(label: string | RegExp, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

/** Opens sign-up and fills in the first card: name and email. */
async function startSignUp() {
  fireEvent.click(await screen.findByRole("button", { name: "Sign up" }));
  expect(await screen.findByRole("heading", { name: "Sign up for Switch Rooms" })).toBeTruthy();
  type("First name", "Ada");
  type("Last name", "Lovelace");
  type("Email", "ada@example.com");
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
  return screen.findByLabelText("Password");
}

describe("LoginPage", () => {
  it("signs in with the email first, then the password on the same card", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(false));
    auth.login.mockResolvedValue(undefined);
    renderPage();
    expect(screen.getByRole("heading", { name: "Sign in to Switch Rooms" })).toBeTruthy();
    type("Email", "ada@example.com");
    expect(screen.queryByLabelText("Password")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Continue with email" }));
    await screen.findByLabelText("Password");
    type("Password", "pw");
    expect(screen.getByText("ada@example.com")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(auth.login).toHaveBeenCalledWith("ada@example.com", "pw"));
  });

  it("goes back to the email from the password step", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(false));
    renderPage();
    type("Email", "ada@example.com");
    fireEvent.click(screen.getByRole("button", { name: "Continue with email" }));
    fireEvent.click(await screen.findByRole("button", { name: "Change" }));
    expect((screen.getByLabelText("Email") as HTMLInputElement).value).toBe("ada@example.com");
  });

  it("shows the server's refusal on the card", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(false));
    auth.login.mockRejectedValue(new Error("Invalid email or password"));
    renderPage();
    type("Email", "ada@example.com");
    fireEvent.click(screen.getByRole("button", { name: "Continue with email" }));
    await screen.findByLabelText("Password");
    type("Password", "wrong");
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("Invalid email or password")).toBeTruthy();
  });

  it("creates an account where the server offers sign-up on the web", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(true));
    auth.signUp.mockResolvedValue(undefined);
    renderPage();
    await startSignUp();
    type("Password", "a long password");
    fireEvent.click(screen.getByRole("button", { name: "Create account" }));
    await waitFor(() =>
      expect(auth.signUp).toHaveBeenCalledWith({
        email: "ada@example.com",
        password: "a long password",
        name: "Ada Lovelace",
      }),
    );
    expect(auth.login).not.toHaveBeenCalled();
  });

  it("sends no name when none was given", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(true));
    auth.signUp.mockResolvedValue(undefined);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Sign up" }));
    type("Email", "ada@example.com");
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    await screen.findByLabelText("Password");
    type("Password", "a long password");
    fireEvent.click(screen.getByRole("button", { name: "Create account" }));
    await waitFor(() =>
      expect(auth.signUp).toHaveBeenCalledWith({
        email: "ada@example.com",
        password: "a long password",
        name: null,
      }),
    );
  });

  it("only signs in where it does not", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(false));
    renderPage();
    await waitFor(() => expect(api.fetchAuthConfig).toHaveBeenCalled());
    await screen.findByRole("button", { name: "Continue with email" });
    expect(screen.queryByRole("button", { name: "Sign up" })).toBeNull();
    expect(screen.queryByText(/Don't have an account/)).toBeNull();
  });

  it("goes back from sign-up to sign-in", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(true));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Sign up" }));
    expect(screen.getByText(/Already have an account\?/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(screen.getByRole("heading", { name: "Sign in to Switch Rooms" })).toBeTruthy();
    expect(screen.queryByLabelText("First name")).toBeNull();
  });

  it("offers one button per sign-in option, each starting that option's sign-in, with its mark", async () => {
    api.fetchAuthConfig.mockResolvedValue(
      config(false, {
        oidc_enabled: true,
        oidc_provider_label: "Okta",
        oidc_login_options: [
          { id: "google", label: "Google" },
          { id: "github", label: "GitHub" },
        ],
      }),
    );
    const location = captureNavigation();
    renderPage();
    const github = await screen.findByRole("button", { name: "Continue with GitHub" });
    fireEvent.click(github);
    expect(location.href).toBe("/gateway/auth/oidc/login?provider=github");
    const google = screen.getByRole("button", { name: "Continue with Google" });
    fireEvent.click(google);
    expect(location.href).toBe("/gateway/auth/oidc/login?provider=google");
    expect(screen.queryByRole("button", { name: "Continue with Okta" })).toBeNull();
    // Google's mark is the multicoloured G; GitHub's draws in the text colour.
    expect(google.querySelector('path[fill="#4285F4"]')).not.toBeNull();
    expect(github.querySelector('svg[fill="currentColor"]')).not.toBeNull();
    expect(screen.getByText("or")).toBeTruthy();
  });

  it("offers one button for the identity provider when the server lists no options", async () => {
    api.fetchAuthConfig.mockResolvedValue(
      config(false, { oidc_enabled: true, oidc_provider_label: "Okta" }),
    );
    const location = captureNavigation();
    renderPage();
    const okta = await screen.findByRole("button", { name: "Continue with Okta" });
    fireEvent.click(okta);
    expect(location.href).toBe("/gateway/auth/oidc/login");
    expect(screen.getAllByRole("button", { name: /^Continue with/ })).toHaveLength(2);
    expect(okta.querySelector("svg.lucide-key-round")).not.toBeNull();
  });

  describe("arriving to accept an invitation", () => {
    afterEach(() => clearPendingInvite());

    it("offers the server's own sign-in first, and the password form on request", async () => {
      storePendingInvite("invite-token");
      api.fetchAuthConfig.mockResolvedValue(
        config(false, { oidc_enabled: true, oidc_provider_label: "WorkOS" }),
      );
      const location = captureNavigation();
      renderPage();

      const workos = await screen.findByRole("button", { name: "Continue with WorkOS" });
      expect(screen.getByText("Sign in to accept your invitation.")).toBeTruthy();
      // The password form waits behind a link: an invited person rarely has one.
      expect(screen.queryByLabelText("Email")).toBeNull();
      expect(screen.queryByText("or")).toBeNull();
      fireEvent.click(workos);
      expect(location.href).toBe("/gateway/auth/oidc/login");

      fireEvent.click(screen.getByRole("button", { name: "Use a password instead" }));
      expect(screen.getByLabelText("Email")).toBeTruthy();
      expect(screen.getByRole("button", { name: "Continue with email" })).toBeTruthy();
      expect(screen.getByText("or")).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Use a password instead" })).toBeNull();
    });

    it("keeps the password form where the server signs people in only that way", async () => {
      storePendingInvite("invite-token");
      api.fetchAuthConfig.mockResolvedValue(config(false));
      renderPage();

      expect(await screen.findByRole("button", { name: "Continue with email" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Use a password instead" })).toBeNull();
    });

    it("offers a sign-up link with screen_hint=sign-up when open sign-up uses AuthKit", async () => {
      storePendingInvite("invite-token");
      api.fetchAuthConfig.mockResolvedValue(
        config(false, {
          oidc_enabled: true,
          oidc_provider_label: "WorkOS",
          oidc_sign_up_screen: true,
          signup_mode: "open",
        }),
      );
      const location = captureNavigation();
      renderPage();

      expect(await screen.findByText("Sign in or create an account to accept your invitation.")).toBeTruthy();
      const createAccount = screen.getByRole("button", { name: "Create an account" });
      fireEvent.click(createAccount);
      expect(location.href).toBe("/gateway/auth/oidc/login?screen_hint=sign-up");
    });

    it("hides the create-account link on generic OIDC where screen_hint is not supported", async () => {
      storePendingInvite("invite-token");
      api.fetchAuthConfig.mockResolvedValue(
        config(false, {
          oidc_enabled: true,
          oidc_provider_label: "WorkOS",
          oidc_sign_up_screen: false,
          signup_mode: "open",
        }),
      );
      renderPage();

      expect(await screen.findByText("Sign in or create an account to accept your invitation.")).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Create an account" })).toBeNull();
    });

    it("keeps the sign-in subheading and hides the create-account link when sign-up is closed", async () => {
      storePendingInvite("invite-token");
      api.fetchAuthConfig.mockResolvedValue(
        config(false, {
          oidc_enabled: true,
          oidc_provider_label: "WorkOS",
          oidc_sign_up_screen: true,
          signup_mode: "default_tenant",
        }),
      );
      renderPage();

      expect(await screen.findByText("Sign in to accept your invitation.")).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Create an account" })).toBeNull();
    });

    it("hides the identity-provider create-account link when multiple login options are listed", async () => {
      storePendingInvite("invite-token");
      api.fetchAuthConfig.mockResolvedValue(
        config(false, {
          oidc_enabled: true,
          oidc_sign_up_screen: true,
          signup_mode: "open",
          oidc_login_options: [
            { id: "github", label: "GitHub" },
            { id: "google", label: "Google" },
          ],
        }),
      );
      renderPage();

      expect(await screen.findByRole("button", { name: "Continue with GitHub" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Create an account" })).toBeNull();
    });

    it("hides password sign-up behind 'Use a password instead' when an identity provider is offered first", async () => {
      storePendingInvite("invite-token");
      api.fetchAuthConfig.mockResolvedValue(
        config(true, {
          oidc_enabled: true,
          oidc_provider_label: "WorkOS",
          oidc_sign_up_screen: true,
          signup_mode: "open",
        }),
      );
      renderPage();

      expect(await screen.findByRole("button", { name: "Continue with WorkOS" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Sign up" })).toBeNull();

      fireEvent.click(screen.getByRole("button", { name: "Use a password instead" }));
      expect(screen.getByRole("button", { name: "Sign up" })).toBeTruthy();
    });
  });

  it("shows the sign-in page as always to someone not invited", async () => {
    api.fetchAuthConfig.mockResolvedValue(
      config(false, { oidc_enabled: true, oidc_provider_label: "WorkOS" }),
    );
    renderPage();

    expect(await screen.findByRole("button", { name: "Continue with WorkOS" })).toBeTruthy();
    expect(screen.getByLabelText("Email")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Use a password instead" })).toBeNull();
  });

  it("points a failed password sign-in at the server's own sign-in, where there is one", async () => {
    api.fetchAuthConfig.mockResolvedValue(
      config(false, { oidc_enabled: true, oidc_provider_label: "WorkOS" }),
    );
    auth.login.mockRejectedValue(
      new ApiError(401, "Incorrect username or password", "Incorrect username or password"),
    );
    const location = captureNavigation();
    renderPage();
    await screen.findByLabelText("Email");
    type("Email", "ada@example.com");
    fireEvent.click(screen.getByRole("button", { name: "Continue with email" }));
    type("Password", "not it");
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText("Incorrect username or password")).toBeTruthy();
    expect(screen.getByText("No password? You may sign in with WorkOS instead.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Continue with WorkOS" }));
    expect(location.href).toBe("/gateway/auth/oidc/login");
  });

  it("says nothing of another sign-in when the sign-in failed for another reason", async () => {
    api.fetchAuthConfig.mockResolvedValue(
      config(false, { oidc_enabled: true, oidc_provider_label: "WorkOS" }),
    );
    auth.login.mockRejectedValue(new ApiError(429, "Too many attempts", "Too many attempts. Try again later."));
    renderPage();
    await screen.findByLabelText("Email");
    type("Email", "ada@example.com");
    fireEvent.click(screen.getByRole("button", { name: "Continue with email" }));
    type("Password", "not it");
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText("Too many attempts. Try again later.")).toBeTruthy();
    expect(screen.queryByText(/No password\?/)).toBeNull();
  });

  it("says nothing of another sign-in after a failed password where there is none", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(false));
    auth.login.mockRejectedValue(new Error("Incorrect username or password"));
    renderPage();
    type("Email", "ada@example.com");
    fireEvent.click(screen.getByRole("button", { name: "Continue with email" }));
    type("Password", "not it");
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText("Incorrect username or password")).toBeTruthy();
    expect(screen.queryByText(/No password\?/)).toBeNull();
  });

  it("offers only the sign-in providers where password sign-in is off", async () => {
    api.fetchAuthConfig.mockResolvedValue(
      config(false, {
        password_login_enabled: false,
        oidc_enabled: true,
        oidc_provider_label: "Okta",
        signup_mode: "open",
      }),
    );
    renderPage();
    expect(await screen.findByText(/^New to Switch\? Signing in creates your account/)).toBeTruthy();
    expect(screen.queryByLabelText("Email")).toBeNull();
    expect(screen.queryByText("or")).toBeNull();
    expect(screen.getByRole("button", { name: "Continue with Okta" })).toBeTruthy();
  });

  it("says on sign-up that creating an account agrees to the license, and shows it", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(true));
    account.license.mockResolvedValue({ version: "v1", text: "Software: Agent Switch\nThe terms." });
    renderPage();
    expect(screen.queryByText(/you agree to the/)).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: "Sign up" }));
    const footer = screen.getByText(/By creating an account, you agree to the/);
    fireEvent.click(within(footer).getByRole("button", { name: "license" }));
    expect(await screen.findByText(/The terms\./)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Back to sign up" }));
    expect(await screen.findByRole("heading", { name: "Sign up for Switch Rooms" })).toBeTruthy();
  });

  describe("under open sign-up, where each new account sets up its own organization", () => {
    it("creates the account straight after the password, as sign-up's first step, naming no workspace", async () => {
      auth.signUp.mockResolvedValue(undefined);
      api.fetchAuthConfig.mockResolvedValue(config(true, { signup_mode: "open" }));
      renderPage();
      await startSignUp();
      // The license comes next, then the organization (OnboardingPage), then the team.
      const steps = screen.getByRole("list", { name: "Sign-up steps" });
      expect(within(steps).getAllByRole("listitem").map((each) => each.textContent)).toEqual([
        "Account",
        "License",
        "Organization",
        "Team",
      ]);
      expect(screen.getByText("Account").closest("li")?.getAttribute("aria-current")).toBe("step");
      type("Password", "a long password");
      fireEvent.click(screen.getByRole("button", { name: "Create account" }));
      await waitFor(() =>
        expect(auth.signUp).toHaveBeenCalledWith({
          email: "ada@example.com",
          password: "a long password",
          name: "Ada Lovelace",
        }),
      );
      expect(screen.queryByLabelText(/Workspace name/)).toBeNull();
    });

    it("shows no sign-up steps to someone signing up to accept an invitation", async () => {
      storePendingInvite("invite-token");
      try {
        auth.signUp.mockResolvedValue(undefined);
        api.fetchAuthConfig.mockResolvedValue(config(true, { signup_mode: "open" }));
        renderPage();
        await startSignUp();
        expect(screen.queryByRole("list", { name: "Sign-up steps" })).toBeNull();
        type("Password", "a long password");
        fireEvent.click(screen.getByRole("button", { name: "Create account" }));
        await waitFor(() => expect(auth.signUp).toHaveBeenCalled());
      } finally {
        clearPendingInvite();
      }
    });
  });

  it("links the Switch privacy policy under sign-in and sign-up", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(true));
    renderPage();
    const link = await screen.findByRole("link", { name: "Privacy Policy" });
    expect(link.getAttribute("href")).toBe("https://docs.switchagents.ai/legal/privacy-policy");
    fireEvent.click(await screen.findByRole("button", { name: "Sign up" }));
    expect(screen.getByRole("link", { name: "Privacy Policy" }).getAttribute("href")).toBe(
      "https://docs.switchagents.ai/legal/privacy-policy",
    );
  });
});

describe("what the sign-in page reports", () => {
  const reported = () => vi.mocked(report).mock.calls.map(([name, properties]) => ({ name, ...properties }));

  it("a sign-in handed straight to the only identity provider, as started", async () => {
    sessionStorage.clear();
    api.fetchAuthConfig.mockResolvedValue(
      config(false, { password_login_enabled: false, oidc_enabled: true, oidc_provider_label: "Okta" }),
    );
    const replaced: string[] = [];
    Object.defineProperty(window, "location", {
      value: { href: "", search: "", replace: (url: string) => replaced.push(url) },
      configurable: true,
    });
    renderPage();
    await waitFor(() => expect(replaced).toHaveLength(1));
    expect(reported()).toContainEqual({
      name: "onboarding_action",
      action: "oidc_started",
      outcome: "success",
      failure_reason: "none",
    });
  });

  async function signIn(password: string) {
    renderPage();
    type("Email", "ada@example.com");
    fireEvent.click(screen.getByRole("button", { name: "Continue with email" }));
    await screen.findByLabelText("Password");
    type("Password", password);
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
  }

  it("each page it arrives at, once, and a sign-in that worked", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(false));
    auth.login.mockResolvedValue(undefined);
    await signIn("pw");
    await waitFor(() =>
      expect(reported()).toContainEqual({
        name: "onboarding_action",
        action: "sign_in",
        outcome: "success",
        failure_reason: "none",
      }),
    );
    const pages = reported().filter((event) => event.name === "onboarding_page");
    expect(pages).toEqual([
      { name: "onboarding_page", page: "sign_in", path: "none" },
      { name: "onboarding_page", page: "password", path: "none" },
    ]);
  });

  it("a password the server turned down, as that", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(false));
    auth.login.mockRejectedValue(new ApiError(401, "Invalid email or password", "Invalid email or password"));
    await signIn("wrong");
    await waitFor(() =>
      expect(reported()).toContainEqual({
        name: "onboarding_action",
        action: "sign_in",
        outcome: "failure",
        failure_reason: "invalid_credentials",
      }),
    );
  });

  it("a sign-up for an email already registered, as that", async () => {
    api.fetchAuthConfig.mockResolvedValue(config(true));
    auth.signUp.mockRejectedValue(new ApiError(409, "Email already registered", "Email already registered"));
    renderPage();
    await startSignUp();
    type("Password", "a long password");
    fireEvent.click(screen.getByRole("button", { name: "Create account" }));
    await waitFor(() =>
      expect(reported()).toContainEqual({
        name: "onboarding_action",
        action: "sign_up",
        outcome: "failure",
        failure_reason: "email_taken",
      }),
    );
    expect(reported()).toContainEqual({ name: "onboarding_action", action: "mode_switched", outcome: "success", failure_reason: "none" });
    expect(reported()).toContainEqual({ name: "onboarding_page", page: "sign_up", path: "none" });
  });
});
