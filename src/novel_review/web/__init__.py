"""Server-rendered review UI (FastAPI + Jinja2, no JavaScript required)."""
from .app import create_app

__all__ = ["create_app"]
