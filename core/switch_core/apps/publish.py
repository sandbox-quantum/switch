#!/usr/bin/env python3
"""Publish a design: zip a folder holding a built page and upload it to the
design store as the item's next version.

    python3 publish.py --url <url> [--pass-file <file>] <folder>

`url` is what Switch's `get_item_pass` answers for the room's design item
with access "write". Give the pass with `--pass-file <file>` (reused across
publishes while the five-minute pass is still valid, never deleted) or write
it to `<folder>/.publish-pass` (never uploaded and deleted once read), using a
file-writing tool so it never appears in a command everyone in the room can
see. The folder must have an index.html at its top. Standard library only.
"""

import argparse
import base64
import io
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

SKIPPED = {"node_modules", "__pycache__"}
PASS_FILE = ".publish-pass"


def item_ref(token: str) -> str:
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        sys.exit("That is not a pass from Switch: ask get_item_pass for one.")
    payload = json.loads(
        base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
    )
    if payload.get("access") != "write":
        sys.exit('That pass is for reading: ask get_item_pass with access "write".')
    return payload["ref"]


def refusal(error: urllib.error.HTTPError) -> str:
    """Why an upload was refused, in the store's or Switch's own words. Only
    their `detail` is printed: a proxy on the way may answer with a page that
    repeats the request, pass included, and everyone in the room sees what
    this prints."""
    try:
        detail = json.loads(error.read()).get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, str) and detail:
        return detail
    return f"{error.reason}. The answer gave no reason, so it probably came from a proxy on the way rather than from Switch or the store."


def over_tls_or_local(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" or (
        parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
    )


def zipped(folder: Path) -> bytes:
    if not (folder / "index.html").is_file():
        sys.exit(f"{folder} has no index.html at its top.")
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
        description="Publish a design to the design store."
    )
    parser.add_argument("--url", required=True, help="the url get_item_pass answered")
    parser.add_argument(
        "--pass-file",
        type=Path,
        default=None,
        help=(
            "a file holding the write pass (kept for reuse until it expires); "
            f"defaults to <folder>/{PASS_FILE}, which is deleted once read"
        ),
    )
    parser.add_argument("folder", type=Path, help="the folder with the built page")
    if any(arg == "--pass" or arg.startswith("--pass=") for arg in sys.argv[1:]):
        sys.exit(
            "Never put a pass on the command line: everyone in the room sees your commands. "
            "Write it to a file with your file-writing tool and pass --pass-file <file> "
            f"(or write <folder>/{PASS_FILE}), then run publish.py --url <url> <folder>."
        )
    args = parser.parse_args()
    if not over_tls_or_local(args.url):
        sys.exit(
            f"{args.url} is not an https address: a pass is never sent in the clear. "
            "Use the url get_item_pass answered; if that one is not https, say so in the room."
        )
    explicit_pass_file = args.pass_file is not None
    pass_file = args.pass_file if explicit_pass_file else args.folder / PASS_FILE
    if not pass_file.is_file():
        sys.exit(
            f'No pass: write the pass from get_item_pass (access "write") to {pass_file} '
            "with your file-writing tool, then run this again."
        )
    token = pass_file.read_text().strip()
    if not explicit_pass_file:
        pass_file.unlink()
    body = zipped(args.folder)
    request = urllib.request.Request(
        f"{args.url.rstrip('/')}/items/{item_ref(token)}/versions",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/zip",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            answer = json.loads(response.read())
    except urllib.error.HTTPError as error:
        sys.exit(f"The upload was refused ({error.code}): {refusal(error)}")
    except urllib.error.URLError as error:
        sys.exit(f"Could not reach the design store at {args.url}: {error.reason}")
    print(
        f"Published version {answer['version']} ({answer['files']} files, {answer['bytes']} bytes)."
    )


if __name__ == "__main__":
    main()
