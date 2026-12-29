"""The whole service in one process: REST API, MCP at /mcp, the job workers and the frontend."""

import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from app.config import settings
from app.logging_config import RequestIdMiddleware, setup_logging

# Before any other app import, so module-level loggers bind to the configured root handler.
setup_logging(level=settings.log_level, json_output=settings.log_json)
logger = logging.getLogger(__name__)

from app.auth import get_current_user, get_password_hash, hash_api_key, verify_password  # noqa: E402
from app.dependencies import AnyTextResponse  # noqa: E402
from app.mcp_app import build_mcp_app  # noqa: E402
from app.models.database import (  # noqa: E402
    DBAPIKey,
    DBProject,
    DBSchemaMark,
    DBTokenUsage,
    DBUser,
    SessionLocal,
    engine,
    init_db,
)
from app.routes import (  # noqa: E402
    api_keys,
    auth_routes,
    code,
    graph,
    health,
    hooks,
    memory,
    projects,
    work,
)
from app.groups import backfill_groups  # noqa: E402
from app.services.code_index import ask_vector_size, init_code_indexes  # noqa: E402
from app.services.graphiti_service import flush_token_usage, init_graphiti  # noqa: E402
from app.services.search_meaning import create_vector_indexes  # noqa: E402
from app.worker import start_workers, stop_workers  # noqa: E402


def seed_defaults(db) -> None:
    """Make the admin row match the env, and create the demo project and counters if absent."""
    if settings.admin_password in ("change-me", "your-strong-password"):
        logger.error("ADMIN_PASSWORD is the one of the example, which everybody can read. Change it.")
    if not settings.admin_password.strip():
        logger.error("ADMIN_PASSWORD is empty: nobody can sign in until it is set. API keys go on working.")
    admin = db.query(DBUser).filter(DBUser.username == settings.admin_username).first()
    if admin is None:
        admin = DBUser(username=settings.admin_username, role="admin",
                       hashed_password=get_password_hash(settings.admin_password))
        db.add(admin)
        db.commit()
        logger.info("Created admin user %r", settings.admin_username)
    elif not verify_password(settings.admin_password, admin.hashed_password):
        # The env is the source of truth: changing ADMIN_PASSWORD and restarting changes it.
        admin.hashed_password = get_password_hash(settings.admin_password)
        db.commit()
        logger.info("Admin password updated from ADMIN_PASSWORD")

    # ADMIN_USERNAME changed: keys created under the old name move to the new one.
    db.query(DBAPIKey).filter(DBAPIKey.user_id != admin.id).update({"user_id": admin.id})
    # The old name must not sign in any more: the login may have been changed because it leaked.
    db.query(DBUser).filter(DBUser.id != admin.id).delete()

    if settings.default_admin_key:
        hashed = hash_api_key(settings.default_admin_key)
        # One that was revoked in the dashboard stays revoked, see revoke_api_key.
        known = db.query(DBAPIKey).filter(DBAPIKey.hashed_key == hashed).first()
        if known is None and db.get(DBSchemaMark, f"revoked:{hashed}") is None:
            key = settings.default_admin_key
            db.add(DBAPIKey(hashed_key=hashed, prefix=f"{key[:12]}...{key[-5:]}",
                            name="Default key (DEFAULT_ADMIN_KEY)", user_id=admin.id))

    if db.query(DBProject).count() == 0:
        db.add(DBProject(id="demo-project", name="Demo Project"))
    if db.query(DBTokenUsage).count() == 0:
        db.add(DBTokenUsage(id=1, input_tokens=0, output_tokens=0))
    db.commit()


mcp_app = build_mcp_app()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    db = SessionLocal()
    try:
        seed_defaults(db)
    finally:
        db.close()

    graphiti = await init_graphiti()
    app.state.graphiti = graphiti
    await init_code_indexes(graphiti.driver)
    await create_vector_indexes(graphiti.driver, await ask_vector_size(graphiti))
    try:
        await backfill_groups(graphiti)
    except Exception:
        # Not marked done, so it runs again on the next start. Until then aggregate reads see
        # the bare project group and agent subgroups written since this version, not older ones.
        logger.exception("Registering existing group ids failed; agent subgroups written "
                         "before this version are missing from project-wide reads")
    workers = start_workers()
    # Which database it is, as one that is started in another directory may have found another.
    logger.info("Ready on %s:%d with %s", settings.host, settings.port, engine.url)
    try:
        # Starlette does not run a sub-app's lifespan, and FastMCP's session manager needs its
        # task group started — so the MCP lifespan is entered here, around the whole service.
        async with mcp_app.lifespan(mcp_app):
            yield
    finally:
        flush_token_usage(force=True)  # first: the process may be killed while a job is waited for
        stop_workers(workers)
        flush_token_usage(force=True)
        await graphiti.close()


def create_app() -> FastAPI:
    # The docs need a session token like every other protected route; FastAPI's own unguarded
    # copies are disabled.
    application = FastAPI(
        title="Memory Zone", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
        default_response_class=AnyTextResponse,
    )

    @application.exception_handler(RequestValidationError)
    async def invalid(_, exc: RequestValidationError):
        # As FastAPI answers it, but it repeats the input, which may be a path of any kind.
        return AnyTextResponse({"detail": jsonable_encoder(exc.errors())}, status_code=422)

    @application.exception_handler(HTTPException)
    async def refused(request, exc: HTTPException):
        # A file is put into the temporary directory on its way in. FastAPI calls it an error in
        # the body when there is none, or when it is full.
        if exc.status_code == 400 and isinstance(exc.__cause__, OSError):
            logger.error("An upload could not be kept in the temporary directory: %s", exc.__cause__)
            exc = HTTPException(status_code=507, detail=(
                "The server has no room for the file in its temporary directory (TMPDIR, or /tmp). "
                "The file itself is fine."))
        return await http_exception_handler(request, exc)

    @application.get("/openapi.json", include_in_schema=False)
    def openapi_schema(_: DBUser = Depends(get_current_user)):
        return application.openapi()

    @application.get("/docs", include_in_schema=False)
    def swagger_ui(_: DBUser = Depends(get_current_user)):
        return get_swagger_ui_html(openapi_url="/openapi.json", title="Memory Zone")

    application.add_middleware(RequestIdMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    for r in (health, auth_routes, memory, projects, graph, api_keys, code, hooks, work):
        application.include_router(r.router)

    # The built frontend (Next.js static export). Last, so every API route wins over it.
    if os.path.isdir(settings.static_dir):
        application.mount("/", StaticFiles(directory=settings.static_dir, html=True), name="ui")
    else:
        logger.warning("No frontend at %r; serving the API only", settings.static_dir)

    return application


api = create_app()


async def app(scope, receive, send):
    """Route /mcp to the MCP app and everything else (lifespan included) to the API.

    Dispatched here rather than with ``api.mount("/mcp", ...)``: a mount answers the bare
    ``/mcp`` with a redirect to ``/mcp/``, which several MCP clients do not follow on a POST.
    """
    path = scope.get("path", "")
    if scope["type"] == "http" and (path == "/mcp" or path.startswith("/mcp/")):
        await mcp_app(scope, receive, send)
    else:
        await api(scope, receive, send)
