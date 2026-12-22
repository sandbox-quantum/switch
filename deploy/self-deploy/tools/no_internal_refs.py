"""Fails if the self-deploy package names anything of ours a customer must never see or depend on (criterion B1).

    no_internal_refs.py [folder ...]     default: deploy/self-deploy and docs/self-deploy

Looks in every text file for: our internal repository and company names (by hash, so this public file doesn't name
them), Tailscale, a 12-digit AWS account id other than the all-zeros placeholder, an ECR registry address, and
private host names. Test folders, whose fixtures plant these on purpose, aren't read. A line may opt out with `internal-refs: allow` and a reason, which the reviewer reads.
"""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DEFAULT = [ROOT / "deploy" / "self-deploy", ROOT / "docs" / "self-deploy"]

#: sha256 of each word that names an internal repository, our company or its domains, lower case.
NAMED = frozenset(
    {
        "b7059a7ac907cd5965ebf254ec216d1d1cb58eb0205162d4c7ebd062cc893a5b",
        "5ce541d8a6a5c82a7111a94b4ee5bbada5199148e900693c0341b22d2edfc4b4",
        "33b96d256e7aad070ced45202c06b120110ff9c9743649bbf488cae16dc9cbc6",
        "41a697bc33e7b153de53a22a9daebe5f0455d0f2521df8039ec2d237afad9e26",
        "255f63b67cef1e31e90fd2634a4e84e7e9e030ca4fc8f312723c74a7d716e080",
        "626b2eedea104699efcd07b3727fe27d4f1e920828cd946a4deca1d31f95696a",
        "34894c805ece8e21c8d53b7449a19e68ea5ddab1339fd1cd8ce2e1de85178138",
    }
)
WORD = re.compile(r"[a-z0-9][a-z0-9.\-]*[a-z0-9]")

PATTERNS = {
    "Tailscale": re.compile(r"tailscale|\.ts\.net\b", re.I),
    "AWS account id": re.compile(r"(?<![0-9])(?!000000000000)[0-9]{12}(?![0-9])"),
    "ECR registry": re.compile(
        r"\b(?!000000000000)[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com"
    ),
    # A host name's last label; not the switch-server chart's own `ingress.internal` values key.
    "private host name": re.compile(r"(?<!ingress)\.(internal|corp|lan)\b", re.I),
}
SKIP_SUFFIXES = {".png", ".jpg", ".gz", ".tgz", ".zip", ".pdf"}
ALLOW = "internal-refs: allow"


def findings(folders: list[Path]) -> list[str]:
    found = []
    for folder in folders:
        if not folder.exists():
            continue
        for path in sorted(p for p in folder.rglob("*") if p.is_file()):
            if (
                path.suffix in SKIP_SUFFIXES
                or path.name == Path(__file__).name
                or {".terraform", "tests"} & set(path.parts)
            ):
                continue
            try:
                text = path.read_text()
            except UnicodeDecodeError:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if ALLOW in line:
                    continue
                where = f"{path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}:{number}"
                words = set(WORD.findall(line.lower()))
                words |= {part for w in words for part in re.split(r"[.@/]", w) if part}
                if any(hashlib.sha256(w.encode()).hexdigest() in NAMED for w in words):
                    found.append(f"{where}: an internal repository or company name")
                for what, pattern in PATTERNS.items():
                    if pattern.search(line):
                        found.append(f"{where}: {what}")
    return found


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    folders = [Path(a).resolve() for a in args] or DEFAULT
    found = findings(folders)
    for line in found:
        print(line, file=sys.stderr)
    print(
        f"{len(found)} internal reference(s) found"
        if found
        else "no internal references"
    )
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
