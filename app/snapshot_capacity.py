"""Bound resident dashboard snapshots until the final body chunk is sent.

The Sheets mutation lock still protects its original read/write operations.
This separate gate prevents slow/disconnected clients from retaining several
complete report sets after that construction lock has already been released.
No cache, rows, authentication decisions or scheduler state live here.
"""
import asyncio
import time
from threading import BoundedSemaphore

from starlette.responses import JSONResponse


class SnapshotCapacityMiddleware:
    def __init__(self, app, capacity=2, wait_seconds=60.0):
        self.app = app
        self.slots = BoundedSemaphore(capacity)
        self.wait_seconds = wait_seconds

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") != "/api/portal-dashboard":
            return await self.app(scope, receive, send)
        deadline = time.monotonic() + self.wait_seconds
        # Nonblocking acquisition avoids a cancelled to_thread(acquire) later
        # acquiring a slot which nobody will release. The semaphore is safe
        # across event loops in tests; no worker thread waits while queued.
        while not self.slots.acquire(blocking=False):
            if time.monotonic() >= deadline:
                response = JSONResponse(
                    {"detail": "El panel está ocupado. Espera unos segundos y vuelve a cargar."},
                    status_code=503, headers={"Retry-After": "3", "Cache-Control": "no-store"},
                )
                return await response(scope, receive, send)
            await asyncio.sleep(0.025)
        try:
            # A complete ASGI call includes streaming, send failure and
            # disconnect cleanup, unlike the synchronous route decorator.
            return await self.app(scope, receive, send)
        finally:
            self.slots.release()
