# Box mode

Hosted agents v2 runs each person's agents in a box on a shared cluster. A box runs this package, the same
controller Switch Console and self-installed machines run, in **box mode**. Box mode changes nothing anywhere
else: desktop and self-installed machines run upstream's code paths exactly as they were.

## How it turns on

- The box image carries a marker, `/etc/switch/box`, root-owned and read-only on a read-only root filesystem.
- The controller runs in box mode only with `--box` on its command line **and** the marker. Either without the
  other refuses to start, for every command (`resolveControllerBoxMode` in agent-providers' `box-mode.ts`). The box
  entrypoint passes `--box` to `enroll`, `status` and `run`.
- Inside the controller, box mode is a value passed down (`ControllerDeps.box`), never a global or an environment
  variable. The agent host takes it from the marker once, in `shared-daemon`, and passes `{ box }` down to its
  hosts; a host config that says box without the marker refuses to start.

## Where box code lives

- `agent-controller/src/box/`: the controller's box-only modules (live status, rest and wake, the split box's
  launcher, the provider gateway, sealed and given logins, owner markers, the box valve's hub side, and
  `controller-box.ts`, which `runController` calls at fixed points).
- `agent-providers/src/host/box/`: the agent host's box-only modules, exported as the package's `./box` subpath
  (`dist/box.mjs`), never from its main index.
- Box-only code is reached only through a dynamic `import()` inside a box-mode branch. The bundles are single files,
  so it ships inside Switch Console's and the controller release's bundles, but never runs there:
  `scripts/box-bundle.mjs` fails those builds if anything outside a `box/` folder imports it other than dynamically,
  and a test runs the desktop bundles with every box module made to throw if its code runs. The box image's build
  (`deploy/hosted/box/image/build.sh`) refuses a package without the box modules.
- A box module only defines things at import; nothing registers or starts at its top level.

## What a box does differently

Each item below is gated on box mode, with a test for box on and one showing box off is unchanged.

- In rooms: a message a session can't start for is kept and retried, and the room told; people waiting on a deleted
  session are told; "I was restarted while working on this" is posted once after a crash, upgrade or provider exit
  mid-turn; a cut-off conversation starts again on its own; a room post made while Switch is briefly away is held
  and sent again for up to 10 minutes; resets of resting or starting sessions say what happened.
- Behind the scenes: journals are compacted; stale lock files are judged by process start time, and nothing is
  killed on a guess; log lines carry timestamps; status reports each session as active, waking or parked, with
  memory figures; a login change waits for a mid-turn session; a restarted agent host gets the room events it
  missed; a reset the agent can't take is told to the room; login-check copies left by a stopped check are cleared
  at start, and a check that runs too long is ended with its whole process group; leftover folders of removed
  agents are deleted after two checks; controller and agent host messages are capped at 1 MiB; a recorded process
  id that answers EPERM counts as alive; no device id is sent.
- Only the providers the box image carries are offered: Claude Code, Codex, OpenCode, Cursor and Antigravity, and
  GitHub Copilot, Factory Droid, Cline, Junie, Goose, Qwen Code and Pi (`providersFor` in `providers.ts`, from each
  runtime's `box`). Every other provider stays registered, for desktop and self-installed machines. The last seven
  are switch-core's flagged providers (`additional_agent_providers`, `PROVIDER_FLAGS`): the box offers, checks,
  reports and runs one only once its server's status answer names it among the providers its flags offer
  (`offered_providers`, `offeredOnBox`). Until then, and from a server that predates saying, the box offers the five
  every server offers, as before them; a provider operation naming one it doesn't offer is refused and runs nothing.
- Model providers on a box, with `additional_agent_providers` on. Goose, Pi, Qwen Code, Cline, Junie and OpenCode sign
  in on a box with the person's own model provider login (`model-key`, with `box.modelProviders`), never with an
  endpoint of their own. The gateway holds the key and calls the model provider with it (`modelKeyPlan` in `gateway-logins.ts`).
  The CLI is given the gateway as its endpoint and the agent's opaque token as its key, in what its own
  `loginEnvironment` reads (Goose's `ANTHROPIC_HOST` or `OPENAI_HOST`, Qwen Code's `ANTHROPIC_BASE_URL` or
  `OPENAI_BASE_URL`, Pi's `SWITCH_PI_<ID>_BASE_URL`, which the Switch extension its sessions load registers as that
  provider's base URL, Cline's provider settings file, Junie's model profile, OpenCode's inline sign-in and
  configuration), so the key never reaches the agents.
  Each CLI is offered only the model providers its pinned version could be pointed at the gateway for:

  | CLI | Anthropic | OpenAI | Gemini API | Vertex AI Claude | Vertex AI Gemini | Bedrock | xAI | OpenRouter | Groq |
  |---|---|---|---|---|---|---|---|---|---|
  | Claude Code | yes | | | yes | | yes | | | |
  | Goose | yes | yes | yes | | | yes, not Mantle models | yes | yes | yes |
  | Pi | yes | yes | yes | | yes | yes | yes | yes | yes |
  | Qwen Code | yes | yes | yes | | | Mantle regions only | yes | yes | yes |
  | Cline | yes | yes | yes | | | yes | yes | yes | yes |
  | Junie | yes | yes | yes | yes | yes | yes | yes | yes | yes |
  | OpenCode | yes | | | | yes | yes | | yes | |
  | Antigravity | | | | | `global` only | | | | |

  - Claude Code's Anthropic and Vertex AI logins are offered on every server; the rest of the table only with the
    flag on.
  - Antigravity's own Vertex AI login is offered on every server, its box model login only with the flag on, and
    either only to a box whose controller reports `provider.antigravity_vertex` (below).
  - Goose has no Vertex AI host setting and mints its own Google token, so it gets no Vertex AI. On Bedrock it calls
    OpenAI's GPT models and Gemma 4 through Bedrock's Mantle API at `bedrock-mantle.<region>.api.aws`, with no setting
    to point it elsewhere, so a Goose login on one of those models is refused with the reason
    (`gooseCallsMantle` in `support.ts`).
  - Qwen Code takes a Vertex AI token only from a token exchange, which the gateway doesn't serve, so it gets no
    Vertex AI. Neither does Cline: its Claude on Vertex AI needs that exchange too, and though its Gemini there could
    reach the gateway with a key, a Vertex AI login doesn't say which of the two it is for, so Cline is offered no
    Vertex AI at all (`CLINE_SUPPORT` in `support.ts`). Pi's Vertex AI client speaks only Gemini.
  - Qwen Code has no Bedrock client: it reaches Bedrock as Anthropic, through Bedrock's Mantle API, which runs in
    fewer regions than Bedrock (`MANTLE_REGIONS` in `cloud-regions.ts`).
  - Qwen Code is always started with the login's auth type and model (`--auth-type` and `--model`, from
    `SWITCH_QWEN_AUTH_TYPE`), a model provider's usual model where the login names none: without them it takes a
    provider from its environment only when key, model and endpoint are all set.
  - OpenCode (`opencode/model-key.ts` in agent-providers) is given the key in its inline sign-in
    (`OPENCODE_AUTH_CONTENT`, as `{"<its provider>": {"type": "api", "key": <token>}}`, which a split box lets cross
    only in that shape) and the gateway as that provider's endpoint in `OPENCODE_CONFIG_CONTENT` (Anthropic's
    `baseURL` `<gateway>/v1`, OpenRouter's `<gateway>/api/v1`, Bedrock's `endpoint` and `region`), with OpenCode Zen
    still off. Its Claude on Vertex AI (`google-vertex-anthropic`) takes a Google token only from a token exchange,
    so its Vertex AI login runs its Gemini models alone, through Vertex AI's express mode (`google-vertex` at
    `<gateway>/v1/publishers/google`), which the gateway sends to the login's own project and region. OpenCode's
    model provider keys, here and on a person's own computer, are offered only with the flag on; its OpenCode Go
    key on every server.
  - Mistral, DeepSeek and DashScope are not offered as model providers on a box, nor is a person's own endpoint.
  - A combination not offered on a box may still be offered on a person's own computer.
- Claude Code also signs in with Amazon Bedrock with `additional_agent_providers` on (the `bedrock` login kind: a
  Bedrock API key, its region and an optional model, such as an inference profile id). On a box the gateway holds the
  key, and Claude Code runs in Bedrock mode with the gateway as `ANTHROPIC_BEDROCK_BASE_URL` and
  `CLAUDE_CODE_SKIP_BEDROCK_AUTH=1`, its token in the path as for Vertex AI. On a person's own computer or a device
  the same login sets `AWS_BEARER_TOKEN_BEDROCK` and `AWS_REGION`. Its model may be an application inference profile
  ARN in the key's region: the gateway's route is bound to that one ARN, the only one it lets through, and any other
  ARN is refused when the login is given.
- The gateway's Bedrock and Vertex AI calls go to the host of the login's own region (and, for Vertex AI, its own
  project), from the region lists in `cloud-regions.ts`; a region not in them is refused. Vertex AI's `us` and `eu`
  multi-regions have hosts of their own (`aiplatform.us.rep.googleapis.com`, `aiplatform.eu.rep.googleapis.com`).
- Box model logins, with `additional_agent_providers` on. A person gives a model login once, on the box's AI providers
  page (Model logins), and every provider on the box that can use that model provider and has no login of its own
  signs in with it; its row says it uses the box's login. A provider's own login wins. Where more than one box model
  login fits, a provider uses the first in its list above, or the one its agent names (`modelLogin`, set by New
  agent's Model login picker). Removing one asks first, naming the providers it signs out, and their agents can no
  longer call the model provider from then on. Switch keeps each as a sealed provider login under the id
  `model:<model provider>`, and offers them only to a box whose controller reports `provider.model_logins`.
- Copilot and Droid sign in on a box only with the person's own API key, and Cline and Junie with their vendor's own
  API key as well as with a model login (above), and Cline with a ChatGPT sign-in (below). That key is given like any
  pasted login (`box.login`, or for Cline `box.loginModes`, of `kept` for that kind, with `box.loginKinds`): never a
  subscription, a shared login or a sign-in file. The gateway
  doesn't speak their APIs, so the key goes in their agents' environment (`keptLoginEnvironment` in
  `kept-logins.ts`, through the provider's `loginEnvironment`), and the agents' CLI calls the provider itself, on that
  provider's own egress part. On a split box the key crosses into the agents container only in its provider's own
  variable, for an agent or sign-in check on that provider (`keptLoginVariables`, `credentialsCrossing`); every other
  credential still may not. **This relaxes the gateway's rule as Cursor's and Antigravity's kept sign-ins do**: every
  agent on the box can read the key, so a prompt-injected agent could take it. Accepted because a box is one person's
  and the key is that person's own. Unlike those two, the key is a login Switch gave: withdrawing it restarts the
  agents without it, and Switch can take it back.
  - Junie's API key login can hold a JetBrains service account instead (AI Seats from JetBrains Console: a client
    id and secret, and a workspace other than the account's default), as JSON (`junie/service-account.ts` in
    agent-providers; the form's "JetBrains service account"). Its agents get `JUNIE_SERVICE_ACCOUNT_ID`,
    `JUNIE_SERVICE_ACCOUNT_SECRET` and `JUNIE_WORKSPACE_ID` with `JUNIE_API_KEY` blank, and those are the variables
    it crosses into a split box's agents container in (`loginVariableProbes`, which `keptLoginVariables` reads).
  - Cursor also takes an API key on a box, a person's own or a team service account's (Cursor reads both from
    `CURSOR_API_KEY`), kept the same way beside its browser sign-in, but only where the server's
    `additional_agent_providers` flag is on (`FLAGGED_LOGIN_KINDS`, `usableOnBox`): it is new on Switch Cloud for
    a provider every server offers. The given key wins over a kept browser sign-in, as `CURSOR_API_KEY` does for
    Cursor's CLI; Remove takes the key back first, and a second Remove signs the box out.
- A browser sign-in (`provider.login` with `method: "browser"`) runs for Claude Code, Codex, Cursor, Antigravity and
  Muse Code, and with `additional_agent_providers` on for GitHub Copilot, Qwen Code, Pi and Cline
  (`BOX_BROWSER_SIGN_IN` in `gateway-logins.ts`, from each runtime's `box.browserSignIn`). The sign-in CLI runs in
  the controller; on a split box it gets the
  controller's own proxy login (`SWITCH_CONTROLLER_GATEWAY_PROXY`) in every proxy variable (`HTTPS_PROXY`,
  `HTTP_PROXY` and `ALL_PROXY`, upper and lower case), as the plain proxy URL lets nothing out and each CLI reads
  another spelling. That CLI runs as the controller's user, which holds that login already.
  - Before the CLI starts, the controller asks that proxy for a tunnel to the provider's sign-in host
    (`SIGN_IN_PROXY_HOSTS`). Squid learns a new box's login only when its password file is next read, up to a
    minute after the box starts, and refuses it (407) until then. It takes the login a few seconds before the box's
    list of hosts, and refuses the host (403) in between. So the sign-in asks again every 5 seconds for up to
    2 minutes through either answer, reporting "Switch Cloud is still getting its network ready" as its progress,
    which the dashboard shows. A host still refused after the wait fails as a refusal, not as a box still starting.
    Any other refusal, or a proxy it can't reach, fails the sign-in at once.
  - Claude Code and Codex: the setup token or ChatGPT sign-in it ends with is kept sealed and goes through the
    provider gateway like a pasted one.
  - GitHub Copilot, with `additional_agent_providers` on: `copilot login --device-code` shows GitHub's page and a
    code, and ends with the OAuth token Copilot kept in a `COPILOT_HOME` of its own (`browser-sign-in.ts`). That token
    is sealed and given like a pasted one (`box.browserSignInLogin`), so it is a kept key as above, in the agents'
    `COPILOT_GITHUB_TOKEN`, withdrawn like any given login, and not a login the box keeps in files. The sign-in asks
    github.com for the device code and the token, which the agents never need: the hosted egress lists name it in
    `provider-copilot-sign-in`, on a split box's controller login only (`CONTROLLER_PROVIDER_PARTS`), as squid can't
    hold it to those paths. An unsplit box, whose one login is its agents' too, doesn't get it; there the proxy
    refuses the sign-in host and Copilot is given a pasted token, unless the box has the operator's `github` part.
  - Pi and Cline: a ChatGPT subscription. Neither has a sign-in without a browser on the machine, so the box runs
    Codex's (`codex login --device-auth`, `browserSignInCli` in plugins' `browser-sign-in.ts`), whose sign-in their
    own ChatGPT providers take, as they use Codex's OAuth client. It is kept sealed as Pi's or Cline's login, and the
    gateway holds and renews it as it does Codex's. Cline runs its `openai-codex` provider at the gateway's
    `/backend-api/codex` (its provider settings file, with no sign-in of Cline's own to renew), with the agent's
    token as `CLINE_API_KEY`. Pi reads the ChatGPT account from the token it sends and needs a JWT, so the Switch
    extension registers its `openai-codex` provider at `<gateway>/t/<token>/backend-api`
    (`SWITCH_PI_OPENAI_CODEX_BASE_URL`) with an unsigned placeholder token naming no account: the gateway finds the
    agent by the token in the path and sends the real sign-in. Pi compresses its request body with zstd, which the
    gateway passes on (`content-encoding`). Only a box offers this sign-in (`browserSignIn.cloudOnly`, switch-core's
    `cloud_only`); a person's own computer refuses it, as only the gateway can use what it ends with.
  - Cursor, Antigravity and Muse Code: their browser sign-ins read a login from their own files, so the gateway can't front
    those. The sign-in runs with a home of its own and their file store, and the files it writes (Cursor's
    `~/.config/cursor/auth.json`, with the account and team it chose (`authInfo`, put into the agents'
    `~/.cursor/cli-config.json` beside their other settings), agy's `~/.gemini/antigravity-cli/antigravity-oauth-token` and
    `~/.config/antigravity/credential-user-scope`, Muse Code's `~/.config/muse/auth.json`) are put in the agents' home (`kept-logins.ts`): `/data/home` on an
    unsplit box, and on a split box `/data/agents/home`, written by the launcher (`keep-login` order). Both are on
    the box's data volume, so the login outlives a restart and an automatic image update (which changes only the
    box's images, never its volumes). Switch holds nothing of it, so it is not a given login:
    the provider's check reads it like a login made on the machine (`auth_source: local`), and when it reads none
    the status says what that check said, never that no login was given. **These kept browser sign-ins deliberately
    relax the gateway's rule**: every agent on the box can read the real login, so a prompt-injected agent could
    take it. Accepted because a box is one person's. Withdrawing it from Switch is not possible, as Switch holds
    nothing to withdraw; a new sign-in replaces it.
  - Qwen Code, with `additional_agent_providers` on, and on a box only: its subscription sign-in ("Qwen Account with
    Subscription", Qwen OAuth for a Plus or Pro plan from chat.qwen.ai). Qwen Code 0.29.7 has no sign-in command, so
    the controller starts `qwen serve` on a loopback port with a bearer token and a home of its own, and drives its
    documented remote sign-in routes (`/auth/subscription/flows`, `qwen-sign-in.ts` in plugins): the page is
    chat.qwen.ai's, with the code in its address, and the sign-in ends with `~/.qwen/subscription_credentials.json`,
    kept in the agents' home like the files above. `qwen serve` goes through the proxy only with Node's own proxy
    support on (`NODE_USE_ENV_PROXY=1`, seen behind a logging proxy). Its sessions read that sign-in only when told
    to (`--auth-type qwen-subscription`), which they are where the box image sets `SWITCH_QWEN_KEPT_SUBSCRIPTION`, the
    file is there and Switch gave them no model provider key (`qwenAuthTypeArgs` in agent-providers). Qwen starts a
    session on it whether or not Qwen still takes it, so the check says signed in where the file holds a token and that
    the first answer confirms the plan; Qwen renews the token itself, in that file, and removes the file once Qwen
    refuses the renewal, after which the check reads signed out. The agents' CLI calls `api.qwen.ai` and
    `auth.qwen.ai` itself (the hosted egress lists' `provider-qwen`). As for the others above, the kept sign-in comes
    first: a model provider key or box model login is used only while there is none. On a machine of the person's
    own, Switch offers no Qwen browser sign-in: a session reads that login only where Qwen is set up for it, so the
    sign-in is made in Qwen itself.
  - Muse Code also takes a Meta API key (`META_API_KEY`, `api-key` login) with `additional_agent_providers` on.
    Unlike its browser sign-in, that key is fronted by the provider gateway (`loginModes: { 'api-key': 'gateway' }`):
    `login-check.ts` checks it against `api.meta.ai/muse-code/models` through the proxy before accepting it, the
    gateway holds the real key and forwards only Muse's inference and catalog routes to `api.meta.ai`, and
    `muse serve` is pointed at the gateway via `SWITCH_MUSE_BASE_URL` (`-c endpoint_transport.base_url=<url>`) with
    the agent's opaque token in `META_API_KEY`, so the real key never enters the agents container.
- Antigravity also takes a Vertex AI login, its own (`vertex`) or the box's Vertex AI model login, offered only to a
  box whose controller reports `provider.antigravity_vertex`, and with `additional_agent_providers` on a Gemini API
  key (`api-key`), to the same boxes. The gateway checks the key by listing the Gemini API's models, and sends agy's
  calls, in the same gateway mode, to `generativelanguage.googleapis.com` with the key in `x-goog-api-key`, keeping a
  slow stream alive there too; the Gemini API takes agy's calls as they are, Vertex AI's `labels` included, and serves
  every model of Switch's list. The rest of this item is said of the Vertex AI login. The gateway fronts it
  (`loginModes: { vertex: 'gateway' }`):
  agy runs in its enterprise gateway mode (`antigravity/gateway.ts` in agent-providers), with the gateway as
  `AGY_LLM_GATEWAY_URL`, the agent's opaque token as `AGY_LLM_GATEWAY_API_KEY`, the `genai` wire protocol, and the
  model list and tiers Switch sets (`ANTIGRAVITY_GATEWAY_MODELS`, checked with the agy the image pins,
  `ANTIGRAVITY_GATEWAY_CHECKED_WITH`, which `box-support.test.ts` holds to the image's `AGY_VERSION`). agy calls
  `/v1beta/models/<model>:streamGenerateContent?alt=sse`, which the gateway sends to the login's own project at
  location `global`, with a token minted from the login. Google serves its Gemini models at `global` only, so a login
  naming another location is refused, in words of its own. agy gives up on an answer whose headers have not come in
  60 seconds, and Vertex AI can take longer than that to start a long answer, so on that route alone the gateway
  answers `200 text/event-stream` after 45 seconds without the provider's headers and sends an SSE comment every 15
  seconds until the answer comes (`relayKeptAlive` in `provider-gateway.ts`). An error that comes after that is sent
  as an SSE event carrying an `error` object, as Gemini's own errors are: the provider's own error keeps its code
  there. A success the gateway can't pass on there (not a plain event stream, or compressed) ends with a 502 error
  event instead, and is counted and logged as the gateway's refusal. agy's web search is a non-streamed
  `:generateContent` grounded with Google Search, which Vertex AI serves at `global` (checked live with agy 1.5.21).
  In gateway mode agy has no Auto model; the person picks one from the list, and a model chosen before (a `-high`
  one) fails its session with the list it can choose from. Its environment names no project, so a login moved to
  another project is swapped under the same token, with no restart. The sign-in check sends one prompt of one output
  token to the utility model through the gateway, since minting a token says nothing of the login's Vertex AI roles.
  A Google sign-in kept on the box still wins, as agy's own check reads it first, and stays what agents use while
  its check can't tell (it timed out); Remove then takes back only the login Switch gave, and a second Remove signs
  the box out. A sign-out of Antigravity running on the box's Vertex AI model login is refused, saying it is removed
  under Model logins. When Google refuses the token exchange for any Vertex AI login (or OpenAI the renewal of a
  ChatGPT sign-in), the gateway answers 401 `credential_refused`, so the agent's failed turn has its login checked
  again; Google unreachable or failing stays a 502.
- OpenCode signs in with an OpenCode Go API key (OpenCode's subscription, provider `opencode-go`), given like any
  pasted key. The box checks it before it is used by asking opencode.ai for its usage (`login-check.ts`): a 401 says
  the key is wrong, a 403 that its account has no OpenCode Go subscription, each in words of its own. The gateway
  holds the key. OpenCode gets the gateway as its `opencode-go` provider's base URL (`OPENCODE_CONFIG_CONTENT`, Zen
  still off) and the agent's opaque token as that provider's key (`OPENCODE_AUTH_CONTENT`). OpenCode sends every
  model's calls to that one base URL with its SDK's own suffix and key header (`/chat/completions` and
  `/responses` with a bearer, `/messages` with `x-api-key`, `/models/<id>:streamGenerateContent` with
  `x-goog-api-key`), and the gateway sends each to its own path under `https://opencode.ai/inference/go` with the
  real key in that header, passing on OpenCode's `x-opencode-*` headers. Any other path is refused. OpenCode picks
  its default model from OpenCode Go, its only signed-in provider. With `additional_agent_providers` on, Pi takes an
  OpenCode Go key too (`api-key`, its `opencode-go` provider): it gets the gateway as that provider's base URL
  (`SWITCH_PI_OPENCODE_GO_BASE_URL`, which the Switch extension registers) and the agent's token as
  `OPENCODE_API_KEY`, and calls the same routes, its Anthropic SDK's at `/v1/messages`.
- A ChatGPT sign-in (Codex's from a browser or a pasted sign-in file, Pi's and Cline's from a browser, or OpenCode's,
  the `openai` entry of its `auth.json`, given before OpenCode Go replaced it on a box) is held by the gateway
  (`chatgpt-tokens.ts`), which
  renews the access token before it expires and once when the backend refuses it, one refresh at a time for every
  agent, and keeps each rotation with Switch, sealed again, in place of the revision it came from. It is held per
  person who gave the login (`sealed_by`), and the gateway fronts a login only for agents whose owner (`owner_id` in
  the assignment) is that person; Switch keeps a rotation only over that person's own login. Every login and agent on
  a box is its one owner's today (Core places agents and takes logins only on the caller's own controllers, and a
  box is one person's box in one workspace), so this is a check, not a split that happens. The same person's box in
  another workspace is another controller: a login given to one is never seen by the other. Codex reads its
  base URL from configuration only, so a gateway-backed Codex login reaches its sessions as a `switch_gateway`
  provider in their configuration plus the agent's token in `OPENAI_API_KEY`; a split box's sign-in check of it is
  answered by the gateway, as Codex's own check can't carry that configuration. OpenCode reaches it through its
  environment: `OPENCODE_AUTH_CONTENT` holds a ChatGPT sign-in whose access token is the agent's opaque token and
  which never expires (so OpenCode never renews it itself), and `OPENCODE_CONFIG_CONTENT` sets its `openai`
  provider's base URL to the gateway's `/backend-api/codex`. A split box lets that variable into the agents
  container only as the gateway gives it, around a gateway token (`credentialsCrossing`). This is OpenCode 1
  (`opencode-ai`), which the box image carries: OpenCode 2 keeps its sign-in in a database, reads no
  `OPENCODE_AUTH_CONTENT`, and signs in with other arguments. The box image turns OpenCode's own free backend (OpenCode Zen) off
  in `OPENCODE_CONFIG_CONTENT`, and so does the gateway's: otherwise OpenCode's sign-in check reads signed in with no
  login, and the box never takes up the ChatGPT sign-in it is given.
- Agent secrets (a person's own secrets given to an agent) are sealed to the box's machine key, which the controller
  keeps on its own volume, and the controller reports `agent.secrets`. On an unsplit box the agent host runs in the
  controller and is handed the opener. On a split box the host asks the controller over its hub (`open_secret`,
  answered `secret`): the controller opens it for the agent the hub connection is signed for, only after the
  host's ticketed hello, and the key never reaches the agents container. The controller names itself in each
  host's credentials (`SWITCH_CONTROLLER_ID`, carried by the launch order), and the launcher removes earlier
  sessions' secret files at its first launch, when none of them can be live. **A grant controls delivery, not
  isolation**: every agent on a box runs as the same OS user, so any of them can read another's secret files and
  the environment of its processes. Accepted because a box is one person's, and the secrets are that person's own.
- Updates come only from rolling the box image, which is pinned by digest: a box runs `--updated-by-console`, and
  Switch sends such a controller no release.

## Known risks

- Posts held while Switch is away rely on Switch honouring the post's resend key (`X-Switch-Client-Txn-Id`). Every
  Switch that runs hosted agents v2 does.
- Each provider's own variables in the controller's environment reach every agent (`PROVIDER_ENV_VARS`), so a box
  controller's environment must hold only what is meant for its agents.
- A ChatGPT sign-in needs the gateway's way out to reach `chatgpt.com` and `auth.openai.com`. The hosted
  egress lists' `ai-providers` part names both, with the other hosts the gateway calls and Claude Code's sign-in
  host (`platform.claude.com`), and a split box gives that part to the controller's login only. It names the Bedrock,
  Bedrock Mantle and Vertex AI hosts of each region in `cloud-regions.ts`, and a test holds the two equal. Lists made
  anywhere else must name them for the controller's login too.
- Copilot, Droid, Cline and Junie, on their vendor's own key, call their providers themselves too, with the person's
  key in the agents' environment. Each has a part of its own in the hosted egress lists (`provider-copilot` and the others), on for
  every box where the egress-lists deployment names `additional_agent_providers` in `FEATURE_FLAGS_ENABLED` (as
  switch-core's own list does), and for none otherwise. Their hosts are taken from each CLI's pinned build and the vendors' own
  allow-lists, not watched on a live box; one a CLI reaches beyond those would be refused.
- Qwen Code on its kept subscription sign-in calls Qwen itself too, from the agents (`provider-qwen`, on with the
  flagged providers): its hosts were watched with 0.29.7 behind a logging proxy, for a sign-in and one refused turn
  only, not with a real subscription.
- A Copilot token made in a GHE.com tenant is given with the tenant's host (the form's GHE.com host field), and Copilot
  signs in there through `COPILOT_GH_HOST`. Its CLI then calls the tenant's API and Copilot API
  (`api.<tenant>.ghe.com`, `copilot-api.<tenant>.ghe.com`), which no part names: the box's controller reports them
  (`machine.login_hosts`, `keptLoginHosts`) while it holds that login, Core lists them on the box's machine, the box
  scaler writes them into `egress-login-hosts`, and the egress lists let that box's agents through to those two hosts
  alone. Each step takes only those two shapes. They reach squid a minute or so after the login is given, so a check
  right after it may find the tenant refused; Recheck then signs in.
- Cursor and Antigravity call their providers themselves, from the agents, with the real login on the box (see
  above). The `provider-clis` part names their hosts for every box's agents (and so for the controller, which runs
  their sign-in); a host Cursor's server names for its agent stream beyond those listed would be refused.
