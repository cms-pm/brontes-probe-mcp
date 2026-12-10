# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "update_pins", Path(__file__).parent.parent / "scripts" / "update_pins.py"
)
assert _SPEC and _SPEC.loader
update_pins = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(update_pins)

OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64
IMG = "ghcr.io/cms-pm/brontes-probe-mcp"

CHANGELOG = f"""# Changelog

## [Unreleased]

## [0.4.1] - 2026-12-09

### Fixed

- x

## [0.3.0] - 2026-06-16

Image digest (pinned):
`{IMG}@{OLD}`
"""

README = f"""**Status: 0.3.0 — hardened.**
[c](https://x/CHANGELOG.md#030---2026-06-16)
"{IMG}@{OLD}"
replace `{OLD}` with it
{IMG}:0.3.0
"""


def _run(tmp_path: Path) -> tuple[str, str]:
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    (tmp_path / "README.md").write_text(README)
    assert update_pins.main(["0.4.1", NEW, "--root", str(tmp_path)]) == 0
    return (tmp_path / "CHANGELOG.md").read_text(), (tmp_path / "README.md").read_text()


def test_updates_readme_and_changelog(tmp_path: Path) -> None:
    changelog, readme = _run(tmp_path)
    assert OLD not in readme
    assert readme.count(NEW) == 2
    assert "**Status: 0.4.1" in readme
    assert f"{IMG}:0.4.1" in readme
    assert "CHANGELOG.md#041---2026-12-09" in readme
    head = f"## [0.4.1] - 2026-12-09\n\nImage digest (pinned):\n`{IMG}@{NEW}`\n"
    assert head in changelog
    # An older release's pin is left alone.
    assert f"`{IMG}@{OLD}`" in changelog


def test_idempotent(tmp_path: Path) -> None:
    changelog, readme = _run(tmp_path)
    assert update_pins.main(["0.4.1", NEW, "--root", str(tmp_path)]) == 0
    assert (tmp_path / "CHANGELOG.md").read_text() == changelog
    assert (tmp_path / "README.md").read_text() == readme


def test_replaces_existing_block_for_same_version(tmp_path: Path) -> None:
    (tmp_path / "CHANGELOG.md").write_text(
        CHANGELOG.replace(
            "## [0.4.1] - 2026-12-09\n",
            f"## [0.4.1] - 2026-12-09\n\nImage digest (pinned):\n`{IMG}@{OLD}`\n",
        )
    )
    (tmp_path / "README.md").write_text(README)
    update_pins.main(["0.4.1", NEW, "--root", str(tmp_path)])
    text = (tmp_path / "CHANGELOG.md").read_text()
    assert text.count("Image digest (pinned)") == 2
    assert f"`{IMG}@{NEW}`" in text


def test_missing_heading_raises(tmp_path: Path) -> None:
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    (tmp_path / "README.md").write_text(README)
    with pytest.raises(ValueError, match="0.9.9"):
        update_pins.main(["0.9.9", NEW, "--root", str(tmp_path)])


def test_rejects_bad_digest(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        update_pins.main(["0.4.1", "sha256:short", "--root", str(tmp_path)])
