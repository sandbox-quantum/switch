# Gateway OIDC sign-in setup

The gateway (the operator dashboard's backend, mounted at `/gateway`) has a
complete generic OIDC browser sign-in path — bring your own identity provider,
no code changes. It is enabled purely by configuration
(`core/switch_core/config.py`, `core/switch_core/gateway/oidc_routes.py`), and
works against any standards-compliant IdP that publishes OIDC discovery
metadata (Okta, Keycloak, Auth0, WorkOS Connect, …). This page covers the
variables, the registration steps a provider needs from you, and one
WorkOS-specific trap that will otherwise cost you an afternoon.

Against WorkOS there is a second way in: AuthKit's own sign-in
(`GATEWAY_SIGN_IN_PROVIDER=workos`), which shares the person's sign-in with
every other application in the WorkOS environment. See "Signing in through
WorkOS AuthKit" below; most of this page applies to both.

Which ways in the sign-in page offers depends on the kind of deployment:

| Deployment | The sign-in page offers | Passwords are kept by |
| --- | --- | --- |
| Organizations kept in WorkOS (`ORGANIZATION_DIRECTORY=workos`) | WorkOS's own sign-in page only, through AuthKit | WorkOS |
| No single sign-on | Switch's email and password form | Switch |
| A customer's own identity provider (`GATEWAY_OIDC_*`) | A button for the provider, and the password form unless it is turned off | The provider, and Switch for the password form |

Under `ORGANIZATION_DIRECTORY=workos` the password form is off unless
`GATEWAY_PASSWORD_LOGIN_ENABLED=true` turns it on, in which case the server
starts and logs a warning: a password made in WorkOS does not work in Switch's
form. A password lives in Switch only where WorkOS mode is off.

Outside WorkOS mode, OIDC login is additive: password login
(`GATEWAY_ADMIN_EMAIL` / `GATEWAY_ADMIN_PASSWORD` and any user created under
it) keeps working unless you explicitly turn it off with
`GATEWAY_PASSWORD_LOGIN_ENABLED=false`.

With password login off, `GATEWAY_ADMIN_PASSWORD` is optional and is not
stored. Leave it unset and the admin account is seeded without a password;
the first OIDC sign-in with the `GATEWAY_ADMIN_EMAIL` address (verified by the
IdP) links to it. If it is set anyway, the server logs a warning at startup,
since it signs nobody in. In the Helm chart, `secrets.gatewayAdminPassword`
may then be left empty.

## The variables

| Variable | Required | What it does |
| --- | --- | --- |
| `GATEWAY_OIDC_ISSUER_URL` | yes* | The IdP's issuer. The gateway appends `/.well-known/openid-configuration` to it and discovers the authorize, token, JWKS and (where published) userinfo endpoints from there — nothing else about the provider is configured by hand. |
| `GATEWAY_OIDC_CLIENT_ID` | yes* | The client id registered with the IdP for this application. |
| `GATEWAY_OIDC_CLIENT_SECRET` | yes* | The client secret for that same registration. |
| `GATEWAY_OIDC_SCOPES` | yes* | Space-separated OAuth scopes requested at authorize time, e.g. `openid profile email`. Must include `openid`. |
| `GATEWAY_OIDC_REDIRECT_URL` | no, but see below | The absolute callback URL registered with the IdP. |
| `GATEWAY_OIDC_PROVIDER_LABEL` | no | Text shown on the login button ("Log in with `<label>`"). Defaults to "SSO" if unset. |
| `GATEWAY_OIDC_REQUIRE_EMAIL_VERIFIED` | no | Defaults to `true`. See "What turning this off means" below. |

*\*All-or-nothing.* `GATEWAY_OIDC_ISSUER_URL`, `GATEWAY_OIDC_CLIENT_ID`,
`GATEWAY_OIDC_CLIENT_SECRET` and `GATEWAY_OIDC_SCOPES` are validated as a
group at startup: set all four or none of them. Setting some without the rest
fails config construction immediately (`Partial gateway OIDC config: set all
of GATEWAY_OIDC_ISSUER_URL / GATEWAY_OIDC_CLIENT_ID /
GATEWAY_OIDC_CLIENT_SECRET / GATEWAY_OIDC_SCOPES, or none of them.`) rather
than starting up with OIDC silently disabled. OIDC is considered configured
(`gateway_oidc_enabled`) exactly when all four are set; every other variable
in the table is independently optional and has a default.

### Scopes: required, must include `openid`, and quote it

`GATEWAY_OIDC_SCOPES` has no default, and OIDC will not start without it: it
is part of the all-or-nothing group above, and a value that does not include
`openid` is refused at startup with its own error. Both refusals exist for
the same reason — without that scope the token response carries no
`id_token`, and the callback is left asking the provider's userinfo endpoint
for claims instead, which some providers answer and some refuse. Failing to
boot is better than a login path that works against one provider and not the
next.

Quote the value in your env file. `GATEWAY_OIDC_SCOPES=openid profile email`
(unquoted, with spaces) breaks `just`'s env-file parser — every recipe loads
`.env` through it (`set dotenv-load := true` in the justfile), and it fails
loudly: `error: failed to load environment file ... Error parsing line`, exit
1, the recipe never runs. That protection only applies through `just`,
though: running `uv run python -m switch_core.main` directly skips it
entirely. Plain `uv run` doesn't read `.env` at all, so the variable is
simply unset there; `uv run --env-file .env` reads it but only warns on the
bad line and continues. Either way, going around `just` leaves
`GATEWAY_OIDC_SCOPES` unset — which the startup check above now catches,
refusing to boot rather than quietly asking the provider for whatever scope
it defaults to. The error names the group rather than the quoting, so if you
see it and believe you set the value, suspect the line. Write it as:

```
GATEWAY_OIDC_SCOPES="openid profile email"
```

### The redirect URL

`GATEWAY_OIDC_REDIRECT_URL` is technically optional: if you leave it unset,
the login route builds the callback URL from the incoming request
(`request.url_for("oidc_callback")`). That only works when the gateway sees
the same scheme and host the browser used — behind a reverse proxy or a
Tailscale funnel it usually doesn't, so set it explicitly for anything other
than a bare local server. Set it always if you're not sure.

The real path, mounted where the gateway app lands on the root ASGI app, is
**`/gateway/auth/oidc/callback`**. A full value looks like
`https://switch-gateway.example.com/gateway/auth/oidc/callback` (or, for a
local dev server hit directly on its own port,
`http://localhost:8000/gateway/auth/oidc/callback`). It has to match the
value registered with the IdP **character for character** — scheme, host,
port and path — or the provider refuses the callback before Switch ever sees
it.

The login route keeps the flow's state in a cookie on the host sign-in runs
on, so it has to run on the host the provider returns to. When this variable is
set and a sign-in starts on another host, the login route first redirects to
this URL's host and starts there. A server serving its own dashboard has one
address, and that is normally the host to put here. A server still split
across two hosts can keep the redirect URL on the dashboard's host until that
host is retired; then move it (here and at the IdP) to the server's own address.

### What turning off email-verified enforcement means

By default, a login is refused unless the IdP's token asserts
`email_verified: true` on the claim Switch is about to trust for
just-in-time provisioning (see below). This exists because provisioning
binds a brand-new local account to whatever email the token carries, and an
email address on its own proves nothing unless the IdP has confirmed the
holder controls it. If an IdP lets a user self-assert or change their own
address without verifying it, anyone who can complete a login can provision
a Switch account under an email they don't own — including one a real
colleague hasn't signed in with yet. Switch already refuses to create a
second account over one that's already claimed (see the conflict rule
below), so this isn't a way to take over an existing account, but it does
let an attacker squat an unclaimed address first, and the genuine owner's
first real login then hits that same conflict and is locked out instead of
provisioned. Separately, some providers *never* set the claim true for
directory-provisioned users, which would lock every one of them out
permanently if left at the default.

`GATEWAY_OIDC_REQUIRE_EMAIL_VERIFIED=false` is the escape hatch for that
second case. Set it only when the IdP's addresses are authoritative on their
own — a single-tenant corporate directory or HR-provisioned identity source
— never for an IdP where a user can set their own email. Turning it off is a
real reduction in the guarantee behind every OIDC-provisioned account's
email address, not a cosmetic toggle.

## First sign-in: what gets provisioned

On the first successful login from a given IdP identity, the gateway
provisions a user just-in-time: a local `user`-role account, no password
hash, bound to the immutable `(issuer, subject)` pair from the token — never
to the mutable email address. This is the behavior on `main` today
(`core/switch_core/db/stores/user_store.py`); it may change as the identity
model evolves, so check that file if this page has drifted.

Three things worth knowing before your first login:

- **An existing local account with the same email is linked, not refused —
  provided the IdP says the address is verified.** The identity is attached to
  that account and the person signs in as it, keeping its role, its rooms and
  its password. An *unverified* address is refused with a conflict instead,
  because auto-linking on an unverified claim is an account-takeover vector: a
  token asserting someone else's address would otherwise inherit their
  account. The whole guard is therefore the `email_verified` claim, which is
  why the setting above is not cosmetic — turning it off removes the only
  thing standing between a claimed address and the account that owns it.
- **That is also the supported way to have an administrator who signs in
  through the IdP.** The seeded administrator is an ordinary account on
  `GATEWAY_ADMIN_EMAIL`; set that to an address you control at the identity
  provider before first boot, and signing in through the IdP lands you in it
  with its `admin` role. Point it at an address nobody can claim and there is
  no such route.
- **Anyone provisioned fresh gets the `user` role**, never `admin` — that
  applies to a new account, not to one linked as above. Promote it by hand
  afterwards if it needs elevated access.

### Which workspace a new account lands in

`GATEWAY_SIGNUP_MODE` decides this. The Helm chart sets it from
`switchCore.signup.mode`.

| Mode | A new account | Creating a workspace |
| --- | --- | --- |
| `default_tenant` (default) | joins the default workspace as a member | allowed, up to the cap |
| `open` | joins nothing, and is asked to create a workspace or accept an invitation | allowed, up to the cap |
| `invite_only` | joins nothing, and can get in only by accepting an invitation | operators only |

The cap is `GATEWAY_MAX_WORKSPACES_PER_USER`
(`switchCore.signup.maxWorkspacesPerUser`, default 3; `0` turns self-service
creation off). It counts the workspaces a person has created, not ones they
were invited to, and handing one over does not give the allowance back.
Deployment operators are exempt.

Your identity provider still decides who can sign in at all. With `open`,
anyone the provider lets through can create a workspace. If the server should
not be open to the world, use a provider that restricts sign-in. Changing the
mode does not affect existing accounts; they keep their memberships.

A person who belongs to several workspaces goes back to the one they used last
when they sign in, as long as they are still a member of it. If there is no
such workspace, the dashboard asks them to choose. Other API clients get a 403
on workspace routes until they pick one with `POST /tenants/{id}/switch`. If
`GATEWAY_TENANT_CHOICE_ENABLED` (`switchCore.tenantChoiceEnabled`) is set, they
get a 409 listing the workspaces instead.

### Invitation e-mails

A workspace admin can invite someone by e-mail address from the Workspace
page. With an SMTP relay configured, Switch sends that person an e-mail with a
link. They open it, sign in (or sign up through the provider), accept, and are
a member of the workspace. Any relay that speaks SMTP works: Amazon SES's SMTP
interface, Postmark, SendGrid, or your own.

| Variable | Helm value | Meaning |
| --- | --- | --- |
| `GATEWAY_SMTP_HOST` | `switchCore.smtp.host` (and `smtp.enabled: true`) | the relay; setting it turns e-mail on |
| `GATEWAY_SMTP_PORT` | `switchCore.smtp.port` | default 587 |
| `GATEWAY_SMTP_TLS` | `switchCore.smtp.tls` | `starttls` (default, port 587), `tls` (port 465), or `none` for a relay on a trusted network |
| `GATEWAY_SMTP_USERNAME` / `GATEWAY_SMTP_PASSWORD` | `switchCore.smtp.username` (or `secrets.gatewaySmtpUsername` with `switchCore.smtp.usernameFromSecret: true`) / `secrets.gatewaySmtpPassword` | set both or neither |
| `GATEWAY_SMTP_FROM` | `switchCore.smtp.from` | the From address, e.g. `Switch <invites@your-domain>` |
| `GATEWAY_INVITE_EMAILS_PER_DAY` | `switchCore.smtp.emailsPerDayPerWorkspace` | default 50 |
| `GATEWAY_EMAIL_CONFIRMATIONS_PER_DAY` | `switchCore.smtp.emailConfirmationsPerDay` | email-confirmation links the whole server may send in 24 hours; default 500 |

The link points at `FRONTEND_BASE_URL` (`switchCore.frontendBaseUrl`), which is
required once a host is set. The server refuses to start without it, rather
than building links from whatever `Host` header a request arrived with. The
token travels in the link's fragment (`/invite#token=…`), which browsers do
not send to servers, so it stays out of access logs.

The invitation is created whether or not the e-mail goes out, and the admin
always sees what happened:

- **Sent**: "Invitation e-mailed to …". The link is shown as well.
- **No relay configured**: the invitation is created, the dashboard says no
  e-mail was sent and shows the link to share, and the server logs a warning.
- **The relay refused or could not be reached**: the same, with the error in
  the server log.

An invitation addressed to an e-mail can be accepted only by someone signed in
with that address. Each workspace may send at most
`GATEWAY_INVITE_EMAILS_PER_DAY` addressed invitations in 24 hours; past that
the dashboard asks the admin to try tomorrow or share a link. This matters
with `open` sign-up, where anyone can create a workspace and would otherwise be
able to use your relay to mail any address. Operators are exempt, and link
invitations are not counted.

The same relay mails the link that confirms a password account's address. One
account may be sent a link every 5 minutes, 5 in any 24 hours, and 10 in all;
once 10 go unanswered no more are sent, and an operator confirms the address
with `switch-accounts verify-email`. The count starts again when the address
is confirmed or changed. The whole server sends at most
`GATEWAY_EMAIL_CONFIRMATIONS_PER_DAY` links in 24 hours.

## Signing in through WorkOS AuthKit

`GATEWAY_SIGN_IN_PROVIDER` picks the single sign-on: `oidc` (the default) is
the generic client this page has described so far; `workos` is WorkOS
AuthKit's own sign-in. With `workos`, the dashboard's sign-in sends the browser
to AuthKit's hosted sign-in page, and Switch exchanges what comes back with
the AuthKit application's API key. That gives Switch what a generic OIDC
client never sees: the person's AuthKit session, which every application in
the WorkOS environment shares. So:

- someone already signed in to another application in the environment signs
  in to Switch without signing in again;
- signing out of Switch, from the dashboard or by signing out of every
  device, ends that session at WorkOS too, and with it the other
  applications' sign-ins on it. The browser goes to WorkOS to end it and
  comes back to Switch's sign-in page;
- a session ended at WorkOS (signed out of elsewhere, revoked, a password
  reset, or the environment's session policy) ends the Switch session on it
  within about five minutes, and the browser sessions Switch Console opened
  from it. Switch asks WorkOS about each session at most
  every five minutes, while it is in use. When WorkOS cannot be reached, the
  session is kept and asked about again later, never ended on a guess.
- Switch Console shows AuthKit's sign-in page in a window of its own, with a
  session of its own, so signing out of a dashboard in a browser leaves
  Console signed in, and the other way round. Someone who picks Google,
  GitHub, Microsoft or their organization's sign-in on that page, or who
  chooses to sign in with their browser, signs in through the system browser
  instead (straight to the provider, with `authkit_provider` on
  `/gateway/auth/oidc/login`); a dashboard signed in in that same browser
  then shares Console's AuthKit session: signing out of either signs out
  both. A browser Console opened through its sign-in link is different:
  signing out there ends only that browser's session, and leaves Console
  signed in.
- An impersonated sign-in (WorkOS's support impersonation) is refused: Switch
  keeps no record of who was impersonating, so its audit log would credit the
  person impersonated.

The routes stay the same (`/gateway/auth/oidc/login` and
`/gateway/auth/oidc/callback`), so Switch Console and existing bookmarks are
unaffected.

### The variables, with AuthKit

| Variable | Required | What it does |
| --- | --- | --- |
| `GATEWAY_SIGN_IN_PROVIDER` | yes | `workos`. |
| `WORKOS_CLIENT_ID` | yes | The AuthKit application's client id. Not a secret. |
| `WORKOS_API_KEY` | yes | An API key of that same application: WorkOS exchanges an application's sign-ins only with its own key. |
| `GATEWAY_OIDC_REDIRECT_URL` | yes | `https://<dashboard host>/gateway/auth/oidc/callback`, registered on the application. Required here, since a guessed one is wrong behind a proxy. |
| `GATEWAY_OIDC_PROVIDER_LABEL` | no | The button's label, where the sign-in page shows one (with password login also on). |
| `GATEWAY_OIDC_REQUIRE_EMAIL_VERIFIED` | no | As above. AuthKit verifies addresses itself, so leave it on. |
| `GATEWAY_PASSWORD_LOGIN_ENABLED` | no | Set `false` and the sign-in page hands straight to AuthKit. |
| `WORKOS_API_URL` | no | Defaults to `https://api.workos.com`. |

`GATEWAY_OIDC_ISSUER_URL`, `GATEWAY_OIDC_CLIENT_ID`,
`GATEWAY_OIDC_CLIENT_SECRET`, `GATEWAY_OIDC_SCOPES` and
`GATEWAY_OIDC_LOGIN_OPTIONS` are refused with `workos`: AuthKit's own page
offers the ways to sign in, and a button going around it would skip what it
handles (email verification, multi-factor sign-in, an organization's own
single sign-on).

In the Helm chart: `switchCore.oidc.enabled: true`,
`switchCore.signIn.provider: workos`, `switchCore.signIn.workosClientId`,
`switchCore.oidc.redirectUrl` and `secrets.workosApiKey`. The render fails on
the combinations the server refuses.

Switch tells WorkOS the address each sign-in came from, which WorkOS's bot
protection may need. That is the client's address as uvicorn resolved it:
behind a proxy, set `FORWARDED_ALLOW_IPS` to the proxy's address and have the
proxy send `X-Forwarded-For`, as the password sign-in limits already need.
Until then Switch sends no address, rather than the proxy's.

### Setting up the AuthKit application

Give Switch an AuthKit application of its own in the WorkOS environment, next
to the other applications there. Applications in one environment share users,
organizations, the hosted page's branding and sessions; each has its own
client id, API keys, redirect URIs and sign-out URIs. In the WorkOS
dashboard, on that application:

1. Note its client id and create an API key under it.
2. **Redirect URIs:** `https://<dashboard host>/gateway/auth/oidc/callback`.
   An application set up for an earlier release may also list
   `/gateway/auth/workos/callback`, for a second sign-in member changes no
   longer use: remove it.
3. **Sign-out URIs:** `https://<dashboard host>/login`, as the default. Switch
   sends it as the place to come back to after ending a session, and WorkOS
   accepts only one listed here.
4. **Initiate login URI:** `https://<dashboard host>/gateway/auth/oidc/login`.
   WorkOS sends the browser there when a sign-in has to start at the
   application, such as finishing a password reset or sign-up begun from
   Switch, and Switch forwards what WorkOS adds (an invitation, an
   organization, a login hint) to the sign-in it starts.
5. **Session policy:** set the inactivity timeout to at least the maximum
   session length. Switch renews a session's tokens only when an admin
   changes a linked organization's members, not as people use Switch, and
   WorkOS counts inactivity from the last renewal, so a shorter inactivity
   timeout signs out people who are using Switch. Switch's own session lasts at most 14
   days, so a maximum session length above that changes nothing for Switch.

Initiate login and default sign-out URIs take one value per application, so
two Switch deployments in one environment need an application each.

### Moving from WorkOS Connect to AuthKit

A server that signed people in through a WorkOS Connect application (generic
OIDC, below) keeps their identities under the AuthKit domain's issuer. With
AuthKit they are kept under one fixed name for every WorkOS environment,
`https://api.workos.com/user_management`, so each account needs linking again.
Where organizations are kept in Switch (`ORGANIZATION_DIRECTORY=local`), the
first AuthKit sign-in links an account by its verified address on its own.
Where they are kept in WorkOS, a sign-in never links by address, so link the
accounts before the switch, or their next sign-in is refused:

1. With the server's AuthKit settings in place (not yet deployed), run
   `switch-link-workos accounts --from-issuer https://<slug>.authkit.app`.
   It links each account signing in through Connect to the same WorkOS user,
   copying the identity, so the Connect sign-in keeps working until the
   switch. It reports every account and writes nothing without `--apply`.
   It refuses an issuer no account signs in under, and names the ones that
   are, so a misspelt one changes nothing.
2. Read the report, then run it again with `--apply`.
3. Deploy with `GATEWAY_SIGN_IN_PROVIDER=workos`. Existing sessions keep
   working until they expire; only sign-ins from then on stand on an AuthKit
   session.

Where organizations are kept in WorkOS, its linking applies unchanged
(`docs/old/workos-directory.md`).

### Through WorkOS Connect instead (generic OIDC)

This is the part that will otherwise burn an afternoon. WorkOS exposes two
different sign-in surfaces, and only one of them is a standards-compliant
OIDC provider that a generic OIDC client can use.

**The one that looks right but isn't: WorkOS User Management.**
`https://api.workos.com/user_management/<client_id>` serves a
`.well-known/openid-configuration` document, so it passes the first sanity
check — discovery succeeds, the gateway registers the client without
complaint. But the token response carries no `id_token`, and the discovery
document publishes no `userinfo` endpoint either; profile data comes back
through WorkOS's own proprietary User Management API instead. A generic OIDC
client has nowhere to read claims from, and every login fails at the
"OIDC token missing email or sub claim" check. Nothing about the discovery
step tells you this in advance.

**The one that actually works: WorkOS Connect.** The spec-compliant surface
lives at the environment's **AuthKit domain**, `https://<slug>.authkit.app`.
It publishes a proper `id_token` (RS256-signed), a `userinfo` endpoint, JWKS,
and standard scope handling — this is what `GATEWAY_OIDC_ISSUER_URL` should
point at, never the `user_management` URL above.

Connect has its **own, separate client registry**, distinct from the User
Management client id you'd otherwise reach for:

1. In the WorkOS dashboard, create a **Connect OAuth application** — type
   **OAuth**, **confidential**. This is a different object from anything in
   the dashboard's AuthKit **Applications** list; it will not appear there,
   and that mismatch is the single most common source of confusion when
   setting this up. If you try to reuse the User Management client id
   against the AuthKit domain instead, WorkOS rejects it with
   `application_not_found` — the two registries don't share ids.
2. Register your redirect URI (`.../gateway/auth/oidc/callback`, see above)
   on that Connect application.
3. Generate the application's client secret **in the dashboard**. This step
   has no API path: the WorkOS MCP server exposes
   `deleteApplicationCredential` but nothing to create one, and the REST
   Applications API documents no credentials endpoint. Dashboard only.
4. Set `GATEWAY_OIDC_ISSUER_URL` to the AuthKit domain
   (`https://<slug>.authkit.app`), and `GATEWAY_OIDC_CLIENT_ID` /
   `GATEWAY_OIDC_CLIENT_SECRET` to the Connect application's credentials.

**Finding the AuthKit domain for an environment.** If you don't already know
it, call the User Management authorize endpoint with the User Management
client id and read where it redirects you — it lands on the AuthKit domain
for that environment:

```
GET https://api.workos.com/user_management/authorize?client_id=<user_management_client_id>&response_type=code&redirect_uri=<any_uri>
```

Read the `Location` header of the redirect response; the host is your
AuthKit domain.

Recommended scopes for WorkOS Connect: `GATEWAY_OIDC_SCOPES="openid profile
email"` (quoted, per the warning above).

## Signing in from another web app on Switch's site

A web app besides the dashboard (the design playground, say) can sign people
in with Switch's own sign-in. Password sign-in needs only its origin to pass
the Origin check; single sign-on also needs to know it may land back there.
Both come from the app being installed: each app names the URLs its web app
is served at (`urls` in its manifest), installed by a workspace admin
(`POST /gateway/apps`, `just app-register`) or by the server's configuration
in every workspace:

```
SWITCH_APPS='[{"slug": "playground", "name": "Design playground", "urls": ["https://switch.example.com/playground/"], "roomKinds": ["design"], "plugins": ["design-store"], "settings": {}, "actions": []}]'
```

An app has at most 20 URLs. Each is an absolute `http(s)://host[:port]/path/`
URL ending with `/`, with no user, query or fragment; plain `http://` only
for localhost or a loopback address (`["http://localhost:5174/"]` for the
playground in development). A bad entry in `SWITCH_APPS` stops the server at
start; one in an admin's manifest is refused. The URLs of the apps installed
in every workspace count, read and kept in each server process: one installed
through another replica is seen within 30 seconds.

- The app starts a single sign-on at
  `/gateway/auth/oidc/login?next=<URL-encoded address in the app>`, the same
  route the dashboard uses, under generic OIDC and WorkOS AuthKit alike.
  Signed in, the browser lands on that address (query kept, fragment
  dropped) rather than on the dashboard.
- `next` lands in an app only when its scheme, host and port are one of the
  installed apps' URLs' exactly and its path starts with that URL's path, so
  `/playground/` never matches `/playgroundevil` and
  `http://localhost:5174.evil.com/` never matches `http://localhost:5174/`.
  One naming a user, or holding a backslash, a control character, a space or
  a `.` or `..` path segment (percent-encoded or not), or longer than 2048
  characters, is dropped: the sign-in lands on the dashboard's home, and the
  server logs a warning saying why.
- A sign-in that does not finish still goes to the dashboard's sign-in page,
  saying why.
- Each installed app URL's origin is one of the server's own for the Origin
  check on sign-in and on changes, so it need not be in
  `GATEWAY_EXTRA_ORIGINS` too.
- `GET /gateway/auth/config` lists them as `client_app_urls`, so an app
  served at an address not listed can say single sign-on would land on the
  dashboard.

The session cookie is set on the host the identity provider returns to
(`GATEWAY_OIDC_REDIRECT_URL`), so the app must reach the gateway on that host,
as the playground does by serving `/gateway` from its own address.

## Verifying it end to end

1. Set the four required variables plus `GATEWAY_OIDC_REDIRECT_URL` (with
   AuthKit, the variables in its table instead), and restart the server.
2. `GET /gateway/auth/config` should report `oidc_enabled: true` and your
   `oidc_provider_label` (or `null`, which the login page shows as "SSO").
3. Visiting the login page should show a "Log in with `<label>`" button
   alongside the password form (unless you disabled password login). Signing
   in should land you back on `FRONTEND_BASE_URL` with a `switch_auth`
   session cookie set.
