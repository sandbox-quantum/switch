# Design playground

A second web client on top of Switch: chat with a designer agent on the left,
see the design on the right. One design is one Switch room of the kind
`design`, which only the playground lists (Switch Console and the dashboard
list rooms of no kind).

It talks to Switch only through the client library,
`console/packages/switch-client`. If it needs something the library lacks, the
library gains it.

## Run it locally, from zero

Everything runs on your computer: Switch, the design store (the plug-in that
keeps the pages), the playground, and the designer agent.

**1. Switch.** From the repository root:

```sh
just init-env            # first time only: writes .env and prints the admin's sign-in
just up && just migrate  # the database, and its tables
just playground-switch   # Switch on :8000, accepting the playground's address
```

**2. The plug-in and its design store.** In another terminal:

```sh
just plugin-register playground/plugin.json     # prints PLUGIN_ID and PLUGIN_SECRET (add --replace to change it)
cp design-store/.env.example design-store/.env  # put them in as DESIGN_STORE_PLUGIN_ID / _SECRET
just design-store-dev                           # the store on :8300
```

`playground/plugin.json` is the whole plug-in, installed in one go: the design
store that keeps the pages (`items`), where the playground is served
(`screens`), the `design` room kind and its `new-design` action (`rooms`), the
designer agent it needs (`agents`) and `settings.designerAgent`, the designer
picked by default. The playground reads it from Switch at run time. Running
the command again with `--replace` changes the installed plug-in to the file;
it keeps its id, its secret and its designs.

**3. The designer agent.** An agent that builds the pages, running on your
computer. Either way, call it `designer` (or change `settings.designerAgent`
in `playground/plugin.json` and install it again with `--replace`), and paste
`designer/INSTRUCTIONS.md` into its instructions, with `<PUBLISH_SCRIPT>`
replaced by the full path of `designer/publish.py` on your computer (it needs
only Python 3).

- *With Switch Console* (simplest): add your local server in Console
  (`http://localhost:8000`, the admin's sign-in from step 1), then create a
  new agent on this computer: Claude, named `designer`, with the
  instructions above.
- *Without Console*, with the headless agent controller: sign in to the web
  dashboard (`just gateway-install && just gateway-dev`, then
  `http://localhost:5173`), create an enrollment code on the Devices page,
  and enroll this computer:
  `switch-agent-controller enroll --server http://127.0.0.1:8000 --code <code>`
  then `switch-agent-controller run`. Create the agent on that machine from
  the dashboard (Agents, New agent), Claude, named `designer`, with the
  instructions above. `console/packages/agent-controller/README.md` has the
  details, including building the controller from this checkout.

**4. The playground.**

```sh
cp playground/.env.example playground/.env
just playground-install
just playground-dev                          # http://localhost:5174
```

Sign in with the admin's account, pick an example, and the designer starts.
To try it with two people, invite a second account of the workspace from the
design's Invite button: they can then ask the designer for changes in that
design (the invite lets them in on the designer, if you own it).

`playground-switch` is `just run` with `GATEWAY_EXTRA_ORIGINS` set to the
dashboard's and the playground's dev addresses: Switch refuses sign-ins and
changes from an origin it does not know. If you set `GATEWAY_EXTRA_ORIGINS` in
`.env`, add `http://localhost:5174` there instead.

## Looking at it without a server

`http://localhost:5174/?sample` runs the playground on sample data: a stand-in
for Switch's gateway (`src/sample/gateway.ts`) answers the same routes in the
same shapes, so the screens, the client library and its contracts are all
exercised, with a designer mid-work and a request waiting for an answer.
`?sample=empty` shows the first-run screen. A ribbon says it is sample data.

## How it reaches Switch

Every call is relative (`/gateway/...`), so whatever serves the playground
forwards `/gateway` to Switch: the dev server (`PLAYGROUND_SWITCH_URL`,
default `http://127.0.0.1:8000`), the gateway's nginx at `/playground/`, or,
on an address of its own, the chart's standalone service
(`playground.standalone`). The sign-in cookie is then set on the
playground's own address. Password sign-in posts through that forwarder;
single sign-on goes to Switch with the playground's page as where to come
back, a state and a PKCE challenge, comes back with a one-time code, and the
page trades it with its verifier for the session. Switch hands back only to
a page under the playground plug-in's addresses (its `screens` urls).
