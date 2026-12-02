"""nginx's access check (``auth_request``), before a cached image is sent or stored."""

import base64

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.application.previews import Plan

PREFIX = "/_access"
CHECK_SCOPE_KEY = "app.access_check"
PLAN_HEADER = "x-preview-plan"
ALLOWED, REFUSED, UNAVAILABLE = 204, 403, 503


def plan_header(plan: Plan) -> str:
    """The plan an allowed check read, as one header line for nginx to pass on."""
    return base64.urlsafe_b64encode(plan.model_dump_json().encode()).decode()


def forwarded_plan(request: Request) -> Plan | None:
    """The plan the check read: a miss then reads entitycore's metadata once, not twice.

    Trusted: nginx sets the header on every request it proxies (``includes/proxy.conf``), and
    the download still goes to entitycore with the caller's token.
    """
    value = request.headers.get(PLAN_HEADER)
    return Plan.model_validate_json(base64.urlsafe_b64decode(value)) if value else None


def is_allowed_check(path: str, status: int) -> bool:
    """The answer of a check that said yes."""
    return status == ALLOWED and path.startswith(PREFIX)


class AccessGate:
    """ASGI middleware: under ``PREFIX``, the real route as an access check only."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap ``app``."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """204, 403 or 503 for an access check; any other request goes through untouched."""
        if scope["type"] != "http" or not scope["path"].startswith(PREFIX):
            await self.app(scope, receive, send)
            return

        answered = False

        async def yes_or_no(message: Message) -> None:
            nonlocal answered
            # One "no" for every refusal: auth_request fails on any other status. A 503 passes:
            # nginx answers it (error_page 500) without asking a struggling entitycore again.
            if message["type"] == "http.response.start":
                answered = True
                if message["status"] not in {ALLOWED, UNAVAILABLE}:
                    message = {**message, "status": REFUSED}
            await send(message)

        path = scope["path"].removeprefix(PREFIX)
        try:
            await self.app({**scope, "path": path, CHECK_SCOPE_KEY: True}, receive, yes_or_no)
        except Exception:
            if not answered:
                await yes_or_no({"type": "http.response.start", "status": REFUSED, "headers": []})
                await yes_or_no({"type": "http.response.body", "body": b""})
            raise
