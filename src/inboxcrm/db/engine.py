"""Engine creation shared by all services."""

from __future__ import annotations

from sqlalchemy import Engine, create_engine


def make_engine(url: str) -> Engine:
    """Create a small pooled engine; `pool_pre_ping` survives database restarts."""
    return create_engine(url, pool_size=5, max_overflow=5, pool_pre_ping=True)
