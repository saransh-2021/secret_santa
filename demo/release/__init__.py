"""Shared support for release artifact modules."""

from __future__ import annotations

import contextlib
import html
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from http.client import HTTPResponse
from queue import Empty, Full, Queue
from typing import IO, Protocol

from demo.release.metadata import ReleaseBuildError


class PolledProcess(Protocol):
    def poll(self) -> int | None: ...


LaunchReader = tuple[threading.Thread, Queue[str], deque[str]]


def isolated_environment(
    source: Mapping[str, str], names: tuple[str, ...], intentional: Mapping[str, str]
) -> dict[str, str]:
    """Build one child environment from an explicit runtime allowlist and values."""
    return {**{name: source[name] for name in names if name in source}, **intentional}


def start_launch_reader(stream: IO[str], marker: str) -> LaunchReader:
    """Read bounded process output and queue the first advertised launch URL."""
    urls: Queue[str] = Queue(maxsize=1)
    captured: deque[str] = deque(maxlen=20)

    def reader() -> None:
        for line in stream:
            captured.append(line.rstrip())
            if marker in line:
                with contextlib.suppress(Full):
                    urls.put_nowait(line.partition(marker)[2].strip())

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    return thread, urls, captured


def wait_for_launch_url(
    reader: LaunchReader,
    process: PolledProcess,
    *,
    start_timeout: int,
    queue_poll: float,
    join_timeout: float,
    normalize_origin: Callable[[str], str],
) -> str:
    """Wait for one bounded launch URL without leaving the reader thread untracked."""
    thread, urls, captured = reader
    deadline = time.monotonic() + start_timeout
    while process.poll() is None:
        if time.monotonic() >= deadline:
            detail = "\n" + "\n".join(captured) if captured else ""
            raise ReleaseBuildError(f"Demo launcher start timed out.{detail}")
        try:
            return normalize_origin(urls.get(timeout=queue_poll))
        except Empty:
            continue
    thread.join(timeout=join_timeout)
    detail = "\n" + "\n".join(captured) if captured else ""
    raise ReleaseBuildError(f"Demo launcher exited before advertising its URL.{detail}")


def link_href(document: str, label: str) -> str | None:
    """Find one anchor href by its visible text, independent of attribute order."""
    pattern = re.compile(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
    for match in pattern.finditer(document):
        if html.unescape(re.sub(r"<[^>]+>", "", match.group(2))).strip() == label:
            return match.group(1)
    return None


def post_form(
    base_url: str,
    path: str,
    values: dict[str, str],
    open_request: Callable[[urllib.request.Request], AbstractContextManager[HTTPResponse]],
) -> None:
    """Submit one same-origin form through the caller's HTTP security boundary."""
    request = urllib.request.Request(  # noqa: S310
        base_url + path,
        data=urllib.parse.urlencode(values).encode(),
        headers={"Origin": base_url, "X-Requested-With": "XMLHttpRequest"},
        method="POST",
    )
    with open_request(request):
        return
