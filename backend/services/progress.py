"""CLI-only progress propagated to asyncio tasks and worker threads."""

import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event, Lock, Thread
from time import monotonic

_WIDTH = 18
_REFRESH_SECONDS = 1
_LOG_INTERVAL = 15


class _Display:
    def __init__(self) -> None:
        self.lock = Lock()
        self.stop = Event()
        self.started = self.changed = monotonic()
        self.label = ""
        self.done = self.total = self.previous_width = 0
        self.terminal = sys.stderr.isatty()

    def render(self, *, finish: bool = False) -> None:
        if not self.label:
            return
        elapsed = int(monotonic() - self.started)
        idle = int(monotonic() - self.changed)
        if self.total:
            filled = _WIDTH * self.done // self.total
            bar = f"[{'#' * filled}{'-' * (_WIDTH - filled)}] {self.done}/{self.total}"
        else:
            bar = "..."
        line = f"{self.label} {bar} | {elapsed}s elapsed"
        if idle:
            line += f" | {idle}s since update"
        if self.terminal:
            print(
                "\r" + line.ljust(self.previous_width),
                end="\n" if finish else "",
                file=sys.stderr,
                flush=True,
            )
            self.previous_width = 0 if finish else len(line)
        else:
            print(line, file=sys.stderr, flush=True)

    def heartbeat(self) -> None:
        interval = _REFRESH_SECONDS if self.terminal else _LOG_INTERVAL
        while not self.stop.wait(interval):
            with self.lock:
                self.render()


_active: ContextVar[_Display | None] = ContextVar("cli_progress", default=None)


def report(label: str, done: int = 0, total: int = 0) -> None:
    """Show only operation labels and actual counts, never message contents."""
    display = _active.get()
    if display is None:
        return
    with display.lock:
        changed = label != display.label
        if changed and display.terminal:
            display.render(finish=True)
        display.label, display.done, display.total = label, done, total
        display.changed = monotonic()
        if changed or display.terminal or done == total:
            display.render()


def track[Item](label: str, items: Sequence[Item]) -> Iterator[Item]:
    """Advance only after the consumer has completed each item."""
    report(label, 0, len(items))
    for index, item in enumerate(items, start=1):
        yield item
        report(label, index, len(items))


def announce(message: str) -> None:
    """End any live progress line before writing a permanent CLI summary."""
    display = _active.get()
    if display is not None:
        with display.lock:
            if display.terminal:
                display.render(finish=True)
            display.label = ""
    print(message, flush=True)


@contextmanager
def cli_progress() -> Iterator[None]:
    """Keep the elapsed timer alive even when the main thread is waiting on I/O."""
    display = _Display()
    token = _active.set(display)
    thread = Thread(target=display.heartbeat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        display.stop.set()
        thread.join()
        _active.reset(token)
        if display.terminal:
            display.render(finish=True)
