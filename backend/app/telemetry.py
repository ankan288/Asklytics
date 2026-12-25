"""Measure full ASGI requests, including streamed responses, without buffering."""
from collections import defaultdict, deque
import json
import logging
import math
from time import perf_counter

log = logging.getLogger("uvicorn.error")


class RequestMetrics:
    def __init__(self, app):
        self.app = app
        self.windows = defaultdict(lambda: deque(maxlen=256))

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started, status = perf_counter(), 500

        async def forward(event):
            nonlocal status
            if event["type"] == "http.response.start":
                status = event["status"]
            await send(event)

        try:
            await self.app(scope, receive, forward)
        except Exception:
            status = 500
            raise
        finally:
            # Do not use the raw URL, which may include identifiers or query data.
            route = getattr(scope.get("route"), "path", "unmatched")
            elapsed = round((perf_counter() - started) * 1000, 2)
            window = self.windows[route]
            window.append(elapsed)
            row = dict(route=route, status=status, ms=elapsed,
                       p95_ms=sorted(window)[math.ceil(len(window) * .95) - 1],
                       samples=len(window))
            log.log(logging.ERROR if status >= 500 else logging.INFO, json.dumps(row))
