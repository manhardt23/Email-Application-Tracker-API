"""Streamable HTTP MCP server. Auth is a long-lived bearer, not a user login."""

from __future__ import annotations

from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.mcp import tools as tool_impls
from app.mcp.auth import credential_is_valid
from app.middleware.rate_limit import limiter

_INSTRUCTIONS = (
    "Read applications, manage job suggestions, and schedule job events. "
    "There is no job-finder profile. "
    "Set importance_score from 0 to 100 for how important it is that Jacob apply. "
    "The app does not calculate the score. "
    "Job-site logins are not available. "
    "Event times with no offset are America/New_York. An offset is kept. "
    "add_event returns the existing event when the job, type, and start match. "
    "This server cannot send or check email, run a backfill, manage users, "
    "delete applications or emails, or change secrets. "
    "remove_event deletes one job event."
)

_EVENT_TYPE = Literal["interview", "assessment", "application_due", "task_due", "other"]


class McpBearerMiddleware:
    """Reject the request unless Authorization is the configured MCP bearer."""

    def __init__(self, app: ASGIApp):
        self.app = app
        # slowapi names the matched endpoint as module.__name__. An ASGI instance
        # has no __name__, so a /mcp call raised AttributeError and returned 500
        # before this bearer check could answer 401.
        self.__name__ = "mcp_endpoint"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if not credential_is_valid(Headers(scope=scope).get("authorization")):
            response = JSONResponse(
                status_code=401,
                content={"detail": "Invalid or missing MCP credential"},
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def build_mcp() -> FastMCP:
    mcp = FastMCP(
        "Email Application Tracker",
        instructions=_INSTRUCTIONS,
        host="0.0.0.0",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool()
    def list_applications(
        limit: Annotated[
            int, Field(ge=1, le=1000, description="Maximum rows, from 1 to 1000.")
        ] = 1000,
        offset: Annotated[int, Field(ge=0, description="Rows to skip.")] = 0,
    ) -> dict:
        """List tracked applications as company, title, and stage.

        Each item also has id. Use the list to skip roles that are already
        applications. Does not return email content.
        """
        return tool_impls.list_applications(limit=limit, offset=offset)

    @mcp.tool()
    def get_application(
        application_id: Annotated[int, Field(ge=1, description="Application id.")],
    ) -> dict:
        """Get one application: company, title, stage, notes, and dates. No emails."""
        return tool_impls.get_application(application_id)

    @mcp.tool()
    def list_job_suggestions() -> dict:
        """List stored job suggestions.

        Hides roles that match an application and suggestions that were dismissed.
        Each item includes importance_score from 0 to 100, or null when it has
        not been scored. Highest scores come first. Unscored rows stay last.
        """
        return tool_impls.list_job_suggestions()

    @mcp.tool()
    def create_job_suggestion(
        title: Annotated[str, Field(description="Job title.")],
        company: Annotated[str, Field(description="Company name.")],
        apply_url: Annotated[str, Field(description="http or https application link.")],
        pay: Annotated[str | None, Field(description="Pay text, or omit when unknown.")] = None,
        requirements_summary: Annotated[str, Field(description="Short requirements text.")] = "",
        importance_score: Annotated[
            int | None,
            Field(
                ge=0,
                le=100,
                description=(
                    "How important it is that Jacob apply, from 0 to 100. "
                    "Omit to leave the score empty. The app does not calculate it."
                ),
            ),
        ] = None,
    ) -> dict:
        """Create one job suggestion. Does not search the web and stores no site login."""
        return tool_impls.create_job_suggestion(
            title=title,
            company=company,
            apply_url=apply_url,
            pay=pay,
            requirements_summary=requirements_summary,
            importance_score=importance_score,
        )

    @mcp.tool()
    def update_job_suggestion(
        suggestion_id: Annotated[int, Field(ge=1, description="Suggestion id.")],
        title: Annotated[str | None, Field(description="New title. Omit to leave it.")] = None,
        company: Annotated[str | None, Field(description="New company. Omit to leave it.")] = None,
        pay: Annotated[
            str | None,
            Field(description="New pay text. Pass an empty string to clear it. Omit to leave it."),
        ] = None,
        requirements_summary: Annotated[
            str | None, Field(description="New requirements text. Omit to leave it.")
        ] = None,
        apply_url: Annotated[
            str | None, Field(description="New http or https link. Omit to leave it.")
        ] = None,
        importance_score: Annotated[
            int | None,
            Field(
                ge=0,
                le=100,
                description=(
                    "How important it is that Jacob apply, from 0 to 100. "
                    "Omit to leave the stored score unchanged. "
                    "The app does not calculate it."
                ),
            ),
        ] = None,
    ) -> dict:
        """Update one job suggestion. Does not delete it."""
        return tool_impls.update_job_suggestion(
            suggestion_id,
            title=title,
            company=company,
            pay=pay,
            requirements_summary=requirements_summary,
            apply_url=apply_url,
            importance_score=importance_score,
        )

    @mcp.tool()
    def add_event(
        event_type: Annotated[
            _EVENT_TYPE,
            Field(
                description=(
                    "interview, assessment, application_due, task_due, or other."
                )
            ),
        ],
        start: Annotated[
            str,
            Field(
                description=(
                    "Start or due time as an ISO datetime. "
                    "A value with no offset is America/New_York. An offset is kept."
                )
            ),
        ],
        application_id: Annotated[
            int | None,
            Field(description="Tracker application id. This is the job."),
        ] = None,
        company: Annotated[
            str | None,
            Field(
                description=(
                    "Company name. Pass with title when application_id is omitted. "
                    "If more than one job matches, the call fails and does not guess."
                )
            ),
        ] = None,
        title: Annotated[
            str | None,
            Field(description="Job title. Pass with company when application_id is omitted."),
        ] = None,
        end: Annotated[
            str | None,
            Field(
                description=(
                    "Optional end time as an ISO datetime. "
                    "A value with no offset is America/New_York. An offset is kept."
                )
            ),
        ] = None,
        duration_minutes: Annotated[
            int | None,
            Field(ge=1, description="Optional duration in minutes, when there is no end time."),
        ] = None,
        notes: Annotated[str | None, Field(description="Optional notes.")] = None,
        link: Annotated[
            str | None, Field(description="Optional http or https link.")
        ] = None,
    ) -> dict:
        """Add an interview, assessment, or due date on a tracker job.

        The same job, event type, and start time returns the existing event.
        """
        return tool_impls.add_event(
            event_type=event_type,
            start=start,
            application_id=application_id,
            company=company,
            title=title,
            end=end,
            duration_minutes=duration_minutes,
            notes=notes,
            link=link,
        )

    @mcp.tool()
    def update_event(
        event_id: Annotated[int, Field(ge=1, description="Event id.")],
        event_type: Annotated[
            _EVENT_TYPE | None,
            Field(description="New type. Omit to leave it."),
        ] = None,
        start: Annotated[
            str | None,
            Field(
                description=(
                    "New start or due time, ISO. "
                    "No offset means America/New_York. Omit to leave it."
                )
            ),
        ] = None,
        end: Annotated[
            str | None,
            Field(
                description=(
                    "New end time, ISO. No offset means America/New_York. "
                    "Pass an empty string to clear it. Omit to leave it."
                )
            ),
        ] = None,
        duration_minutes: Annotated[
            int | None,
            Field(ge=1, description="New duration in minutes. Omit to leave it."),
        ] = None,
        notes: Annotated[
            str | None,
            Field(description="New notes. Pass an empty string to clear them. Omit to leave them."),
        ] = None,
        link: Annotated[
            str | None,
            Field(
                description=(
                    "New http or https link. Pass an empty string to clear it. Omit to leave it."
                )
            ),
        ] = None,
    ) -> dict:
        """Update one job event. Does not delete it."""
        return tool_impls.update_event(
            event_id,
            event_type=event_type,
            start=start,
            end=end,
            duration_minutes=duration_minutes,
            notes=notes,
            link=link,
        )

    @mcp.tool()
    def list_events(
        application_id: Annotated[
            int | None,
            Field(description="Only events for this tracker application id."),
        ] = None,
        company: Annotated[
            str | None,
            Field(
                description=(
                    "Company name. Pass with title to filter to one job. "
                    "If more than one job matches, the call fails and does not guess."
                )
            ),
        ] = None,
        title: Annotated[
            str | None,
            Field(description="Job title. Pass with company to filter to one job."),
        ] = None,
        event_type: Annotated[
            _EVENT_TYPE | None,
            Field(description="Only this type. Omit for every type."),
        ] = None,
        range_start: Annotated[
            str | None,
            Field(
                description=(
                    "Include events at or after this ISO time. "
                    "No offset means America/New_York."
                )
            ),
        ] = None,
        range_end: Annotated[
            str | None,
            Field(
                description=(
                    "Include events at or before this ISO time. "
                    "No offset means America/New_York."
                )
            ),
        ] = None,
        upcoming: Annotated[
            bool,
            Field(description="When true, only events that have not started yet."),
        ] = False,
    ) -> dict:
        """List job events. Filter by job, type, date range, or upcoming only."""
        return tool_impls.list_events(
            application_id=application_id,
            company=company,
            title=title,
            event_type=event_type,
            range_start=range_start,
            range_end=range_end,
            upcoming=upcoming,
        )

    @mcp.tool()
    def remove_event(
        event_id: Annotated[int, Field(ge=1, description="Event id.")],
    ) -> dict:
        """Delete one job event. Does not delete the application."""
        return tool_impls.remove_event(event_id)

    return mcp


def protected_mcp_app(mcp: FastMCP) -> ASGIApp:
    """ASGI app for streamable HTTP, wrapped with the bearer check.

    Call this before the process starts serving so the session manager exists.
    The caller runs ``mcp.session_manager.run()`` in the FastAPI lifespan.
    """
    mcp.streamable_http_app()
    endpoint = McpBearerMiddleware(StreamableHTTPASGIApp(mcp.session_manager))
    # Register the name only. exempt() also returns a sync wrapper, which
    # Starlette would treat as a request function instead of this ASGI app.
    limiter.exempt(endpoint)
    return endpoint
