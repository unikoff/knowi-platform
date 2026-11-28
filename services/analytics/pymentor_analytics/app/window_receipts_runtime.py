"""Maintain R2 delivery receipts under the current Privacy barrier."""

import asyncio
from contextlib import suppress
import logging

from sqlalchemy.exc import SQLAlchemyError

from pymentor_analytics.contracts.privacy_v1 import PrivacyUnavailable

logger = logging.getLogger(__name__)


class WindowReceiptMaintenanceRuntime:
    def __init__(self, store, readiness, *, poll_seconds: float = 2):
        if not 0.1 <= poll_seconds <= 60:
            raise ValueError("invalid receipt cleanup poll interval")
        self.store = store
        self.readiness = readiness
        self.poll_seconds = poll_seconds
        self.removed = 0
        self.failures = 0
        self._task = None
        self._healthy = False

    def start(self):
        if self._task is not None:
            raise RuntimeError("window receipt maintenance already started")
        self._task = asyncio.create_task(self._run(), name="analytics-window-receipt-maintenance")

    async def stop(self):
        self._healthy = False
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def is_ready(self) -> bool:
        if self._task is None or self._task.done() or not self._healthy:
            return False
        return await self.readiness.is_ready() is True and await self.store.capabilities_ready()

    async def _run(self):
        while True:
            try:
                if await self.readiness.is_ready() is True:
                    self.removed += await self.store.expire_page(1000)
                    self._healthy = True
                else:
                    self._healthy = False
            except (SQLAlchemyError, ConnectionError, TimeoutError, PrivacyUnavailable):
                if not self.failures or self._healthy:
                    logger.warning("Window receipt maintenance temporarily unavailable")
                self.failures += 1
                self._healthy = False
            await asyncio.sleep(self.poll_seconds)
