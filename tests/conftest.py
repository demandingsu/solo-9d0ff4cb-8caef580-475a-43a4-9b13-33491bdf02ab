"""Pytest setup: point the default engine's DB path at a temp file.

The app's lifespan calls init_db() on the module-level engine even though the
request session is overridden in the fixture; redirect its path so no
data/fest.db is created inside the working tree during tests.
"""
from __future__ import annotations

import tempfile

from app import database

_TMP_DB = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
database.DB_PATH = _TMP_DB.name
database.engine = database.create_engine(
    f"sqlite:///{database.DB_PATH}",
    connect_args={"check_same_thread": False},
    future=True,
)
database.SessionLocal.configure(bind=database.engine)
