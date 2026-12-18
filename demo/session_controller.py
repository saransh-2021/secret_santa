"""Atomic prepare-and-swap lifecycle for disposable demo sessions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from demo.session import DemoSession

SessionFactory = Callable[[str], DemoSession]


class SessionController:
    """Own the active session and drain the previous backend only after a swap."""

    def __init__(self, *, initial: DemoSession, factory: SessionFactory) -> None:
        """Hold an unstarted initial session and a factory for replacement sessions."""
        self.current = initial
        self._factory = factory
        self._context: AbstractAsyncContextManager[None] | None = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        """Start the initial session before accepting requests."""
        async with self._lock:
            if self._context is not None:
                return
            context = self.current.run()
            await context.__aenter__()
            self._context = context

    async def reset(self, scenario_id: str) -> DemoSession:
        """Prepare a fresh session, swap it atomically, then stop the previous one."""
        async with self._lock:
            replacement = self._factory(scenario_id)
            replacement_context = replacement.run()
            await replacement_context.__aenter__()

            old_context = self._context
            self.current = replacement
            self._context = replacement_context
            if old_context is not None:
                await old_context.__aexit__(None, None, None)
            return replacement

    async def close(self) -> None:
        """Stop the active backend and release its in-memory worker and database."""
        async with self._lock:
            context = self._context
            if context is None:
                return
            self._context = None
            await context.__aexit__(None, None, None)
