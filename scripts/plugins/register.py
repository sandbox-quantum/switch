#!/usr/bin/env python3
"""Install a plug-in in a local Switch, as a workspace admin.

    python3 scripts/plugins/register.py --switch http://127.0.0.1:8000 \\
        --email admin@switch.local --password ... --manifest plugin.json

The manifest is what `POST /gateway/plugins` takes: a slug, a name and the
parts it has, every one optional (`core/switch_core/plugins/bundle.py`):

    {"slug": "...", "name": "...", "description": "...",
     "items": {"baseUrl": "http://...", "types": [...]},
     "screens": {"urls": ["http://localhost:5174/"]},
     "rooms": {"kinds": ["..."], "actions": [...]},
     "agents": [{"key": "...", "description": "...", "instructions": "..."}],
     "settings": {}}

Signs in with the password, installs the plug-in in the admin's workspace and
prints, one per line, `PLUGIN_ID=...` and `PLUGIN_SLUG=...` for the store's
own configuration, and `PLUGIN_SECRET=...` when this install made the secret
its store shares with Switch, shown this once. A plug-in already installed
under the slug is refused unless `--replace` is given, which changes it to the
manifest (`PUT /gateway/plugins/{slug}`): it keeps its id, its secret and the
items it keeps in rooms.

An agent of the manifest may name `instructionsFile` instead of
`instructions`: a file, relative to the manifest, whose text this script puts
in as its instructions, so long instructions stay a file of their own.

Standard library only, so it runs wherever Python does.
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


class Refused(Exception):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body

    @property
    def code(self) -> str | None:
        try:
            detail = json.loads(self.body).get("detail")
        except ValueError:
            return None
        return detail.get("code") if isinstance(detail, dict) else None


def _call(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    body: dict[str, Any] | None = None,
) -> Any:
    request = urllib.request.Request(
        url,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with opener.open(request) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        raise Refused(error.code, error.read().decode(errors="replace")) from None
    return json.loads(raw) if raw else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--switch", required=True, help="e.g. http://127.0.0.1:8000")
    parser.add_argument("--email", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--manifest", required=True, help="path to the manifest JSON")
    parser.add_argument(
        "--replace",
        action="store_true",
        help="change a plug-in already installed under the slug to the manifest",
    )
    args = parser.parse_args()

    manifest_path = Path(args.manifest)
    manifest_dir = manifest_path.parent.resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for agent in manifest.get("agents", []):
        if "instructionsFile" in agent:
            instructions_file = agent.pop("instructionsFile")
            if (
                not isinstance(instructions_file, str)
                or not instructions_file
                or "\x00" in instructions_file
                or "\\" in instructions_file
                or Path(instructions_file).is_absolute()
                or ".." in Path(instructions_file).parts
            ):
                print(
                    f"instructionsFile {instructions_file!r} must be a relative path under {manifest_path.parent}.",
                    file=sys.stderr,
                )
                return 2
            source = (manifest_dir / instructions_file).resolve()
            if not source.is_relative_to(manifest_dir) or source == manifest_dir:
                print(
                    f"instructionsFile {instructions_file!r} must be a relative path under {manifest_path.parent}.",
                    file=sys.stderr,
                )
                return 2
            if not source.is_file():
                print(
                    f"instructionsFile {instructions_file!r} is not a file under {manifest_path.parent}.",
                    file=sys.stderr,
                )
                return 2
            agent["instructions"] = source.read_text(encoding="utf-8")
    slug = manifest.get("slug")
    if not isinstance(slug, str):
        print(f"{args.manifest} has no slug.", file=sys.stderr)
        return 2

    gateway = args.switch.rstrip("/") + "/gateway"
    # No Origin, Referer or Sec-Fetch-Site: the gateway's origin check lets a
    # request with none of the three through, as it does Switch Console's.
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
    )
    try:
        _call(
            opener,
            "POST",
            f"{gateway}/auth/login",
            {"email": args.email, "password": args.password},
        )
        try:
            installed = _call(opener, "POST", f"{gateway}/plugins", manifest)
        except Refused as refusal:
            if refusal.code != "PLUGIN_EXISTS":
                raise
            if not args.replace:
                print(
                    f"A plug-in {slug!r} is already installed. Run again with "
                    "--replace to change it to this manifest; it keeps its id, "
                    "its secret and its items.",
                    file=sys.stderr,
                )
                return 1
            installed = _call(opener, "PUT", f"{gateway}/plugins/{slug}", manifest)
    except Refused as refusal:
        print(f"Switch refused: {refusal}", file=sys.stderr)
        return 1
    except urllib.error.URLError as error:
        print(f"Could not reach {args.switch}: {error.reason}", file=sys.stderr)
        return 1

    print(f"PLUGIN_ID={installed['plugin']['pluginId']}")
    print(f"PLUGIN_SLUG={installed['plugin']['slug']}")
    if installed["secret"] is not None:
        print(f"PLUGIN_SECRET={installed['secret']}")
    elif installed["plugin"]["store"] is not None:
        print(
            "Its store keeps the secret it already had.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
