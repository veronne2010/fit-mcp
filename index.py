"""Root ASGI entrypoint for Vercel; preserves incoming URL paths."""
from api.router import app

__all__ = ["app"]
