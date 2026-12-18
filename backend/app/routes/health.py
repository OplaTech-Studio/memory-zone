"""Health probes. PUBLIC — nothing here requires authentication, so reveal no internal state."""

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Request
from graphiti_core import Graphiti

from app.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Health"])


@router.get("/healthz")
def liveness():
    """Liveness probe — the process is up. Does not touch dependencies."""
    return {"status": "ok"}


@router.get("/health")
async def readiness(request: Request):
    """Readiness probe — verifies the Graphiti/Neo4j connection actually responds.

    Model names are the only configuration echoed back: they are needed to tell "the wrong model
    is deployed" from "the model is down" without pod access, and they name no host.
    """
    graphiti: Graphiti | None = getattr(request.app.state, "graphiti", None)
    if graphiti is None:
        raise HTTPException(status_code=503, detail="Graphiti engine not initialized")
    try:
        # Fail fast — don't hang on the driver's long connect/retry timeout.
        await asyncio.wait_for(graphiti.driver.execute_query("RETURN 1"), timeout=5)
    except Exception as e:
        logger.warning("Readiness check failed: %s", e)
        raise HTTPException(status_code=503, detail="Graph database unreachable")
    return {
        "status": "ok",
        "graphiti_initialized": True,
        "llm_model": settings.llm_model,
        "embedder_model": settings.embedder_model,
        "reranker_model": settings.reranker_model or None,
    }
