from __future__ import annotations

from contextlib import asynccontextmanager
from hmac import compare_digest
from pathlib import Path

from mcp.server.transport_security import (
    TransportSecurityMiddleware,
    TransportSecuritySettings,
)
from starlette.requests import Request
from starlette.responses import FileResponse, Response

from .config import Config
from .recording import artifact_path
from .server import create_server


LOCAL_HOSTS = ["127.0.0.1", "localhost", "[::1]"]


class RequireBearerKey:
    def __init__(self, app, key: str, security: TransportSecuritySettings):
        self.app = app
        self.key = key.encode("ascii")
        self.security = TransportSecurityMiddleware(security)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not compare_digest(token.encode(), self.key):
            response = Response("Bearer key required", 401,
                                headers={"WWW-Authenticate": 'Bearer realm="telegram-mcp"'})
        else:
            response = await self.security.validate_request(request)
        if response is not None:
            await response(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def build_http_app(config: Config, key: str, *, allowed_hosts: list[str] | None = None,
                   allowed_origins: list[str] | None = None,
                   upload_dir: Path | None = None):
    if not key or not key.isascii() or any(not 33 <= ord(char) <= 126 for char in key):
        raise ValueError("Set TG_MCP_API_KEY to a nonempty ASCII bearer key without spaces.")
    security = TransportSecuritySettings(
        allowed_hosts=[*LOCAL_HOSTS, *(f"{host}:*" for host in LOCAL_HOSTS),
                       *(allowed_hosts or [])],
        allowed_origins=allowed_origins or [],
    )
    profile = config.profile_dir.resolve()
    uploads = (upload_dir or profile.parent / f"{profile.name or 'profile'}-uploads").resolve()
    server, shutdown = create_server(config, http_security=security, upload_dir=uploads)
    app = server.streamable_http_app()
    sdk_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        try:
            async with sdk_lifespan(application):
                yield
        finally:
            await shutdown()

    async def download(request: Request) -> Response:
        path = artifact_path(config.recordings_dir, request.path_params["run"],
                             request.path_params["filename"])
        if path is None:
            return Response(status_code=404)
        return FileResponse(path, filename=path.name, headers={"Cache-Control": "no-store"})

    app.router.lifespan_context = lifespan
    app.add_route("/artifacts/{run}/{filename}", download, methods=["GET"])
    app.add_middleware(RequireBearerKey, key=key, security=security)
    return app
