"""nginx's access check (``auth_request``), before a cached image is sent or stored."""

from starlette.types import ASGIApp, Message, Receive, Scope, Send

PREFIX = "/_access"
CHECK_SCOPE_KEY = "app.access_check"
ALLOWED, REFUSED = 204, 403


def is_allowed_check(path: str, status: int) -> bool:
    """The answer of a check that said yes."""
    return status == ALLOWED and path.startswith(PREFIX)


class AccessGate:
    """ASGI middleware: under ``PREFIX``, the real route as an access check only."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap ``app``."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """204 or 403 for an access check; any other request goes through untouched."""
        if scope["type"] != "http" or not scope["path"].startswith(PREFIX):
            await self.app(scope, receive, send)
            return

        answered = False

        async def yes_or_no(message: Message) -> None:
            nonlocal answered
            # One "no" for every refusal: auth_request fails on any other status.
            if message["type"] == "http.response.start":
                answered = True
                if message["status"] != ALLOWED:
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
