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

The box cluster's own settings and manifests (the EKS add-on values, the `switch-box` priority class, the namespaces,
policies and services) live in the deployment repository, which applies them and checks them against this
repository's operator through `deploy/hosted/contract/`.
