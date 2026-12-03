"""Conventional Vercel Python Function entrypoint (ASGI)."""
from api.router import app

__all__ = ["app"]
