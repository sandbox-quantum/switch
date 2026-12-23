# The box image

This folder builds the box image from this repository's packages: `build.sh` packs the controller (or takes a package
packed earlier) and builds the image on `Dockerfile`, with `entrypoint.sh` as its entrypoint.
`Dockerfile.controller-update` builds the controller update image. `../../build-push-images.sh` builds and pushes
both v2 images from a clean checkout and prints their digests.

The image carries the five provider CLIs a box offers, root-owned under `/opt/switch/providers`, each pinned by an
`ARG` in `Dockerfile`: Claude Code (`@anthropic-ai/claude-code`), Codex (`@openai/codex`) and OpenCode 1
(`opencode-ai`) from npm, Cursor's `agent` from its release tarball, and Google's Antigravity CLI `agy` from its
release binary. The two tarballs are checked against pinned checksums for each architecture: take a new version's
from Cursor's installer (`https://cursor.com/install` names the version) and from agy's release manifest, which its
installer (`https://antigravity.google/cli/install.sh`) reads. The CLIs' own updaters are off (`DISABLE_AUTOUPDATER`,
`OPENCODE_DISABLE_AUTOUPDATE`, `AGY_CLI_DISABLE_AUTO_UPDATE`); Cursor's runs only in its interactive chat, which a box
never starts.

A new `agy` also needs Antigravity's Vertex AI model list checked again (`ANTIGRAVITY_GATEWAY_MODELS` in
`console/packages/agent-providers/src/antigravity/gateway.ts`, which `box-support.test.ts` holds to `AGY_VERSION`):
run the new build in its gateway mode against a Vertex AI project, through the box's gateway, and keep only the models
that answer and call tools. Check too that it still calls only `streamGenerateContent` there, and still gives up on an
answer at 60 seconds, which the gateway's keepalive is set against.

It also carries the flagged providers Switch Cloud runs, at the version Switch Console's Install puts on a device (each
plugin's pin, which `agent-controller/src/box/box-support.test.ts` holds the `ARG`s to): GitHub Copilot
(`@github/copilot`), Factory Droid (`@factory/cli`), Cline (`cline`), Qwen Code (`@qwen-code/qwen-code`) and Pi
(`@earendil-works/pi-coding-agent`) from npm, Goose from its release tarball and Junie from its release archive, both
checked against pinned checksums (Goose's from its GitHub release; Junie's from the update feed its installer reads,
`https://raw.githubusercontent.com/jetbrains-junie/junie/main/update-info.jsonl`). Their own update checks are off in
the image's `ENV`, as each runtime's `selfUpdateOffEnv`, which the same test holds, and so are Qwen Code's usage
statistics (`QWEN_USAGE_STATISTICS_ENABLED=false`), which also stops its models.dev catalogue refresh: the egress would
refuse both, and with it off Qwen calls only its model endpoint. `SWITCH_QWEN_KEPT_SUBSCRIPTION=1` lets Qwen's
sessions run on the Qwen subscription sign-in the box keeps in the agents' home, where they are given no model provider
key (`agent-controller/src/box/BOX-MODE.md`). `junie` is a small wrapper that
keeps Junie's state in the agents' home (`JUNIE_HOME`): Junie otherwise follows the home `/etc/passwd` names, not
`$HOME`. Pi is installed without its packages' install scripts, as Switch Console installs it. Mistral Vibe
(`mistral-vibe` from PyPI) is installed with `uv tool install` on the image's own Python 3, with the uv release Switch
Console's Install uses, taken from uv's GitHub release and checked against its published checksum; uv itself is not
kept. Its telemetry, and with it the crash reports it sends to Mistral, is off (`VIBE_ENABLE_TELEMETRY=false`), as
its sessions have it. DeepSeek Harness (`@deepseek-ai/dsh`) is installed from npm with the install scripts its plugin
allows run (`DSH_ALLOW_SCRIPTS`: its process helper, node-pty, koffi and two more, without which it installs but cannot
run commands), after the build checks the image's Node is at least the one its release asks for (`DSH_MIN_NODE`, which
the same test holds to the runtime's); its telemetry is off (`DSH_TELEMETRY_DISABLED=1`). Hermes Agent is installed by
Nous Research's own installer, taken at the pinned commit and checked against its checksum, into `/opt` (its checkout
in `hermes/app`, the Python, tools and locked dependency environment it prepares in `hermes/home`, with the Anthropic
and Bedrock extras it would otherwise install at first use). `hermes` is a wrapper that runs that environment
directly and names Hermes' install state per Hermes home (`HERMES_INSTALL_STATE_DIR`), so starting it on an agent's
own home never builds another environment; what only an install or an update needs (git history, node modules,
caches, ffmpeg) is left out. Kiro stays out. The flagged providers before Mistral Vibe added about 780 MB to the image
(arm64: 806 MB before, 1.59 GB after, as `docker image inspect` sizes it); Mistral Vibe, DeepSeek Harness and Hermes add
about 2.7 GB more on disk (arm64, `du`: 0.44 GB, 1.3 GB and 0.99 GB). They are switch-core's flagged providers (`additional_agent_providers`): a box
offers, checks and runs one only once its server's status answer names it among the providers its flags offer
(`offered_providers`, read by the controller's `offeredOnBox`), and the egress lists let its agents reach their hosts
only where the egress-lists deployment names the flag in `FEATURE_FLAGS_ENABLED`. With the flag off the CLIs sit in
the image unused.

The box cluster's own settings and manifests (the EKS add-on values, the `switch-box` priority class, the namespaces,
policies and services) live in the deployment repository, which applies them and checks them against this
repository's operator through `deploy/hosted/contract/`.
