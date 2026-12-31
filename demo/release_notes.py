"""Keep GitHub release downloads linked from the published notes."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from urllib.parse import quote

from demo.release.metadata import load_release_metadata
from demo.support import KULHAD_RELEASE_LINK

_DOWNLOADS_START = "<!-- secret-santa-downloads:start -->"
_DOWNLOADS_END = "<!-- secret-santa-downloads:end -->"
_REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def _validate_repository(repository: str) -> None:
    valid_shape = _REPOSITORY_PATTERN.fullmatch(repository)
    has_dot_segment = any(segment in {".", ".."} for segment in repository.split("/"))
    if not valid_shape or has_dot_segment:
        raise ValueError("Repository must use the owner/name format.")


def download_section(repository: str, tag: str) -> str:
    """Build one portable Markdown download section for a release tag."""
    _validate_repository(repository)
    if not tag.strip():
        raise ValueError("Release tag cannot be empty.")
    encoded_tag = quote(tag, safe="")
    release_url = f"https://github.com/{repository}/releases/download/{encoded_tag}"
    metadata = load_release_metadata()
    asset_links = "\n".join(
        f"- [{system}]({release_url}/{asset_name})"
        for system, asset_name in metadata.release_assets()
    )
    wheel_name = metadata.wheel_filename
    wheel_url = f"{release_url}/{wheel_name}"
    return (
        f"{_DOWNLOADS_START}\n"
        "## Download the Offline Demo\n\n"
        "Choose the executable for your operating system. This is a self-contained showcase of "
        "the production experience with fictional in-memory data.\n\n"
        f"{asset_links}\n"
        f"- [Python wheel (`uv` / Windows Smart App Control fallback)]({wheel_url})\n\n"
        f"[View every release asset](https://github.com/{repository}/releases/tag/{encoded_tag})\n\n"
        "### Run from the Python wheel (`uv`)\n\n"
        "With Python and `uv` installed, launch in one command:\n\n"
        "```powershell\n"
        f'uvx --from "{wheel_url}" {metadata.script_name}\n'
        "```\n\n"
        "### Windows Smart App Control\n\n"
        "Windows Smart App Control can block unsigned `.exe` downloads and `uvx` generated "
        "launchers. Do not turn off Smart App Control — run the wheel directly through Python "
        "with this second `uv` command instead:\n\n"
        "```powershell\n"
        f'uv run --no-project --isolated --with "{wheel_url}" python -m demo\n'
        "```\n\n"
        "The launcher prints the local demo URL and opens your browser. Keep the terminal open, "
        "and press `Ctrl+C` to stop the demo.\n\n"
        f"{KULHAD_RELEASE_LINK}\n"
        f"{_DOWNLOADS_END}"
    )


def merge_download_section(body: str, repository: str, tag: str) -> str:
    """Append or replace the marked download links without duplicating them."""
    section = download_section(repository, tag)
    start_count = body.count(_DOWNLOADS_START)
    end_count = body.count(_DOWNLOADS_END)
    if start_count > 1 or end_count > 1:
        raise ValueError("Release body contains duplicate download markers.")
    start = body.find(_DOWNLOADS_START)
    end = body.find(_DOWNLOADS_END)
    if start == -1 and end == -1:
        return f"{body.rstrip()}\n\n{section}\n"
    if start == -1 or end == -1 or end < start:
        raise ValueError("Release body contains incomplete download markers.")
    end += len(_DOWNLOADS_END)
    return f"{body[:start].rstrip()}\n\n{section}\n{body[end:].lstrip()}"


def main() -> int:
    """Merge release download links from one file into another."""
    parser = argparse.ArgumentParser(description="Add demo download links to release notes.")
    parser.add_argument("--body", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--tag", required=True)
    arguments = parser.parse_args()
    updated = merge_download_section(
        arguments.body.read_text(encoding="utf-8"), arguments.repository, arguments.tag
    )
    arguments.output.write_text(updated, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
