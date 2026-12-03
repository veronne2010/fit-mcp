"""Vercel ASGI entrypoint for FitWxMCP Web."""
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Install Neon/S3 persistence adapters before importing the web application.
import fitwx_platform  # noqa: F401
from webapp import app
