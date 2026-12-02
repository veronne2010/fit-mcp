
"""Router ASGI principale di FitWxMCP."""

from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.responses import FileResponse, PlainTextResponse
from starlette.routing import Mount, Route

from api.mcp import app as mcp_app
from api.ui import app as ui_app

INDEX_FILE = Path(__file__).resolve().parent.parent / "index.html"


async def dashboard(request):
    if not INDEX_FILE.is_file():
        return PlainTextResponse("Dashboard file not found", status_code=500)

    return FileResponse(
        INDEX_FILE,
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


async def not_found(request):
    return PlainTextResponse("Not Found", status_code=404)


app = Starlette(
    routes=[
        Route("/", dashboard, methods=["GET", "HEAD"]),
        Mount("/api/ui", app=ui_app),
        Mount("/mcp", app=mcp_app),
        Mount("/api/mcp", app=mcp_app),
        Route(
            "/{path:path}",
            not_found,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        ),
    ]
)
