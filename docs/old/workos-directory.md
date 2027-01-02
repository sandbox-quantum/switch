# Organizations kept in WorkOS

By default a Switch server keeps its own record of organizations and their
members (`ORGANIZATION_DIRECTORY=local`). With `ORGANIZATION_DIRECTORY=workos`
the members of an organization, and who is its Org Admin, come from an
organization in a WorkOS environment instead. This is still being built and is
off by default; this page says what works today and what does not yet.

## What you need

- `ORGANIZATION_DIRECTORY=workos`
- `WORKOS_API_KEY`: an API key of the WorkOS environment (`WORKOS_API_URL`
  defaults to `https://api.workos.com`). With changes made from Switch (below),
  create it under the AuthKit application in `WORKOS_CLIENT_ID`: WorkOS
  exchanges an application's sign-ins only with that application's own key,
  and the same key reads organizations, memberships, users and events.
- The gateway signing people in through the same environment's AuthKit
  (`GATEWAY_SIGN_IN_PROVIDER=workos`, see
  [`GATEWAY_OIDC_SETUP.md`](GATEWAY_OIDC_SETUP.md)), which shares the person's
  sign-in with the environment's other applications. The server refuses to
  start with the directory and any other sign-in, a WorkOS Connect
  application included. Identities are kept under the fixed name
  `https://api.workos.com/user_management`, and the sign-in's subject is the
  person's WorkOS user id. The password form is off by default here; see the
  table in `GATEWAY_OIDC_SETUP.md`. Accounts are WorkOS users:
  `switch-accounts create` is refused, and a person joins an organization by
  its invitation.
- WorkOS organizations made by Switch Trust. Each one's `external_id` is a
  tenant id (`ten_` and a hyphenated UUID) equal to its `metadata.tenant_id`.
  Switch links only such organizations, at sign-in or with
  `switch-link-workos`.
- `GATEWAY_SIGNUP_MODE=invite_only` or `open`; the server refuses to start
  with `default_tenant`. Under `invite_only` nobody but the operator creates
  an organization. Under `open` someone with no workspace may create one
  (up to `GATEWAY_MAX_WORKSPACES_PER_USER`, or one in total under
  `GATEWAY_ONE_ORGANIZATION_ONE_WORKSPACE`, on for Switch Cloud unless set).
  With `MEMBERS_SERVICE_URL` set it is created in WorkOS too and linked at
  once (see Creating an organization); without, it is Switch's own until an
  operator links it (below).

With the Helm chart (`deploy/remote/helm/switch`), set
`switchCore.organizationDirectory.mode: workos` and `secrets.workosApiKey`
(or `WORKOS_API_KEY` in `secrets.existingSecret`), next to `switchCore.oidc`
and `switchCore.signIn.provider: workos`, and `switchCore.signup.mode`
(`invite_only` or `open`); the settings for changes made from Switch (below)
are under `switchCore.organizationDirectory` too. The render fails on a
combination the server would refuse.

## Linking

The first sign-in of any member of a WorkOS organization that no Switch
organization follows makes the Switch organization and links it (see "At
sign-in"). An operator links an existing Switch organization to the one
WorkOS organization it follows, and links existing accounts to their WorkOS
users, with `switch-link-workos` (run where switch-core runs, with the same
configuration):

```
switch-link-workos organization <switch organization id> <WorkOS organization id>
switch-link-workos accounts            # report only
switch-link-workos accounts --apply    # write the links
switch-link-workos user-ids            # report only
switch-link-workos user-ids --apply    # write each account's id onto its WorkOS user
```

Two flags are for moving a server:

- `accounts --from-issuer <issuer>` links each account that signs in under
  that issuer (the server's sign-in before the move, such as a WorkOS Connect
  application's `https://<slug>.authkit.app` before AuthKit) to the same
  WorkOS user, where this environment has it. Its identity there is copied,
  not moved, so the old sign-in keeps working until the move is deployed.
  Run it with the settings the server signs in with after the move. An
  account with no identity under that issuer is linked by address as usual.
  The issuer must be spelt exactly as the old sign-in's identities are kept
  (a trailing slash counts): one no account signs in under is refused, with
  the issuers that are in use.
- `organization ... --replace` re-links an organization that already follows
  one WorkOS organization to another, for a server moving to another WorkOS
  environment, whose organizations have other ids there. Each switch-core
  process follows the new one once it next starts.

A sign-in through AuthKit writes the Switch account's id onto the WorkOS user
it signed in as, as `metadata.switch_user_id`, when the user does not carry
it already. switch-core's logs name a person by that id (`user_id`), so
whoever looks someone up in WorkOS can find their log lines from there. The
write happens after the sign-in has answered, and one WorkOS refuses is
logged and tried again at the next sign-in. `user-ids` does the same for
every account linked to a WorkOS user, for those that have not signed in
since; it needs `GATEWAY_SIGN_IN_PROVIDER=workos`. Both need the API key to
be allowed to update users. `external_id` is left alone: a user has one,
unique in the environment, and other products may share the environment.
Two Switch servers signing in through one WorkOS environment would each
write their own id under the same key, the last sign-in winning.

- **Organizations.** Only the linked WorkOS organization counts: being in, or
  `org_admin` of, any other WorkOS organization, even one beneath the same
  customer, gives nothing in Switch. Switch links a WorkOS organization only
  if its `external_id` is a tenant id equal to its `metadata.tenant_id`. The
  command refuses any other. Switch reads `external_id` only when it links.
  The link is recorded in the organization's audit log.
- **Accounts.** Signing in through WorkOS never joins an existing Switch
  account by email address; someone whose address already has an account is
  refused until it is linked. `accounts` links an account when exactly one
  WorkOS user has its address, verified, and that user is linked to no other
  account, and reports every account it could not link and why. Accounts it
  cannot link can be handled by hand or left to sign in as new people once
  their old account is removed.

## At sign-in

When someone signs in, Switch reads their WorkOS memberships. For each WorkOS
organization of theirs that no Switch organization follows, Switch reads the
organization. If it can be linked (see "Linking"), Switch makes a Switch
organization with its name and customer id, and links it. Nobody is its
creator, and it counts against nobody's allowance. The audit log records the
link with no actor and `source` `sign_in`. The mirror brings in the other
members at its next pass.

None of these failures stops the sign-in:

- An organization that cannot be linked is logged at `warning`.
- If WorkOS cannot be read or the row cannot be written, the failure is
  logged at `warning` and counted in `switch.workos.link_failed`.
- If another Switch organization already holds the customer id, nothing
  changes. A warning names the WorkOS organization and the customer id (see
  "Unlink and merge").

Then, for each linked organization:

- adds them if WorkOS lists them and Switch does not, with WorkOS's role
  (`org_admin` is Org Admin; every other WorkOS role is Member);
- makes them Org Admin if WorkOS has them as `org_admin` and Switch as Member.

Both are recorded in the organization's audit log. If WorkOS cannot be read,
or Switch's rows cannot be written, the sign-in goes ahead with Switch's rows
as they were, and the failure is logged. A sign-in never takes anything
away; the mirror does.

Then each linked organization that lists them gets its workspace if it has
none, and they get a membership in it (see "First workspace"). If that
fails, the sign-in still goes ahead. The failure is logged at `error` and
counted in `switch.workos.workspace_setup_failed` with `stage` `sign_in`,
and their next sign-in tries again. The mirror's full check adds every
member to the organization's workspaces too; a failure there is counted
with `stage` `daily_check`, and the next check tries again.

A person left in no workspace sees "Switch Rooms couldn't connect your
organization" with "Sign in again", which runs all of this again.

Last, while Switch has no record of an organization the person created
(`users.created_directory_organization_id`), sign-in reads the `created_by`
metadata of each WorkOS organization they are `org_admin` of, and records
the first that names them. The account menu then stops offering to create one.
If an organization cannot be read, Switch logs a `warning` and goes on to
the next. The next sign-in reads again.

## Unlink and merge

Switch has no command to unlink an organization. Ask engineering to fix a
wrong link or a second Switch organization for one customer. A second one can
appear when sign-in makes one for a customer whose existing Switch
organization was never linked.

Never use `switch-purge-organization` on a linked organization to remove a
duplicate. The purge deletes the customer's WorkOS organization and has
Switch Trust delete its room sessions.

## First workspace

Switch makes a workspace named "Default" when a member of a linked
organization signs in and the organization has no workspace. An archived
workspace counts, because an Org Admin can restore it.

Switch makes Default, not the person signing in. It does not count against
anyone's `GATEWAY_MAX_WORKSPACES_PER_USER`, or as anyone's one organization
under `GATEWAY_ONE_ORGANIZATION_ONE_WORKSPACE`. Nobody has an admin membership
in it, because the organization's Org Admins administer all of its
workspaces. Its URL slug is the organization's slug followed by `-default`.
If two members sign in at once, only one Default is made. The second sign-in
does not wait. That person gets their membership from the first sign-in, or
at their next sign-in or the daily check.

Every member of a linked organization is a Member of each of its open
workspaces. Switch adds missing memberships when a member signs in, when the
mirror adds someone, and at the daily check. Existing memberships, including
admin ones, are not changed. Each added membership is recorded in the
workspace's audit log and the organization's as made by Switch.

Removing someone from a linked organization in Switch also removes them from
its workspaces, with their personal API keys and service connections there.
The removal is refused if they own agents in one of the workspaces or are
the last admin of one. WorkOS is asked before anything is taken away in
Switch, so if it refuses, nothing changes and the admin is told so. A
sign-in or daily check during the removal cannot add a workspace back. If
Switch can't finish taking them out of the workspaces after WorkOS has
removed them, the admin is told, and the mirror finishes it when WorkOS
reports the removal or at the daily check.

## Workspaces

A linked organization has one open workspace with every member in it. Switch
refuses (409) any change to its workspaces or to who is in them:

- adding a workspace, renaming one, or archiving one;
- removing someone from a workspace, changing a workspace role, or adding an
  org member to a workspace;
- workspace invitations and join domains, and accepting an invitation or
  joining through a domain made before the link. Previewing such an invitation
  gives the same 409. Revoking an invitation and removing a join domain still
  work.

The platform operator is refused too. An archived workspace can be restored
only while the organization has no open workspace.

An Org Admin administers the workspace without an admin membership. They may
erase people, set when messages are deleted, and delete it. The Organization
page does not report that the workspace has no admin. Other members do not
stop a deletion while another workspace is open, because they are in that
one too. The last open workspace cannot be deleted. An organization linked
with several workspaces is brought down to one by deleting the others.
Nothing deletes a workspace automatically.

The dashboard does not offer the refused actions.

## Roles

Switch reads the WorkOS role `org_admin` as Org Admin and every other role as
Member, so an environment needs a role with that slug for anyone to be an Org
Admin.

It expects the other roles to be `admin`, `editor` or `viewer`. A membership
with any other role is still a Member, so nobody loses access over a role name,
but Switch logs it at `warning`, with the WorkOS membership and organization.

## The mirror

One switch-core process follows WorkOS's Events API, every 30 seconds, for
changes to a linked organization's memberships and name (see "Name"), and
applies them. It starts from when it first runs; once a day, and whenever it
starts, it also compares every linked organization's members with WorkOS and
applies the difference, which catches up anything from before it ran or missed
since. It keeps its place in the database, so a restart resumes where it
stopped.

A change that fails to apply is tried again on the next pass, up to five
times. It is then passed over, and that organization is checked in full on
every pass until the check succeeds, so one stuck change doesn't hold up the
rest. If WorkOS no longer has the events from where the mirror stopped (it
keeps 90 days), the mirror starts again from now, records that in the
server's audit log, and checks every linked organization in full.

The process running the mirror reports three gauges, read when its metrics
are collected (`docs/old/observability.md`):

- `switch.workos.cursor_age`: seconds since a pass last read the events
  through. Up to 30 s is normal. It grows while passes fail, while WorkOS
  refuses where the mirror reads from, and while one event keeps failing,
  which is when a removal made in WorkOS isn't reaching Switch.
- `switch.workos.recheck.oldest_age`: how long the longest-waiting
  organization has been in the full recheck, 0 when none waits.
- `switch.workos.full_check.age`: seconds since every linked organization
  was last checked in full.

Only that process reports them, so no reading means no process is running
the mirror. `switch.workos.workspace_setup_failed` counts linked
organizations whose workspace setup failed, at sign-in (`stage` `sign_in`,
from any process that signs people in) or in the full check (`daily_check`).
Alert on each, and only on a deployment that runs the
mirror: these gauges report nothing elsewhere, so a monitor that fires on no
data would fire for ever there. Those monitors are maintained with the
deployment's infrastructure, outside this repository.

For each person it matches (by the WorkOS user their account signs in as):

- **Added or made `org_admin` in WorkOS:** added, or made Org Admin, as at
  sign-in.
- **No longer `org_admin`:** made a Member. What they held in workspaces they
  stood in only as Org Admin (personal API keys, service connections,
  sign-ins under way) is removed.
- **Removed:** removed from the organization and from each of its workspaces,
  with their personal API keys, service connections and sign-ins under way
  there. Their organization row stays locked until it is deleted, so a
  sign-in or the daily check cannot add them back to a workspace meanwhile.

Each change is recorded in the organization's audit log, and each workspace
change in that workspace's. WorkOS is the record, so a change is applied even
when it breaks a rule Switch otherwise keeps. It is then logged at `error` and
recorded in the organization's audit log as "WorkOS change broke a Switch
rule", naming what:

- the organization's last Org Admin was removed or demoted;
- agents the person owns were left in place, owned by someone who can no
  longer act there, for an admin to delete. Each agent keeps its own key,
  which acts as the agent, never as the person; every key of the person's
  own goes;
- a workspace was left with no owner (its organization's Org Admins still
  administer it).

Someone WorkOS lists who has never signed in to Switch is added when they
first do. A member with no WorkOS identity (an account nobody linked) can't be
compared, and is logged and left. Deleting a linked organization in WorkOS
removes nobody, since one event would take away a whole organization. It is
logged at `error`, recorded in the organization's audit log, counted in
`switch.workos.organization_deleted` (which has its own monitor), and the
mirror stops following the organization: it is no longer checked against
WorkOS, now or after a restart. The link stays, since the admins' notice
(below) reads it. What happens next is an operator's call (see "When a
customer leaves").

The organization's admins see what is still wrong at the top of its
Organization page, until it is fixed: no admin (shown to the platform
operator, who may then make one), a workspace with no owner, agents whose
owner can no longer act for them, and a linked WorkOS organization that was
deleted. The audit log keeps the history.

## Changes made from Switch

When several products share one WorkOS environment, one service usually owns
each customer's account there, and every product changes its members through
it, so its rules (nobody grants above their own role, the last `org_admin`
stays) apply once for all of them. Switch can send its changes to such a
service, with `MEMBERS_SERVICE_URL`:

- Switch calls it, with the admin's token, `PATCH /v1/auth/tenants/members/{id}`
  with `{"role": <slug>}` and `DELETE /v1/auth/tenants/members/{id}`, each
  acting on the organization the token was issued for, and reads a refusal's
  `{"error": ...}`. The membership `id` is WorkOS's, which Switch reads with
  its API key.
- The token is the admin's own, from the AuthKit application people sign in
  through (`WORKOS_CLIENT_ID`), so the service must accept that
  application's tokens.

Then, on a linked organization, making a member Org Admin makes them
`org_admin` in WorkOS, making an Org Admin a Member makes them `viewer`
there, and removing someone removes their membership there, so each change
lasts. Switch first reads the person's membership from WorkOS and sends only
what WorkOS needs: someone WorkOS already has as `org_admin` is not made one
again, someone it holds in another product's role keeps that role when made
a Member, and someone it no longer lists, or who has no WorkOS identity, is
changed in Switch alone.

Switch uses no credential of its own for the change itself. Each sign-in
through AuthKit keeps its refresh token, encrypted, with the record of the
person's AuthKit session; when a change has to reach WorkOS, Switch renews
from it an access token for that organization alone, good for minutes, and
keeps the refresh token WorkOS rotates it to. Nothing reaches the browser,
and the admin never signs in a second time. Ending the session (signing out,
a revoke, `switch-accounts sign-out`) ends the refresh token with it. When
WorkOS won't renew it, because the session has ended there or the
organization wants its own way of signing in (single sign-on, MFA), the
dashboard sends the admin through the sign-in again, to that organization,
and makes the change on their return; a session that ended at WorkOS ends
in Switch too. Switch's own checks still run first; the service may refuse
by its own rules, and its reason is shown. If a demotion has already
taken away the person's workspace access when a sign-in is needed, the
dashboard says so before sending the admin to sign in again to finish.
If the service refuses a token that has not run out, it is not set up to
accept this AuthKit application's tokens: Switch answers 503, says to make
the change in the account settings, and logs an error, rather than sending
the admin to sign in again. A platform operator restoring an Org Admin is no
admin there: unless WorkOS already has that person as `org_admin`, they are
told to have someone made one in the organization's account settings.

## Inviting people

With `MEMBERS_SERVICE_URL` set, an Org Admin invites people to a linked
organization through the service, with their own token as above:
`POST /organizations/current/invitations` with an e-mail address and
`member` or `org_admin` becomes the service's `POST
/v1/auth/tenants/invitations`, inviting a Member as WorkOS's `viewer` and an
Org Admin as `org_admin`. WorkOS sends the e-mail. `GET`, `POST
…/{id}/resend` and `DELETE …/{id}` list, resend and revoke them. Each is
recorded in the organization's audit log, and the service keeps its own rules
(nobody invites above their own role, one pending invitation per address).
For the link in the e-mail to open Switch rather than another product, the
service has to send Switch's invitations with Switch's own AuthKit
application key, and that application's User invitation URL in the WorkOS
dashboard has to be Switch's `/gateway/auth/oidc/login`, which hands the
invitation on to AuthKit. The e-mail's look is set once for the whole
environment.

Accepting signs the person in. Switch brings in their membership at sign-in,
as for anyone the organization has in WorkOS, and they join each of its open
workspaces as every member does.

A workspace's own invitations and links, which Switch makes itself, still
can't add someone new to a linked organization: accepting one is refused,
including a link made before the organization was linked.

### Invite links

An Org Admin can also make an **organization invite link**: one link, good
for several people, that adds whoever opens it to the organization as a
Member. `POST /organizations/current/invitation-links` with
`expires_in_hours` (at most 30 days), `uses_remaining` (at most 50) and,
optionally, `allowed_domains`, the email domains it is good for (never a
public provider's) answers with its token, once. `GET` lists them and
`DELETE …/{id}` revokes one. Before making one, Switch asks WorkOS, with
its API key, whether the maker is still the organization's `org_admin`.

The link is an invitation of the organization's one workspace, redeemed
like any other at `/invite`. Redeeming it needs a confirmed email address,
in one of the link's domains when it names any. Before the join commits,
Switch reads with its API key whether the maker is still `org_admin` in
WorkOS and which memberships of the organization the person holds, in any
state, then creates a `viewer` membership for them with the API key. It
refuses someone with an inactive membership, whom the organization removed,
because WorkOS's create would quietly reactivate it. It refuses someone with
a pending one, who has an invitation to accept instead. Refused, or with
WorkOS out of reach, nothing is joined and no use is spent. Every
`org_admin` of the organization is e-mailed about each join, and the
organization's audit log records the link being made, revoked and used
(`organization.invite_link_created`, `…_revoked`,
`organization.member_joined_by_link`). A link is revoked with everything
else its maker made when they stop administering the workspace.

In the dashboard, Organization settings › Users invites through the
organization's account settings wherever they take changes: Invite users
opens the same email dialog as a workspace's, asking for one or more email
addresses and a role (Viewer or Org Admin; Org Admin warns that the person
also becomes Org Admin in Switch Trust, with billing permissions). The invitations
are listed below the users, pending ones and those that expired in the last
30 days (the rest under "Show ended"): a pending one can be resent or
revoked, and an expired one is resent as a new invitation to the same
address and role. What the service refuses is shown in its words. An admin
whose sign-in to the organization has to be done again is sent to do it,
and the invitations still to send, the resend or the revoke are made on
coming back, as a member change is. The dialog's "Get a shareable link"
makes an organization invite link (above) for Members, and the links are
listed under the invitations, with how many uses each has left and a
Revoke action. An organization whose members are Switch's own keeps its
workspace invite links.

## Creating an organization

With `MEMBERS_SERVICE_URL` set, an organization someone creates in Switch
(`POST /organizations`, the dashboard's onboarding) is created through the
service first, with the creator's own token renewed from their sign-in as
above, on no organization yet: `POST /v1/auth/tenants` with `{"name": ...}`
creates the customer's account, a WorkOS organization with the creator its
`org_admin`, and answers its id. The service limits only what each person
created. It answers someone who created one with that one. A member of
other organizations can still create their own. Switch's own limits refuse
before the service is asked. These limits are the workspace allowance and,
where it is set, the cap of one organization for each person. Switch knows
the creator from the organization's `created_by` metadata, which the
service writes, or from the organization the service answered them with
before (`users.created_directory_organization_id`).
Someone who created their organization in Switch Trust gets it linked, and is
recorded as its creator, at their next sign-in (see "At sign-in").
`GET /auth/session` does not offer creating one to the operator or to a
recorded creator who is in a workspace. A recorded creator in no workspace
is offered it, because creating connects their organization. It is also not
offered to someone in no workspace who is in a WorkOS organization that they
didn't create and that did not link, or whose memberships can't be read.

Switch reads the organization back with its API key and links it at once:
the customer id from its `tenant_id` metadata and the WorkOS organization's
own name. It then reads the creator's role there, a few times if WorkOS
hasn't listed the new membership yet: an `org_admin` goes ahead, a member
joins as a member, and someone no longer in it is refused with 409. The
service creates one account per person and answers a second request with
the first, whatever its name, so Switch uses the name WorkOS has, and opens
it when Switch already follows it. Creating an account can take a minute
while the service sets up the customer's resources; Switch waits up to 90
seconds. If the read-back fails, Switch says the organization was created
and that trying again connects it. Nothing is ever taken back from WorkOS
(the service deletes no account): creating it again links the same one.

A linked organization has exactly one workspace, as the other products
sharing the environment have it. It is made with the organization, named
`Default` whatever was asked, through the same locked path a sign-in uses
(see "First workspace"), so the two can't make two. Its creator is a Member
of it, administering it through the organization's role. Adding a workspace
to a linked organization is refused, and so is deleting its last open one.
An organization linked earlier with several workspaces keeps them.

### Onboarding

The dashboard's onboarding follows suit (`organizations_in_directory` in
`GET /auth/session`). Someone signed in and in no organization yet who may
create one is asked what Switch Trust asks, "What's your organization
called?", held to the same rules (64 characters at most, no `"`, `\`,
line breaks or invisible characters, and at least one letter, number or
symbol). The form trims the name and puts it in NFC before it checks and
sends it. Someone in a workspace who may create one finds
"Create organization" in the account menu.
The license comes first: nothing is created in the shared account until the
person has accepted the current one (`users.license_accepted_version`), and
`POST /organizations` is refused with 409 until then, from Switch Console
too, with a message saying to accept it in the dashboard. Where
organizations are kept in Switch, the web sign-up asks for the license once
the workspace is made, as before. Where they are kept in WorkOS, the
dashboard asks each signed-in person to accept the current license once
before it shows the app, with or without `gateway_onboarding`. It asks again
when the license changes. Without that flag, it asks nothing about the team.
Someone who may not create an organization is told why: they aren't in an organization yet, so to ask an admin; they're in one
Switch couldn't connect (`in_unfollowed_organization`), so to sign in again
or contact support; or WorkOS couldn't be read
(`organizations_unreadable`), with a "Try again". They're offered to sign in again, which picks up an invitation
or a membership made meanwhile. With several organizations, the picker says
"Choose an organization", since each has its one workspace.

## Name

WorkOS holds a linked organization's name. With `MEMBERS_SERVICE_URL` set, an
Org Admin renames it from the Organization General page. Switch sends
`PATCH /v1/auth/tenants` with `{"name": ...}` and the admin's token, as for a
member change, and keeps the name the service answers with. If that name breaks
Switch's own name rules, Switch keeps the old name and answers 503. The slug does
not change. The page checks the name as the admin types, and sends it
NFC-normalized and trimmed, as it checked it. The service decides, and the page
shows its 422 message unchanged. Without `MEMBERS_SERVICE_URL`, a rename is
refused with 409 and the page says to rename the organization in its account
settings.

A rename made in WorkOS reaches Switch through the mirror, on
`organization.updated` and in the daily check. Switch reads the WorkOS
organization and takes a changed name, recorded in the audit log with no actor
and `source` `directory_event` or `daily_check`. A name Switch's own rules
refuse is logged as an error and not taken. If the organization's
`external_id` no longer matches the customer recorded at the link, Switch takes
no name, logs an error each time, and records one directory conflict (`kind`
`directory_customer_changed`) for each value. The link stays. The name syncs
again once `external_id` is corrected in WorkOS.

A newly linked organization keeps its Switch name until the mirror next reads
it: the next `organization.updated` event, or the daily check, which also runs
when the mirror starts.

An organization nobody linked keeps its name in Switch, as before.

## When a customer leaves

Deleting a customer's organization in WorkOS doesn't delete anything in
Switch. Remove the memberships in WorkOS before the organization, so the
mirror takes each person out as their membership goes. Once the WorkOS
organization is deleted, delete the Switch organization with
`switch-purge-organization`, run where switch-core runs and with its
configuration, naming it by that WorkOS organization's id:

```
switch-purge-organization org_01EXAMPLE                                  # dry run: what goes, what stays
switch-purge-organization org_01EXAMPLE --execute --request "REQUEST-1"  # delete it
```

The purge deletes the organization's workspaces, with their rooms, agents
and connections, and the accounts that belonged to nothing else. It keeps
the workspaces' audit history for the usual two years. If it exits 3, it is
waiting for something outside Switch; run the same command again later.
`docs/design/data-retention.md` says what it deletes and keeps.

## In the dashboard

On a linked organization's Organization page, the Members section says that
its members and Org Admins come from the organization's account settings
(WorkOS). With changes sent to WorkOS (above), it offers every change,
inviting someone new included ("Inviting people"), and says the admin may be
asked to sign in again. Without, it does not offer making a member Org Admin;
removing someone or making an Org Admin a Member is still offered: it ends
their access at once, and the page says it lasts only until WorkOS is read
again (their next sign-in, or the daily check) unless the same change is made
there. The
platform operator, on a linked organization with no admin, is told the admin
has to be made in WorkOS. The workspace pages and the organization's Users
page offer no workspace changes (see Workspaces).

## Leaving a linked organization

Anyone in a linked organization can leave it themselves, whatever their
role: from Account in the dashboard, from Settings → Account in Switch
Console, and, for an Org Admin, from their own row on the organization's
Users page. The members service does not let a person remove themselves, so
leaving does not go through it. Switch deletes the person's WorkOS
memberships of the organization itself, with `WORKOS_API_KEY`, in every
status (active, inactive and pending), as deleting an account does. It
deletes them rather than deactivating them, so an invitation or invite link
can bring the person back, and neither a sign-in nor the daily check adds
them back meanwhile. One WorkOS membership serves every product that shares
the environment, so leaving here also takes them out of the organization in
Switch Trust, and the dialog says so.

`GET /organizations/{id}/leave` says what leaving would do, changing
nothing: the workspaces they leave, who receives what they own in each, what
they own there, and why leaving would be refused, if it would.
`POST /organizations/{id}/leave` leaves. While they own agents in its
workspaces, it is refused with what they own listed until they ask again
with `delete_owned`, which deletes their agents, devices and Switch Cloud
machines there first. It is refused, with nothing changed, for:

- the last Org Admin, counted both in Switch and in WorkOS as it stands,
  since Switch's copy can lag WorkOS;
- the last admin of a workspace that other people are in.

WorkOS is asked before anything changes in Switch. If WorkOS refuses or
can't be reached, nothing else changes; what was already deleted at their
request stays deleted, and they can try again. Once WorkOS has removed them,
Switch takes them out of every workspace of the organization as an Org
Admin's removal does: their keys and service connections go, what they own
passes to the workspace's other admin or, where it has none (as in a linked
organization's workspace, whose Org Admins hold no admin membership), to the
organization's longest-standing other Org Admin. The organization's audit
log records that they left, its Org Admins are e-mailed when an Org Admin
leaves, and the session moves to a workspace of another organization, or to
none. If Switch fails after WorkOS removed them, the answer says so, and the
mirror finishes the removal.

`DELETE /organizations/current/members/{id}` with the caller's own id is
the same leave. Removing anyone else still goes through the members service
with the admin's own token.

## Not done yet

- **Without `MEMBERS_SERVICE_URL`, adding someone to a linked organization
  from Switch is refused**, from the dashboard or by invitation: add them in
  WorkOS. Making someone Org Admin is refused too, and a removal or demotion
  changes only Switch; whatever WorkOS still grants comes back at the next
  sign-in or check.
- Without `MEMBERS_SERVICE_URL`, a new organization created on the server,
  by an operator or by someone signing up under `open`, is Switch's own until
  it is linked.
