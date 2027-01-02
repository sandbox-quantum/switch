#!/usr/bin/env python3
"""Work with the files of an item that holds files: list them, upload one,
download one, delete one.

    python3 files.py --url <url> --pass-file <file> list
    python3 files.py --url <url> --pass-file <file> upload <local file> [--as <path>] [--label name=value ...] [--type <media type>]
    python3 files.py --url <url> --pass-file <file> download <path> [--to <local file>]
    python3 files.py --url <url> --pass-file <file> delete <path>

`url` is what Switch's `get_item_pass` answers for the item; the pass itself
is read from `--pass-file`, written there with a file-writing tool, so it
never appears in a command everyone in the room can see. Listing and
downloading take a pass for "read"; uploading and deleting one for "write".
A pass lasts five minutes: ask for a new one when it is refused as expired.

A file's `path` is its place within the item (`clips/intro.mp4`). Uploading
to a path that has a file replaces it. Labels are free `name=value` pairs
the item's instructions give meaning to. Standard library only.
"""

import argparse
import base64
import json
import mimetypes
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TIMEOUT_SECONDS = 60
# Sending or fetching a large file may take long.
TRANSFER_TIMEOUT_SECONDS = 3600


def claims_of(token: str) -> dict:
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        sys.exit("That is not a pass from Switch: ask get_item_pass for one.")
    return json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))


def refusal(error: urllib.error.HTTPError) -> str:
    """Why a request was refused, in Switch's own words. Only its `detail` is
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


def call(method: str, url: str, token: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(
        url,
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        sys.exit(f"Refused ({error.code}): {refusal(error)}")
    except urllib.error.URLError as error:
        sys.exit(f"Could not reach the store at {url.split('?')[0]}: {error.reason}")
    return json.loads(raw) if raw else {}


def labels_of(pairs: list[str]) -> dict:
    labels = {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or not name:
            sys.exit(f"A label is name=value; got {pair!r}.")
        labels[name] = value
    return labels


def upload(store: str, token: str, ref: str, args: argparse.Namespace) -> None:
    local = Path(args.file)
    if not local.is_file():
        sys.exit(f"{local} is not a file.")
    path = args.path or local.name
    size = local.stat().st_size
    started = call(
        "POST",
        f"{store}/items/{ref}/uploads",
        token,
        {
            "path": path,
            "size": size,
            "contentType": args.type or mimetypes.guess_type(local.name)[0],
            "labels": labels_of(args.label),
        },
    )
    # Relative when the bytes go to Switch itself, a signed link to the
    # object store otherwise.
    target = urllib.parse.urljoin(f"{store}/", started["url"])
    if not over_tls_or_local(target):
        sys.exit(
            "The upload's address is not https; a file is never sent in the clear."
        )
    with local.open("rb") as handle:
        request = urllib.request.Request(
            target,
            data=handle,
            method=started["method"],
            headers={**started["headers"], "Content-Length": str(size)},
        )
        try:
            with urllib.request.urlopen(request, timeout=TRANSFER_TIMEOUT_SECONDS):
                pass
        except urllib.error.HTTPError as error:
            # A signed link is a secret for an hour: never print it.
            sys.exit(f"Sending the file's bytes was refused ({error.code}).")
        except urllib.error.URLError as error:
            sys.exit(f"Could not send the file's bytes: {error.reason}")
    done = call(
        "POST", f"{store}/items/{ref}/uploads/{started['upload']}/complete", token
    )
    print(f"Uploaded {done['path']} ({done['size']} bytes).")


def download(store: str, token: str, args: argparse.Namespace) -> None:
    target = Path(args.to or Path(args.path).name)
    quoted = urllib.parse.quote(args.path)
    request = urllib.request.Request(f"{store}/file/{token}/{quoted}?download=1")
    try:
        with (
            urllib.request.urlopen(
                request, timeout=TRANSFER_TIMEOUT_SECONDS
            ) as response,
            target.open("wb") as out,
        ):
            shutil.copyfileobj(response, out)
    except urllib.error.HTTPError as error:
        sys.exit(f"Refused ({error.code}): {refusal(error)}")
    except urllib.error.URLError as error:
        sys.exit(f"Could not fetch the file: {error.reason}")
    print(f"Downloaded {args.path} to {target} ({target.stat().st_size} bytes).")


def main() -> None:
    parser = argparse.ArgumentParser(description="Work with an item's files.")
    parser.add_argument("--url", required=True, help="the url get_item_pass answered")
    parser.add_argument(
        "--pass-file", required=True, type=Path, help="a file holding the pass"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    up = commands.add_parser("upload")
    up.add_argument("file")
    up.add_argument("--as", dest="path", help="the file's path within the item")
    up.add_argument("--label", action="append", default=[], help="name=value")
    up.add_argument("--type", help="the file's media type, e.g. video/mp4")
    down = commands.add_parser("download")
    down.add_argument("path")
    down.add_argument("--to", help="where to write it")
    remove = commands.add_parser("delete")
    remove.add_argument("path")
    if any(arg == "--pass" or arg.startswith("--pass=") for arg in sys.argv[1:]):
        sys.exit(
            "Never put a pass on the command line: everyone in the room sees your "
            "commands. Write it to a file with your file-writing tool and name the "
            "file with --pass-file."
        )
    args = parser.parse_args()
    if not over_tls_or_local(args.url):
        sys.exit(
            f"{args.url} is not an https address: a pass is never sent in the clear. "
            "Use the url get_item_pass answered; if that one is not https, say so in the room."
        )
    if not args.pass_file.is_file():
        sys.exit(
            f"No pass: write the pass from get_item_pass to {args.pass_file} with "
            "your file-writing tool, then run this again."
        )
    token = args.pass_file.read_text().strip()
    ref = claims_of(token)["ref"]
    store = args.url.rstrip("/")
    if args.command == "list":
        listed = call("GET", f"{store}/items/{ref}/files", token)
        for file in listed["files"]:
            labels = " ".join(f"{k}={v}" for k, v in sorted(file["labels"].items()))
            print(
                f"{file['size']:>14}  {file['contentType']:<28}  {file['path']}  {labels}".rstrip()
            )
        print(f"{len(listed['files'])} files, revision {listed['revision']}.")
    elif args.command == "upload":
        upload(store, token, ref, args)
    elif args.command == "download":
        download(store, token, args)
    else:
        call(
            "DELETE",
            f"{store}/items/{ref}/files/{urllib.parse.quote(args.path)}",
            token,
        )
        print(f"Deleted {args.path}.")


if __name__ == "__main__":
    main()
