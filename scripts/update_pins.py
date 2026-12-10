# SPDX-License-Identifier: Apache-2.0
"""Rewrite the pinned image digest and version after a release.

Usage: update_pins.py VERSION DIGEST [--root DIR]

Updates scripts/render_client_configs.py defaults, README.md (status version, image tag, every ``sha256:`` pin, the
changelog anchor) and the ``Image digest (pinned):`` block under the
matching CHANGELOG heading. Idempotent: a second run changes nothing.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

IMAGE = "ghcr.io/cms-pm/brontes-probe-mcp"
_VERSION = re.compile(r"\d+\.\d+\.\d+")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def update_changelog(text: str, version: str, digest: str) -> tuple[str, str]:
    """Return (new_text, release_date); raises if the version has no heading."""
    heading = re.search(rf"^## \[{re.escape(version)}\] - (\S+)\n", text, re.M)
    if heading is None:
        raise ValueError(f"CHANGELOG.md has no '## [{version}]' heading")
    block = f"Image digest (pinned):\n`{IMAGE}@{digest}`\n"
    existing = re.compile(
        r"\n\nImage digest \(pinned\):\n`[^`\n]*`\n"
    ).match(text, heading.end() - 1)
    if existing is not None:
        new = text[: existing.start() + 2] + block + text[existing.end() :]
    else:
        new = text[: heading.end()] + "\n" + block + text[heading.end() :]
    return new, heading.group(1)


def update_readme(text: str, version: str, digest: str, date: str) -> str:
    anchor = version.replace(".", "") + "---" + date
    text = re.sub(r"(\*\*Status: )\d+\.\d+\.\d+", rf"\g<1>{version}", text)
    text = re.sub(
        rf"({re.escape(IMAGE)}:)\d+\.\d+\.\d+", rf"\g<1>{version}", text
    )
    text = _DIGEST.sub(digest, text)
    return re.sub(r"(CHANGELOG\.md#)\d+---[\d-]+", rf"\g<1>{anchor}", text)


def update_render_defaults(text: str, version: str, digest: str) -> str:
    text = _DIGEST.sub(digest, text)
    return re.sub(r'("image_tag": ")\d+\.\d+\.\d+', rf"\g<1>{version}", text)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("version")
    ap.add_argument("digest")
    ap.add_argument("--root", type=Path, default=Path("."))
    args = ap.parse_args(argv)
    if not _VERSION.fullmatch(args.version):
        ap.error("VERSION must look like 1.2.3")
    if not _DIGEST.fullmatch(args.digest):
        ap.error("DIGEST must look like sha256:<64 hex chars>")
    changelog = args.root / "CHANGELOG.md"
    readme = args.root / "README.md"
    new_changelog, date = update_changelog(
        changelog.read_text(), args.version, args.digest
    )
    changelog.write_text(new_changelog)
    readme.write_text(
        update_readme(readme.read_text(), args.version, args.digest, date)
    )
    render = args.root / "scripts" / "render_client_configs.py"
    if render.exists():
        render.write_text(
            update_render_defaults(render.read_text(), args.version, args.digest)
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
