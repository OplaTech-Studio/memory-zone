"""Remote code index REST endpoints for kode (contract v2).

POST /code/sync, POST /code/diff, POST /code/search, DELETE /code/{repo_key},
DELETE /code/{repo_key}/{tree_id}. Every call names a checkout by (repo_key, tree_id).
"""

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.routing import APIRoute
from graphiti_core import Graphiti
from pydantic import BaseModel, Field, field_validator

from app.auth import verify_caller
from app.dependencies import get_graphiti
from app.groups import scope_error
from app.models.database import DBUser
from app.services import code_index

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_CHUNK_CONTENT_BYTES = 64 * 1024
TREE_ID_PATTERN = r"^[a-f0-9]{32}$"


class _BodyLimitRoute(APIRoute):
    """Answer 413 for a body over MAX_BODY_BYTES, counting the stream itself so a chunked
    request without Content-Length is capped too, before anything is parsed."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def limited(request: Request):
            declared = request.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
                raise HTTPException(status_code=413, detail=f"body over {MAX_BODY_BYTES} bytes")
            parts, size = [], 0
            async for part in request.stream():
                size += len(part)
                if size > MAX_BODY_BYTES:
                    raise HTTPException(status_code=413, detail=f"body over {MAX_BODY_BYTES} bytes")
                parts.append(part)
            request._body = b"".join(parts)  # what Request.body() caches; the handler reads it
            return await handler(request)

        return limited


router = APIRouter(prefix="/code", tags=["Code Index"], route_class=_BodyLimitRoute)


# Paths are deliberately unconstrained here: an invalid or secret path is skipped and reported
# in rejected_paths by the service (contract v2), never a 422 for the whole batch.
class CodeChunkPayload(BaseModel):
    chunk_index: int = Field(..., ge=0)
    symbol_name: str = Field("", max_length=512)
    symbol_kind: str = Field("", max_length=512)
    start_line: int = Field(1, ge=1)
    end_line: int = Field(1, ge=1)
    content: str
    # content_sha256 sent by older clients is ignored: the server hashes content itself.

    @field_validator("content")
    @classmethod
    def _content_size(cls, v: str) -> str:
        if len(v.encode("utf-8", "surrogatepass")) > MAX_CHUNK_CONTENT_BYTES:
            raise ValueError(f"chunk content over {MAX_CHUNK_CONTENT_BYTES} bytes")
        return v


class CodeFilePayload(BaseModel):
    rel_path: str
    sha256: str = Field(..., min_length=1, max_length=128)
    language: str = Field("", max_length=128)
    chunks: list[CodeChunkPayload] = Field(default_factory=list, max_length=2000)


class _Checkout(BaseModel):
    repo_key: str = Field(..., min_length=1, max_length=128)
    tree_id: str = Field(..., pattern=TREE_ID_PATTERN)


class CodeSyncRequest(_Checkout):
    client_root_hash: str = Field("", max_length=128)
    upserts: list[CodeFilePayload] = Field(default_factory=list, max_length=200)
    deleted_paths: list[str] = Field(default_factory=list)


class CodeManifestEntry(BaseModel):
    rel_path: str
    sha256: str = Field(..., min_length=1, max_length=128)


class CodeDiffRequest(_Checkout):
    files: list[CodeManifestEntry] = Field(default_factory=list)


class CodeSearchRequest(_Checkout):
    query: str = Field(..., min_length=1, max_length=4096)
    path_prefix: str = Field("", max_length=1024)
    limit: int = Field(8, ge=1, le=code_index.MAX_SEARCH_LIMIT)


def _validate_repo_key(repo_key: str) -> None:
    if problem := scope_error(repo_key, "repo_key"):
        raise HTTPException(status_code=400, detail=problem)


@router.get("/repos")
async def list_code_repos(
    repo_key: str = Query("", max_length=128),
    _: DBUser = Depends(verify_caller),
):
    """List synced code repositories and checkout manifests for the dashboard."""
    clean_repo = repo_key.strip()
    if clean_repo:
        _validate_repo_key(clean_repo)
    return await asyncio.to_thread(code_index.list_trees, clean_repo or None)


@router.get("/{repo_key}/{tree_id}/files")
async def list_code_files(
    repo_key: str,
    tree_id: str = Path(..., pattern=TREE_ID_PATTERN),
    q: str = Query("", max_length=256),
    limit: int = Query(500, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    _: DBUser = Depends(verify_caller),
):
    """List indexed files inside one checkout manifest."""
    _validate_repo_key(repo_key)
    return await asyncio.to_thread(code_index.list_files, repo_key, tree_id, q, limit, offset)


@router.post("/sync")
async def sync_code(
    req: CodeSyncRequest,
    graphiti: Graphiti = Depends(get_graphiti),
    _: DBUser = Depends(verify_caller),
):
    _validate_repo_key(req.repo_key)
    try:
        return await code_index.sync_files(
            graphiti=graphiti,
            repo_key=req.repo_key,
            tree_id=req.tree_id,
            client_root_hash=req.client_root_hash,
            upserts=[f.model_dump() for f in req.upserts],
            deleted_paths=req.deleted_paths,
        )
    except Exception:
        logger.exception("Code sync failed for %s/%s", req.repo_key, req.tree_id)
        raise HTTPException(status_code=500, detail="internal error")


@router.post("/diff")
async def diff_code(
    req: CodeDiffRequest,
    graphiti: Graphiti = Depends(get_graphiti),
    _: DBUser = Depends(verify_caller),
):
    _validate_repo_key(req.repo_key)
    try:
        return await code_index.diff_manifest(
            graphiti=graphiti,
            repo_key=req.repo_key,
            tree_id=req.tree_id,
            client_files=[f.model_dump() for f in req.files],
        )
    except Exception:
        logger.exception("Code diff failed for %s/%s", req.repo_key, req.tree_id)
        raise HTTPException(status_code=500, detail="internal error")


@router.post("/search")
async def search_code(
    req: CodeSearchRequest,
    graphiti: Graphiti = Depends(get_graphiti),
    _: DBUser = Depends(verify_caller),
):
    _validate_repo_key(req.repo_key)
    try:
        return await code_index.search_code(
            graphiti=graphiti,
            repo_key=req.repo_key,
            tree_id=req.tree_id,
            query=req.query,
            path_prefix=req.path_prefix,
            limit=req.limit,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except code_index.SearchUnavailable:
        raise HTTPException(status_code=503, detail="code search unavailable")
    except Exception:
        logger.exception("Code search failed for %s/%s", req.repo_key, req.tree_id)
        raise HTTPException(status_code=500, detail="internal error")


@router.delete("/{repo_key}/{tree_id}")
async def delete_code_tree(
    repo_key: str,
    tree_id: str = Path(..., pattern=TREE_ID_PATTERN),
    graphiti: Graphiti = Depends(get_graphiti),
    caller: DBUser = Depends(verify_caller),
):
    """Delete one checkout's code index (chunks and manifest)."""
    _validate_repo_key(repo_key)
    result = await code_index.delete_tree(graphiti.driver, repo_key, tree_id)
    logger.warning("Code index %s/%s deleted by %r: %s", repo_key, tree_id, caller.username, result)
    return result


@router.delete("/{repo_key}")
async def delete_code_repo(
    repo_key: str,
    graphiti: Graphiti = Depends(get_graphiti),
    caller: DBUser = Depends(verify_caller),
):
    """Delete the code index of every checkout of a repo."""
    _validate_repo_key(repo_key)
    result = await code_index.delete_repo(graphiti.driver, repo_key)
    logger.warning("Code index %s deleted by %r: %s", repo_key, caller.username, result)
    return result
