"""SQLite engine / session setup.

The database file path can be overridden with the FEST_DB_PATH environment
variable so the same image works both under Docker Compose and in tests.
"""
from __future__ import annotations

import os
from collections.abc import Iterator

from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

DB_PATH = os.environ.get("FEST_DB_PATH", os.path.join("data", "fest.db"))

engine = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False},
    future=True,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Iterator[Session]:
    """FastAPI dependency yielding a request-scoped session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _ensure_legacy_columns(target_engine: Engine) -> None:
    """Add columns introduced after the initial archive to an old database.

    SQLite ``CREATE TABLE`` is skipped for tables that already exist, so a
    database created by the first release keeps its original ``materials``
    table.  Only the (nullable) upload pointer is missing; everything else is
    covered by the new tables.
    """
    inspector = inspect(target_engine)
    if "materials" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("materials")}
    if "current_upload_id" not in columns:
        with target_engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE materials ADD COLUMN current_upload_id INTEGER"
                )
            )


def backfill_legacy_uploads(target_engine: Engine) -> int:
    """Give every old material without an upload a version-1 upload + blocks.

    The old release stored the whole brightness array in
    ``materials.brightness_json``.  That data is copied once into an immutable
    upload split into fixed-length blocks, so old reels stay usable by the
    block-reading computation path.  Returns the number of backfilled reels.
    """
    from app import models
    from app.material_store import BLOCK_FRAMES

    factory = sessionmaker(
        bind=target_engine, autoflush=False, expire_on_commit=False
    )
    backfilled = 0
    with factory() as db:
        materials = db.scalars(
            select(models.Material).where(
                models.Material.current_upload_id.is_(None)
            )
        ).all()
        for material in materials:
            values = material.brightness_json
            if values is None:
                values = [0.0] * int(material.frame_count or 0)
            values = list(values)
            if not values:
                continue  # no frames to expose as an upload
            revision = (
                db.scalar(
                    select(models.MaterialUpload.revision)
                    .where(models.MaterialUpload.material_id == material.id)
                    .order_by(models.MaterialUpload.revision.desc())
                    .limit(1)
                )
                or 0
            )
            material.frame_count = len(values)
            upload = models.MaterialUpload(
                material_id=material.id,
                revision=revision + 1,
                frame_count=len(values),
            )
            db.add(upload)
            db.flush()
            for block_index, frame_start in enumerate(
                range(0, len(values), BLOCK_FRAMES)
            ):
                chunk = values[frame_start : frame_start + BLOCK_FRAMES]
                db.add(
                    models.MaterialBlock(
                        upload_id=upload.id,
                        block_index=block_index,
                        frame_start=frame_start,
                        frame_count=len(chunk),
                        values_json=chunk,
                    )
                )
            material.current_upload_id = upload.id
            backfilled += 1
        if backfilled:
            db.commit()
    return backfilled


def init_db(
    target_engine: Engine | None = None, db_path: str | None = None
) -> None:
    """Create tables, upgrade an old database in place, backfill legacy reels.

    ``target_engine`` defaults to the module engine; tests may pass their own.
    """
    # Import models so they register on Base before create_all.
    from app import models

    assert models is not None
    target_engine = target_engine or engine
    path = db_path or DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    Base.metadata.create_all(bind=target_engine)
    _ensure_legacy_columns(target_engine)
    backfill_legacy_uploads(target_engine)
