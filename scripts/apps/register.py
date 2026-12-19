#!/usr/bin/env python3
"""Install an app in a local Switch, as a workspace admin.

    python3 scripts/apps/register.py --switch http://127.0.0.1:8000 \\
        --email admin@switch.local --password ... --manifest app.json

The manifest is what `POST /gateway/apps` takes:

    {"slug": "...", "name": "...", "urls": ["http://localhost:5174/"],
     "roomKinds": ["..."], "plugins": ["..."], "settings": {},
     "actions": [{"name": "...", "title": "...", "agentsMayRun": true,
                  "template": {"version": 2, ...}}]}

Signs in with the password and installs the app in the admin's workspace; an
app already installed under the slug is replaced with the manifest
(`PUT /gateway/apps/{slug}`). The plugins the app names must be registered
first (`just plugin-register`). Prints the app as Switch now has it.

Standard library only, so it runs wherever Python does.
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import sys
import urllib.error
import urllib.request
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
    args = parser.parse_args()

    with open(args.manifest, encoding="utf-8") as handle:
        manifest = json.load(handle)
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
            installed = _call(opener, "POST", f"{gateway}/apps", manifest)
        except Refused as refusal:
            if refusal.code != "APP_EXISTS":
                raise
            installed = _call(opener, "PUT", f"{gateway}/apps/{slug}", manifest)
    except Refused as refusal:
        print(f"Switch refused: {refusal}", file=sys.stderr)
        return 1
    except urllib.error.URLError as error:
        print(f"Could not reach {args.switch}: {error.reason}", file=sys.stderr)
        return 1

    print(json.dumps(installed, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
