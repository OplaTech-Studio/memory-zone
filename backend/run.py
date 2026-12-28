"""Serve everything — API, MCP at /mcp, workers and the frontend — in one uvicorn process.

One worker only: the job workers are threads of this process, and a second process would
start a second set draining the same queue.
"""

import uvicorn

from app.config import settings

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        # Behind a TLS-terminating proxy, honour X-Forwarded-Proto so redirects stay on https.
        proxy_headers=True,
        forwarded_allow_ips=settings.forwarded_allow_ips,
        # MCP clients hold connections open; bound the wait so the shutdown flush still runs.
        timeout_graceful_shutdown=settings.graceful_shutdown_seconds,
    )
