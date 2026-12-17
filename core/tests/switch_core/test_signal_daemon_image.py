"""What the switch-signal-cli image and its compose services promise.

The image (deploy/shared_resources/signal-cli) runs signal-cli behind a token
proxy for the official Signal app. Nothing in switch-core runs it, so these pin
the promises its docs make, read from the files themselves: that a stopped
daemon is started again under compose, that signal-cli's log masks the numbers
and ids it names, that the probes' /healthz is answered by signal-cli rather
than by the proxy alone, and that a build for any platform but linux/amd64 is
refused. And that a pull request changing only these files still runs them,
or only the Signal docs, whose runbook headings test_signal_upkeep.py reads.
"""

import re
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[3]
_IMAGE = _ROOT / "deploy/shared_resources/signal-cli"
_IMAGE_FILES = ("Caddyfile", "Dockerfile", "entrypoint.sh")
_COMPOSE = _ROOT / "deploy/local"
_COMPOSE_FILES = ("docker-compose.yml", "standalone-docker-compose.yml")
_SIGNAL_DOCS = _ROOT / "docs/messaging-platforms/signal.md"


def _caddy_block(caddyfile: str, opener: str) -> str:
    """The body of the block that `opener` begins, braces balanced."""
    start = caddyfile.index(opener + " {") + len(opener) + 2
    depth = 1
    for at in range(start, len(caddyfile)):
        if caddyfile[at] == "{":
            depth += 1
        elif caddyfile[at] == "}":
            depth -= 1
            if depth == 0:
                return caddyfile[start:at]
    raise AssertionError(f"`{opener}` is never closed")


def test_compose_starts_a_stopped_daemon_again() -> None:
    """The entrypoint exits when signal-cli or the proxy stops, running out of
    heap included, so that the container is started again."""
    for name in _COMPOSE_FILES:
        compose = yaml.safe_load((_COMPOSE / name).read_text())
        assert compose["services"]["signal"].get("restart") == "unless-stopped", name


def test_signal_cli_masks_numbers_and_ids_in_its_log() -> None:
    entrypoint = (_IMAGE / "entrypoint.sh").read_text()
    command = re.search(
        r"^env -u SIGNAL_CLI_TOKEN signal-cli (?P<globals>.*?)\bdaemon\b",
        entrypoint,
        re.MULTILINE | re.DOTALL,
    )
    assert command, "the entrypoint no longer starts signal-cli's daemon"
    # A global option, so it has to come before the `daemon` command.
    assert "--scrub-log" in command["globals"].split()


def test_healthz_is_answered_by_signal_cli() -> None:
    caddyfile = (_IMAGE / "Caddyfile").read_text()
    health = _caddy_block(caddyfile, "handle /healthz")
    assert "respond" not in health
    assert re.search(r"^\s*rewrite \* /api/v1/check\s*$", health, re.MULTILINE)
    assert re.search(r"^\s*reverse_proxy 127\.0\.0\.1:7583\b", health, re.MULTILINE)


def test_the_proxys_error_log_leaves_out_the_account() -> None:
    caddyfile = (_IMAGE / "Caddyfile").read_text()
    log = _caddy_block(caddyfile, "log")
    assert "request>uri query" in log
    assert re.search(r"^\s*delete account\s*$", log, re.MULTILINE)


def test_a_build_for_another_platform_is_refused() -> None:
    dockerfile = (_IMAGE / "Dockerfile").read_text()
    first_stage = dockerfile.split("\nFROM ", 2)[1]
    assert "ARG TARGETARCH" in first_stage
    assert re.search(r'if \[ "\$TARGETARCH" != amd64 \]; then', first_stage)


def _glob(pattern: str) -> re.Pattern[str]:
    """A paths-filter glob: `**` crosses directories, `*` does not."""
    parts = (re.escape(part).replace(r"\*", "[^/]*") for part in pattern.split("**"))
    return re.compile(".*".join(parts))


def _flat(entries: list[object]) -> list[str]:
    return [
        path
        for entry in entries
        for path in (_flat(entry) if isinstance(entry, list) else [str(entry)])
    ]


def test_a_change_to_these_files_alone_runs_these_tests() -> None:
    """PR CI runs core/tests only when a path in its `backend` filter
    changes, so every file read here has to be one of them, and so does the
    Signal docs page that test_signal_upkeep.py reads."""
    workflow = yaml.safe_load((_ROOT / ".github/workflows/pr-ci.yml").read_text())
    [step] = [
        s for s in workflow["jobs"]["changes"]["steps"] if s.get("id") == "filter"
    ]
    backend = _flat(yaml.safe_load(step["with"]["filters"])["backend"])
    read = [
        *(_IMAGE / name for name in _IMAGE_FILES),
        *(_COMPOSE / name for name in _COMPOSE_FILES),
        _SIGNAL_DOCS,
    ]
    for path in read:
        relative = path.relative_to(_ROOT).as_posix()
        assert path.is_file(), relative
        assert any(_glob(p).fullmatch(relative) for p in backend), relative
