"""Serve everything — API, MCP at /mcp, workers and the frontend — in one uvicorn process.

One worker only: the job workers are threads of this process, and a second process would
start a second set draining the same queue.
"""

import os

import uvicorn

from app.config import settings

# Whose X-Forwarded-For and -Proto count: a proxy on this machine or in a private network. With
# "*" a client writes its own address there and gets round the limit on failed sign-ins.
PROXIES = "127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        # Behind a TLS-terminating proxy, honour X-Forwarded-Proto so redirects stay on https.
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", PROXIES),
        # MCP clients hold connections open; bound the wait so the shutdown flush still runs.
        timeout_graceful_shutdown=settings.graceful_shutdown_seconds,
    )
