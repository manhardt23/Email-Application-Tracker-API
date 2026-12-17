import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Route
from starlette.staticfiles import StaticFiles

from app.api.v1.stats import router as stats_router
from app.db import models
from app.db.database import engine
from app.db.demo_schema import ensure_demo_schema
from app.db.ensure_schema import (
    apply_drop_finder_profile,
    apply_imap_fetch_failures,
    apply_job_events,
    apply_job_importance_score,
    apply_pending_title_duplicates,
    apply_review_candidates,
)
from app.demo.entry import render_demo_entry
from app.demo.seed import demo_reset_loop
from app.mcp.auth import mcp_credential_configured
from app.mcp.server import build_mcp, protected_mcp_app
from app.middleware.rate_limit import configure_rate_limiting

logger = logging.getLogger(__name__)


class SPAStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404:
                raise
            if path.startswith(("api/", "docs", "openapi.json", "redoc", "stats", "mcp")):
                raise
            return await super().get_response("index.html", scope)


def create_app() -> FastAPI:
    frontend_dist = Path(__file__).resolve().parent.parent / "frontend" / "dist"
    mcp = build_mcp()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Ensure tables exist on startup.
        # Phase 2 will replace this with `alembic upgrade head`.
        # create_all does not alter an existing table, so an old database is
        # still missing dismissed until 005 runs, importance_score until 006
        # runs, job_events (with ON DELETE CASCADE) until 007 runs, and
        # imap_fetch_failures until 008 runs,
        # email_analyses.review_candidates until 009 runs, and
        # unique_company_position until 010 replaces it with a partial index.
        models.Base.metadata.create_all(bind=engine)
        apply_drop_finder_profile(engine)
        apply_job_importance_score(engine)
        apply_job_events(engine)
        apply_imap_fetch_failures(engine)
        apply_review_candidates(engine)
        apply_pending_title_duplicates(engine)
        demo_ready = False
        try:
            ensure_demo_schema(engine)
            demo_ready = engine.dialect.name == "postgresql"
        except Exception:
            logger.exception(
                "Demo schema was not prepared. Demo requests will fail closed."
            )
        if not mcp_credential_configured():
            logger.warning(
                "MCP_BEARER_TOKEN is not set. MCP requests are rejected until it is configured."
            )
        stop_demo_reset = asyncio.Event()
        demo_task = None
        if demo_ready:
            demo_task = asyncio.create_task(demo_reset_loop(engine, stop_demo_reset))
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            stop_demo_reset.set()
            if demo_task is not None:
                demo_task.cancel()
                try:
                    await demo_task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(
        title="Email Application Tracker",
        version="0.1.0",
        lifespan=lifespan,
    )
    from app.api.v1.router import api_router

    configure_rate_limiting(app)

    app.include_router(api_router, prefix="/api/v1")
    app.include_router(stats_router, prefix="/stats", tags=["stats"])
    # A route, not a mount: Starlette mounts only match /mcp/..., and the SPA
    # mount would otherwise catch a client calling /mcp.
    mcp_asgi = protected_mcp_app(mcp)
    app.router.routes.append(
        Route(
            "/mcp",
            endpoint=mcp_asgi,
            methods=["GET", "POST", "DELETE"],
            include_in_schema=False,
            name="mcp",
        )
    )
    app.router.routes.append(
        Route(
            "/mcp/",
            endpoint=mcp_asgi,
            methods=["GET", "POST", "DELETE"],
            include_in_schema=False,
            name="mcp-slash",
        )
    )

    def demo_entry():
        return render_demo_entry(frontend_dist / "index.html")

    app.add_api_route(
        "/demo",
        demo_entry,
        methods=["GET"],
        include_in_schema=False,
        name="demo-entry",
    )
    app.mount(
        "/",
        SPAStaticFiles(directory=str(frontend_dist), check_dir=False, html=True),
        name="frontend",
    )
    return app


app = create_app()
