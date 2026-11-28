"""Worker supervision across closure, restart and failed maintenance."""

import asyncio

from pymentor_analytics.app.window_receipts_runtime import WindowReceiptMaintenanceRuntime
from pymentor_analytics.contracts.privacy_v1 import PrivacyUnavailable


def test_receipt_worker_checks_readiness_recovers_and_stops():
    class Readiness:
        ready = False

        async def is_ready(self):
            observed.set()
            return self.ready

    class Store:
        fail = False
        calls = 0

        async def expire_page(self, limit):
            assert limit == 1000
            self.calls += 1
            worked.set()
            if self.fail:
                raise PrivacyUnavailable()
            return 2

        async def capabilities_ready(self):
            return True

    async def scenario():
        nonlocal observed, worked
        observed = asyncio.Event()
        worked = asyncio.Event()
        probe, store = Readiness(), Store()
        runtime = WindowReceiptMaintenanceRuntime(store, probe, poll_seconds=0.1)
        runtime.start()
        try:
            await asyncio.wait_for(observed.wait(), timeout=1)
            assert store.calls == 0 and not await runtime.is_ready()
            probe.ready = True
            await asyncio.wait_for(worked.wait(), timeout=1)
            assert runtime.removed == 2 and await runtime.is_ready()
            worked.clear()
            store.fail = True
            await asyncio.wait_for(worked.wait(), timeout=1)
            assert runtime.failures == 1 and not await runtime.is_ready()
            worked.clear()
            store.fail = False
            await asyncio.wait_for(worked.wait(), timeout=1)
            assert runtime.removed == 4 and await runtime.is_ready()
        finally:
            await runtime.stop()
        assert not await runtime.is_ready()

    observed = worked = None
    asyncio.run(scenario())
