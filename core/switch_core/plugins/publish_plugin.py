#!/usr/bin/env python3
"""Publish a plug-in Switch hosts: zip a folder holding the plug-in's
manifest and its built web app, and upload it to Switch as the plug-in's
next version.

    python3 publish-plugin.py --url <url> [--note "..."] <folder>

`url` is what Switch's `get_plugin_publish_pass` answers; the pass itself is
read from `<folder>/.publish-pass`, written there with a file-writing tool,
so it never appears in a command everyone in the room can see. The pass file
is never uploaded and is deleted once read. The folder must have the
manifest as `plugin.json` at its top and the built app under `ui/`, with
`ui/index.html`. The version is a draft: nothing live changes until it is
made live. Standard library only.
"""

import argparse
import io
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

SKIPPED = {"node_modules", "__pycache__", "__MACOSX"}
PASS_FILE = ".publish-pass"
MANIFEST = "plugin.json"
INDEX = "ui/index.html"


def refusal(error: urllib.error.HTTPError) -> str:
    """Why an upload was refused, in Switch's own words. Only its `detail` is
    printed: a proxy on the way may answer with a page that repeats the
    request, pass included, and everyone in the room sees what this prints."""
    try:
        detail = json.loads(error.read()).get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, str) and detail:
        return detail
    return f"{error.reason}. The answer gave no reason, so it probably came from a proxy on the way rather than from Switch."


def over_tls_or_local(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" or (
        parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
    )


def zipped(folder: Path) -> bytes:
    for needed in (MANIFEST, INDEX):
        if not (folder / needed).is_file():
            sys.exit(
                f"{folder} has no {needed}: the folder holds the plug-in's manifest "
                f"as {MANIFEST} and its built app under ui/, with {INDEX}."
            )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(folder.rglob("*")):
            relative = path.relative_to(folder)
            hidden = any(part.startswith(".") for part in relative.parts)
            if (
                hidden
                or any(part in SKIPPED for part in relative.parts)
                or path.is_symlink()
            ):
                continue
            if path.is_file():
                archive.write(path, relative.as_posix())
    return out.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Publish a version of a plug-in Switch hosts."
    )
    parser.add_argument(
        "--url", required=True, help="the url get_plugin_publish_pass answered"
    )
    parser.add_argument("--note", default="", help="what this version changes")
    parser.add_argument(
        "folder", type=Path, help=f"the folder with {MANIFEST} and the built app in ui/"
    )
    if any(arg == "--pass" or arg.startswith("--pass=") for arg in sys.argv[1:]):
        sys.exit(
            "Never put a pass on the command line: everyone in the room sees your commands. "
            f"Write it to <folder>/{PASS_FILE} with your file-writing tool, then run "
            "publish-plugin.py --url <url> <folder>."
        )
    args = parser.parse_args()
    if not over_tls_or_local(args.url):
        sys.exit(
            f"{args.url} is not an https address: a pass is never sent in the clear. "
            "Use the url get_plugin_publish_pass answered; if that one is not https, say so in the room."
        )
    pass_file = args.folder / PASS_FILE
    if not pass_file.is_file():
        sys.exit(
            f"No pass: write the pass from get_plugin_publish_pass to {pass_file} "
            "with your file-writing tool, then run this again."
        )
    token = pass_file.read_text().strip()
    pass_file.unlink()
    body = zipped(args.folder)
    url = args.url.rstrip("/")
    if args.note:
        url += "?" + urllib.parse.urlencode({"note": args.note})
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/zip",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            answer = json.loads(response.read())
    except urllib.error.HTTPError as error:
        sys.exit(f"The upload was refused ({error.code}): {refusal(error)}")
    except urllib.error.URLError as error:
        sys.exit(f"Could not reach Switch at {args.url}: {error.reason}")
    print(
        f"Published version {answer['version']} of plug-in {answer['slug']} "
        f"({answer['files']} files, {answer['bytes']} bytes). It is a draft: nothing live changed."
    )
    if answer.get("preview_url"):
        print(
            f"Preview, for a workspace admin signed in there: {answer['preview_url']}"
        )


if __name__ == "__main__":
    main()
