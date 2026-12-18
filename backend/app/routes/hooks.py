"""Serves the zero-dependency auto-hook script for Git and Claude Code integration.

The script itself contains zero credentials — callers store ``MZ_API_KEY`` locally in
``~/.config/memory-zone/env`` (mode 0600) or ``~/.kode/.env`` so API keys never appear in URLs
or Git-tracked hook files.
"""

import hashlib
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

router = APIRouter(prefix="/hooks", tags=["Auto-Hooks"])

_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "mz_auto_hook.py"


@router.get("/mz_auto_hook.py", response_class=PlainTextResponse)
def download_auto_hook_script():
    """Download the standalone Python 3 stdlib auto-hook runner."""
    if not _SCRIPT_PATH.is_file():
        raise HTTPException(status_code=404, detail="Auto-hook script not found")
    body = _SCRIPT_PATH.read_text(encoding="utf-8")
    etag = f'"{hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]}"'
    return PlainTextResponse(
        content=body,
        media_type="text/x-python; charset=utf-8",
        headers={"ETag": etag, "Cache-Control": "no-cache"},
    )
