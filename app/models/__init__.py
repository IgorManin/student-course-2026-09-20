"""Регистрация ORM-моделей в ``Base.metadata`` (импортируется alembic env.py)."""

from __future__ import annotations

from app.models.knowledge import KBChunk, KBDocument
from app.models.reference import Client, Price, ServiceZone
from app.models.request import Request

__all__ = ["Client", "KBChunk", "KBDocument", "Price", "Request", "ServiceZone"]
