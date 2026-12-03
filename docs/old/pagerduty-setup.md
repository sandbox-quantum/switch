# PagerDuty on a self-hosted server

Agents can read their owners' PagerDuty incidents, services, on-call schedules,
teams and escalation policies, and acknowledge, resolve and add notes to
incidents, once the server's operator registers a PagerDuty app. Each person
then connects their own PagerDuty account from Switch Console, picks their
service region, and turns PagerDuty on for the agents they choose. How it works
is in [`docs/design/service-connections-v2.md`](../design/service-connections-v2.md),
under PagerDuty.

Without the app, PagerDuty is listed on the server as not set up.

## What you need

- A **PagerDuty account** with permission to register apps. Use one that
  belongs to the organization: whoever owns the app can edit or delete it.
- The server's **`GATEWAY_PUBLIC_URL`**, if people should connect from the
  dashboard. Without it, sign-ins come back to Switch Console on this
  computer only.

PagerDuty has no dynamic registration, so the app is registered by hand.
Its hosted MCP server also lists Client ID Metadata Documents for some
clients; Switch is not one of them, so it uses a client ID and secret.

## Register the app

In PagerDuty, open **Integrations**, **App Registration**, and create an app.
Add **OAuth 2.0** functionality:

1. Choose **Scoped OAuth**, not Classic User OAuth. Classic gives only `read`
   or `write` on everything, so it cannot keep agents to incidents.
2. **Redirect URLs**: add all of these. PagerDuty compares the port too, and
   takes up to 10.
   ```
   http://127.0.0.1:39231/switch-services/callback
   http://127.0.0.1:39232/switch-services/callback
   http://127.0.0.1:39233/switch-services/callback
   http://127.0.0.1:39234/switch-services/callback
   http://127.0.0.1:39235/switch-services/callback
   <GATEWAY_PUBLIC_URL>/gateway/service-connections/pagerduty/flows/callback
   ```
   The last is only for a server with a public URL. If it changes, change it
   here too.
3. **Scopes**: exactly these, and no other write scope:
   - `openid`
   - `incidents.read`, `incidents.write`
   - `services.read`, `schedules.read`, `oncalls.read`
   - `teams.read`, `escalation_policies.read`, `users.read`
   - `change_events.read`

   Without the other write scopes, PagerDuty refuses agents' attempts to
   create or change services, schedules, teams, event orchestrations and
   status pages, though the MCP server still lists those tools.
4. Save, and copy the **Client ID** and **Client secret**.

One app serves both service regions. A Scoped OAuth app works on the account
that made it at once; for other PagerDuty accounts it must be published, and
an admin on each account installs it before its people can connect.

## Give Switch the client

In Switch Console, open **Admin** in the sidebar and **Connector apps** under
Server, or in the Switch dashboard open **Connectors** beside Users. Both are
shown to the server's operator only, and only with the server's
`service_connections` flag on. Choose **Set up PagerDuty**, paste the **Client
ID** and **Client secret**, and choose **Check and save**. Switch asks
PagerDuty about the client first. That cannot show the redirect URLs or the
scopes, so connect once to confirm both. The secret is stored encrypted, and
is in use at once.

The card then offers **Check it works**, **Update secret**, **Use a different
app** and **Remove**, as for Google Workspace (see
[google-workspace-setup.md](google-workspace-setup.md)).

### Or, from configuration

Write the app's client id and secret to a JSON file on the server, readable
by switch-core alone and never committed anywhere:

```json
{"client_id": "<client id>", "client_secret": "<client secret>"}
```

The file must hold exactly those two keys. Then point switch-core at it with
an absolute path and restart it:

```bash
PAGERDUTY_CLIENT_CONFIG_PATH=/etc/switch/pagerduty-client.json
```

With the Helm chart, put `client.json` in a Secret and name it in
`switchCore.pagerdutyClientSecret`. Configuration wins: while it is set, a
client saved in the dashboard is ignored, and saving from the dashboard is
refused.

## What people do

1. In Switch Console: Connectors, PagerDuty, pick the service region (US for
   accounts at `pagerduty.com`, EU for `eu.pagerduty.com`), Connect. The
   browser opens PagerDuty's consent page and comes back to Switch Console.
2. They choose Read or Write. Read lets agents look at incidents, services,
   schedules and teams. Write adds acknowledging, resolving, adding notes and
   adding responders to incidents.
3. On an agent's page, the agent's owner turns PagerDuty on. The agent acts as
   its owner, within what their PagerDuty role allows: what it changes shows in
   PagerDuty as done by them, and the people on call are notified as usual.

Switch asks PagerDuty to revoke a sign-in when someone disconnects.
PagerDuty's access tokens live one day, so one already handed to a running
session can outlive its grant by that long, the grant being checked again
within a minute.

## Not measured

This entry was written from PagerDuty's documentation, not recorded against a
live account: the lifetimes above, the shape of the `users/me` answer that
names the connection, and whether revoking ends tokens already issued. Connect
once on a test account and check them.

## Switching it off

Any of these lists PagerDuty as unavailable, with its reason, and stops agents'
next token requests:

- add it to `DISABLED_SERVICES`, e.g.
  `DISABLED_SERVICES='{"pagerduty": "Paused while we review access."}'`;
- remove its client under Connector apps;
- unset `PAGERDUTY_CLIENT_CONFIG_PATH`, where it is set from configuration.
