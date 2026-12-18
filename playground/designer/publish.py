#!/usr/bin/env python3
"""Publish a design: zip a folder holding a built page and upload it to the
design store as the item's next version.

    python3 publish.py --url <url> --pass <pass> <folder>

`url` and `pass` are what Switch's `get_item_pass` answers for the room's
design item with access "write". The folder must have an index.html at its
top. Standard library only.
"""

import argparse
import base64
import io
import json
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

SKIPPED = {".git", "node_modules", ".DS_Store", "__pycache__"}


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


def zipped(folder: Path) -> bytes:
    if not (folder / "index.html").is_file():
        sys.exit(f"{folder} has no index.html at its top.")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(folder.rglob("*")):
            relative = path.relative_to(folder)
            if any(part in SKIPPED for part in relative.parts) or path.is_symlink():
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
        "--pass", dest="token", required=True, help="a write pass from get_item_pass"
    )
    parser.add_argument("folder", type=Path, help="the folder with the built page")
    args = parser.parse_args()
    body = zipped(args.folder)
    request = urllib.request.Request(
        f"{args.url.rstrip('/')}/items/{item_ref(args.token)}/versions",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {args.token}",
            "Content-Type": "application/zip",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            answer = json.loads(response.read())
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        sys.exit(f"The design store refused the upload ({error.code}): {detail}")
    except urllib.error.URLError as error:
        sys.exit(f"Could not reach the design store at {args.url}: {error.reason}")
    print(
        f"Published version {answer['version']} ({answer['files']} files, {answer['bytes']} bytes)."
    )


if __name__ == "__main__":
    main()
