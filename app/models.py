"""ORM models for materials, edit lists, review lists and review records."""
from __future__ import annotations

import datetime as _dt

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


class Material(Base):
    """A source reel (素材), pointing at its newest committed upload.

    ``frame_count`` mirrors the current upload's frame count.  The legacy
    ``brightness_json`` is the legacy whole-reel column.  It stays nullable
    so databases created before per-frame blocks still accept material
    inserts; the computation path never reads it, and on startup old values
    are copied once into blocks (see ``backfill_legacy_uploads``).  New
    uploads do not write it, so it is ``NULL`` for reels uploaded today.
    """

    __tablename__ = "materials"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    frame_count: Mapped[int] = mapped_column(Integer, nullable=False)
    brightness_json: Mapped[list[float] | None] = mapped_column(
        JSON, nullable=True
    )
    current_upload_id: Mapped[int | None] = mapped_column(
        ForeignKey("material_uploads.id"), nullable=True
    )
    created_at: Mapped[_dt.datetime] = mapped_column(DateTime, default=_utcnow)

    segments: Mapped[list["Segment"]] = relationship(back_populates="material")
    current_upload: Mapped["MaterialUpload | None"] = relationship(
        foreign_keys=[current_upload_id]
    )


class MaterialUpload(Base):
    """One immutable, committed upload of a reel (whole per-frame array).

    Every POST /materials appends a new row.  A computation pins one upload id
    per reel and uses its ``frame_count`` for range checks and its blocks for
    brightness; a later overwrite never mutates it.
    """

    __tablename__ = "material_uploads"
    __table_args__ = (UniqueConstraint("material_id", "revision"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    material_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    frame_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[_dt.datetime] = mapped_column(DateTime, default=_utcnow)

    blocks: Mapped[list["MaterialBlock"]] = relationship(
        back_populates="upload",
        cascade="all, delete-orphan",
        order_by="MaterialBlock.block_index",
    )


class MaterialBlock(Base):
    """A fixed-length slice of one upload's brightness array."""

    __tablename__ = "material_blocks"
    __table_args__ = (UniqueConstraint("upload_id", "block_index"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    upload_id: Mapped[int] = mapped_column(
        ForeignKey("material_uploads.id", ondelete="CASCADE"), index=True
    )
    block_index: Mapped[int] = mapped_column(Integer, nullable=False)
    frame_start: Mapped[int] = mapped_column(Integer, nullable=False)
    frame_count: Mapped[int] = mapped_column(Integer, nullable=False)
    values_json: Mapped[list[float]] = mapped_column(JSON, nullable=False)

    upload: Mapped[MaterialUpload] = relationship(back_populates="blocks")


class EditList(Base):
    """One version of a 剪辑单. Each POST creates a new immutable version."""

    __tablename__ = "edit_lists"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[_dt.datetime] = mapped_column(DateTime, default=_utcnow)

    segments: Mapped[list["Segment"]] = relationship(
        back_populates="edit_list",
        cascade="all, delete-orphan",
        order_by="Segment.position",
    )
    review_lists: Mapped[list["ReviewList"]] = relationship(back_populates="edit_list")


class Segment(Base):
    """A segment (片段) on the spliced timeline.

    ``segment_no`` is the independent 片段编号 given by the edit desk; the same
    material may be pulled in repeatedly. ``src_start``/``src_end`` are
    inclusive source-frame indices.
    """

    __tablename__ = "segments"
    __table_args__ = (UniqueConstraint("edit_list_id", "segment_no"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    edit_list_id: Mapped[int] = mapped_column(
        ForeignKey("edit_lists.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    segment_no: Mapped[int] = mapped_column(Integer, nullable=False)
    material_id: Mapped[str] = mapped_column(
        ForeignKey("materials.id"), nullable=False
    )
    src_start: Mapped[int] = mapped_column(Integer, nullable=False)
    src_end: Mapped[int] = mapped_column(Integer, nullable=False)

    edit_list: Mapped[EditList] = relationship(back_populates="segments")
    material: Mapped[Material] = relationship(back_populates="segments")


class ReviewList(Base):
    """A computed 复看清单 for one (edit list version, N, D, K) setting."""

    __tablename__ = "review_lists"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    edit_list_id: Mapped[int] = mapped_column(
        ForeignKey("edit_lists.id"), index=True
    )
    window_size: Mapped[int] = mapped_column(Integer, nullable=False)
    stride: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    threshold: Mapped[float] = mapped_column(Float, nullable=False)
    max_allowed: Mapped[int] = mapped_column(Integer, nullable=False)
    total_frames: Mapped[int] = mapped_column(Integer, nullable=False)
    flagged_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[_dt.datetime] = mapped_column(DateTime, default=_utcnow)

    edit_list: Mapped[EditList] = relationship(back_populates="review_lists")
    windows: Mapped[list["ReviewWindow"]] = relationship(
        back_populates="review_list",
        cascade="all, delete-orphan",
        order_by="ReviewWindow.start_frame",
    )


class ReviewWindow(Base):
    """One flagged N-frame window inside a review list."""

    __tablename__ = "review_windows"
    __table_args__ = (UniqueConstraint("review_list_id", "window_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_list_id: Mapped[int] = mapped_column(
        ForeignKey("review_lists.id", ondelete="CASCADE"), index=True
    )
    start_frame: Mapped[int] = mapped_column(Integer, nullable=False)
    end_frame: Mapped[int] = mapped_column(Integer, nullable=False)
    # Content identity: segment/source-frame sequence, independent of position.
    window_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    jump_count: Mapped[int] = mapped_column(Integer, nullable=False)
    cut_jump_count: Mapped[int] = mapped_column(Integer, nullable=False)
    contains_cut: Mapped[bool] = mapped_column(Boolean, nullable=False)
    inherited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    review_list: Mapped[ReviewList] = relationship(back_populates="windows")
    jumps: Mapped[list["WindowJump"]] = relationship(
        back_populates="window",
        cascade="all, delete-orphan",
        order_by="WindowJump.pair_index",
    )


class WindowJump(Base):
    """A single over-threshold adjacent pair inside a flagged window."""

    __tablename__ = "window_jumps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    window_id: Mapped[int] = mapped_column(
        ForeignKey("review_windows.id", ondelete="CASCADE"), index=True
    )
    pair_index: Mapped[int] = mapped_column(Integer, nullable=False)
    timeline_frame: Mapped[int] = mapped_column(Integer, nullable=False)
    brightness_before: Mapped[float] = mapped_column(Float, nullable=False)
    brightness_after: Mapped[float] = mapped_column(Float, nullable=False)
    abs_diff: Mapped[float] = mapped_column(Float, nullable=False)
    is_cut: Mapped[bool] = mapped_column(Boolean, nullable=False)
    cut_segment_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    left_material_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    left_src_frame: Mapped[int | None] = mapped_column(Integer, nullable=True)
    right_material_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    right_src_frame: Mapped[int | None] = mapped_column(Integer, nullable=True)

    window: Mapped[ReviewWindow] = relationship(back_populates="jumps")


class WindowReview(Base):
    """Review-record ledger keyed by window content identity (window_key).

    A record follows the window across re-edits as long as its segment and
    source-frame sequence is unchanged. When a window is re-cut, recomputation
    flips ``status`` to ``returned`` (旧页提交退回).
    """

    __tablename__ = "window_reviews"
    __table_args__ = (UniqueConstraint("window_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    window_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[_dt.datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[_dt.datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow
    )
    last_seen_review_list_id: Mapped[int | None] = mapped_column(
        ForeignKey("review_lists.id"), nullable=True
    )
