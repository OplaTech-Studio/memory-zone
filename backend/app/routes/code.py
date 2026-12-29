"""Remote code index REST endpoints for kode (contract v2).

POST /code/sync, POST /code/diff, POST /code/search, DELETE /code/{repo_key},
DELETE /code/{repo_key}/{tree_id}. Every call names a checkout by (repo_key, tree_id).
"""

import asyncio
import logging
import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.routing import APIRoute
from graphiti_core import Graphiti
from pydantic import AfterValidator, BaseModel, Field, field_validator

from app.auth import verify_caller
from app.dependencies import get_graphiti
from app.groups import scope_error
from app.models.database import DBUser
from app.services import code_ast, code_graph, code_index

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 8 * 1024 * 1024
TREE_ID_PATTERN = r"^[a-f0-9]{32}$"


class BodyLimitRoute(APIRoute):
    """Answer 413 for a body over ``limit``, counting the stream itself so a chunked request
    without Content-Length is capped too, while it is read and before all of it is kept."""

    def limit(self) -> tuple[int, str]:
        """The bytes a body may have, and what a client reads when it has more."""
        return MAX_BODY_BYTES, f"body over {MAX_BODY_BYTES} bytes"

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def limited(request: Request):
            most, detail = self.limit()
            declared = request.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > most:
                raise HTTPException(status_code=413, detail=detail)
            size = 0

            async def receive():
                nonlocal size
                message = await request.receive()
                size += len(message.get("body") or b"")
                if size > most:
                    raise HTTPException(status_code=413, detail=detail)
                return message

            return await handler(Request(request.scope, receive))

        return limited


router = APIRouter(prefix="/code", tags=["Code Index"], route_class=BodyLimitRoute)


# Paths are deliberately unconstrained here: an invalid or secret path is skipped and reported
# in rejected_paths by the service (contract v2), never a 422 for the whole batch.
def _whole_letters(text: str) -> str:
    """Half of a character that was cut in two cannot be stored, and took its whole batch down."""
    return re.sub("[\ud800-\udfff]", "\ufffd", text)


class CodeChunkPayload(BaseModel):
    chunk_index: int = Field(..., ge=0)
    symbol_name: str = Field("", max_length=512)
    symbol_kind: str = Field("", max_length=512)
    receiver: str = Field("", max_length=512)
    signature: str = Field("", max_length=512)
    calls: list[str] = Field(default_factory=list, max_length=200)
    start_line: int = Field(1, ge=1)
    end_line: int = Field(1, ge=1)
    content: str
    # content_sha256 sent by older clients is ignored: the server hashes content itself.

    @field_validator("content")
    @classmethod
    def _content_size(cls, v: str) -> str:
        v = _whole_letters(v)
        if len(v.encode("utf-8")) > code_ast.MAX_CHUNK_BYTES:
            raise ValueError(f"chunk content over {code_ast.MAX_CHUNK_BYTES} bytes")
        return v


class CodeFilePayload(BaseModel):
    rel_path: str
    sha256: str = Field(..., min_length=1, max_length=128)
    language: str = Field("", max_length=128)
    imports: list[str] = Field(default_factory=list, max_length=200)
    chunks: list[CodeChunkPayload] = Field(default_factory=list, max_length=2000)


class CodeRawFilePayload(BaseModel):
    rel_path: str
    content: Annotated[str, AfterValidator(lambda v: _whole_letters(v))]
    language: str = Field("", max_length=128)


class _Checkout(BaseModel):
    repo_key: str = Field(..., min_length=1, max_length=128)
    tree_id: str = Field(..., pattern=TREE_ID_PATTERN)


class CodeSyncRequest(_Checkout):
    client_root_hash: str = Field("", max_length=128)
    upserts: list[CodeFilePayload] = Field(default_factory=list, max_length=200)
    deleted_paths: list[str] = Field(default_factory=list)


class CodeIndexFilesRequest(_Checkout):
    files: list[CodeRawFilePayload] = Field(default_factory=list, max_length=200)
    deleted_paths: list[str] = Field(default_factory=list)
    replace_all: bool = False


class CodeManifestEntry(BaseModel):
    rel_path: str
    sha256: str = Field(..., min_length=1, max_length=128)


class CodeDiffRequest(_Checkout):
    files: list[CodeManifestEntry] = Field(default_factory=list)


class CodeSearchRequest(_Checkout):
    query: str = Field(..., min_length=1, max_length=4096)
    path_prefix: str = Field("", max_length=1024)
    limit: int = Field(8, ge=1, le=code_index.MAX_SEARCH_LIMIT)


class CodeInspectRequest(_Checkout):
    symbol: str = Field(..., min_length=1, max_length=512)
    path_prefix: str = Field("", max_length=1024)
    include_memory: bool = True
    limit: int = Field(6, ge=1, le=code_graph.MAX_INSPECT_LIMIT)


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
    offset: int = Query(0, ge=0, le=2**63 - 1),
    _: DBUser = Depends(verify_caller),
):
    """List indexed files inside one checkout manifest."""
    _validate_repo_key(repo_key)
    return await asyncio.to_thread(code_index.list_files, repo_key, tree_id, q, limit, offset)


@router.get("/{repo_key}/{tree_id}/graph")
async def get_code_graph(
    repo_key: str,
    tree_id: str = Path(..., pattern=TREE_ID_PATTERN),
    mode: str = Query("files", pattern=r"^(files|symbols)$"),
    path_prefix: str = Query("", max_length=1024),
    limit: int = Query(200, ge=10, le=code_graph.MAX_GRAPH_NODES),
    graphiti: Graphiti = Depends(get_graphiti),
    _: DBUser = Depends(verify_caller),
):
    """Return file-import or symbol-call subgraph for one checkout."""
    _validate_repo_key(repo_key)
    try:
        return await code_graph.get_checkout_graph(
            driver=graphiti.driver,
            repo_key=repo_key,
            tree_id=tree_id,
            mode=mode,
            path_prefix=path_prefix,
            limit=limit,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Code graph query failed for %s/%s", repo_key, tree_id)
        raise HTTPException(status_code=500, detail="internal error")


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


@router.post("/index-files")
async def index_raw_code_files(
    req: CodeIndexFilesRequest,
    graphiti: Graphiti = Depends(get_graphiti),
    _: DBUser = Depends(verify_caller),
):
    """Parse raw source files with Tree-sitter on the server and sync AST chunks + code graph."""
    _validate_repo_key(req.repo_key)
    try:
        return await code_index.index_raw_files(
            graphiti=graphiti,
            repo_key=req.repo_key,
            tree_id=req.tree_id,
            files=[f.model_dump() for f in req.files],
            deleted_paths=req.deleted_paths,
            replace_all=req.replace_all,
        )
    except Exception:
        logger.exception("Raw file code index failed for %s/%s", req.repo_key, req.tree_id)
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


@router.post("/inspect")
async def inspect_code(
    req: CodeInspectRequest,
    graphiti: Graphiti = Depends(get_graphiti),
    _: DBUser = Depends(verify_caller),
):
    """Inspect a symbol or file path: definitions, 1-hop callers/callees/imports, and memory facts."""
    _validate_repo_key(req.repo_key)
    try:
        return await code_graph.inspect_symbol(
            graphiti=graphiti,
            repo_key=req.repo_key,
            tree_id=req.tree_id,
            symbol=req.symbol,
            path_prefix=req.path_prefix,
            include_memory=req.include_memory,
            limit=req.limit,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Code inspect failed for %s/%s", req.repo_key, req.tree_id)
        raise HTTPException(status_code=500, detail="internal error")


@router.post("/{repo_key}/{tree_id}/relink")
async def relink_code_tree(
    repo_key: str,
    tree_id: str = Path(..., pattern=TREE_ID_PATTERN),
    graphiti: Graphiti = Depends(get_graphiti),
    _: DBUser = Depends(verify_caller),
):
    """Rebuild one checkout's code graph (:CALLS, :IMPLEMENTS) from the chunks already stored:
    no upload and no embedding. Checkouts built by an older server also rebuild on their next
    sync that changes a file; this runs it now."""
    _validate_repo_key(repo_key)
    try:
        return await code_index.relink_tree(graphiti.driver, repo_key, tree_id)
    except Exception:
        logger.exception("Code graph relink failed for %s/%s", repo_key, tree_id)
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
