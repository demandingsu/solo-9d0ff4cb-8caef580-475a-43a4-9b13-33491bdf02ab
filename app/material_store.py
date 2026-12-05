"""Material storage: immutable uploads plus fixed-length brightness blocks.

Design notes
------------
* Every ``POST /materials`` (the public upload format is unchanged: one array
  of per-frame brightness) creates a *new, immutable* ``MaterialUpload`` row.
  The material row only points at the newest committed upload.
* Brightness is split into fixed-length blocks (``BLOCK_FRAMES`` frames per
  row).  A computation pins one upload id per reel and reads only the blocks
  that intersect the edit-list segments; it never loads a whole reel.
* Because upload rows and their blocks are immutable, a pinned upload remains
  readable (with its original frame count) even if a same-named material is
  overwritten while the read is in progress.  The next computation resolves
  the newly committed upload and therefore sees the new data.
* Every read validates the selected range against the **pinned upload's**
  frame count.  On failure ``EditError`` is raised before the review list is
  written, so the caller can roll back and keep old lists / review records.
"""
from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app import models

BLOCK_FRAMES = 256


class EditError(ValueError):
    """Raised when an edit list or a material read is invalid / out of range."""


def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


@dataclass(frozen=True)
class ReelSnapshot:
    """One reel pinned to a single committed upload for one computation."""

    material_id: str
    upload_id: int
    frame_count: int


def split_blocks(brightness: list[float]):
    """Yield ``(block_index, frame_start, values)`` for a brightness array."""
    for block_index, frame_start in enumerate(
        range(0, len(brightness), BLOCK_FRAMES)
    ):
        yield (
            block_index,
            frame_start,
            list(brightness[frame_start : frame_start + BLOCK_FRAMES]),
        )


def _next_revision(db: Session, material_id: str) -> int:
    return (
        db.scalar(
            select(func.max(models.MaterialUpload.revision)).where(
                models.MaterialUpload.material_id == material_id
            )
        )
        or 0
    )


def _store_blocks(
    db: Session, upload: models.MaterialUpload, values: list[float]
) -> None:
    for block_index, frame_start, block_values in split_blocks(values):
        db.add(
            models.MaterialBlock(
                upload_id=upload.id,
                block_index=block_index,
                frame_start=frame_start,
                frame_count=len(block_values),
                values_json=block_values,
            )
        )


def write_upload(
    db: Session, material_id: str, brightness: list[float]
) -> tuple[models.MaterialUpload, models.Material]:
    """Persist a new immutable upload and make it the current one.

    The upload row, all brightness blocks and the material's ``frame_count`` /
    ``current_upload_id`` pointer are flushed together; the caller commits them
    in one transaction, so frame count and brightness always belong to the
    same committed upload.
    """
    values = list(brightness)
    if not values:
        raise EditError("亮度数组不能为空")

    material = db.get(models.Material, material_id)
    if material is None:
        # ``brightness_json`` may be NOT NULL in databases created by the
        # first release: satisfy it with an empty array.  New uploads never
        # put per-frame data there; brightness lives in blocks only.
        material = models.Material(
            id=material_id,
            frame_count=len(values),
            brightness_json=[],
            created_at=_utcnow(),
        )
        db.add(material)
        db.flush()

    revision = _next_revision(db, material_id)
    upload = models.MaterialUpload(
        material_id=material_id,
        revision=revision + 1,
        frame_count=len(values),
        created_at=_utcnow(),
    )
    db.add(upload)
    db.flush()

    _store_blocks(db, upload, values)

    material.frame_count = len(values)
    material.current_upload_id = upload.id
    db.flush()
    return upload, material


def validate_edit_list_ranges(db: Session, segments) -> None:
    """Validate source-frame ranges using **frame counts only**.

    Used when an edit list is accepted.  Only the frame count of each
    referenced reel's current upload is selected; no brightness is read.
    """
    material_ids = {seg.material_id for seg in segments}
    if not material_ids:
        return
    counts = dict(
        db.execute(
            select(models.Material.id, models.MaterialUpload.frame_count)
            .join(
                models.MaterialUpload,
                and_(
                    models.MaterialUpload.id == models.Material.current_upload_id,
                    models.MaterialUpload.material_id == models.Material.id,
                ),
            )
            .where(models.Material.id.in_(material_ids))
        ).all()
    )
    for seg in segments:
        frame_count = counts.get(seg.material_id)
        if frame_count is None:
            raise EditError(
                f"片段 {seg.segment_no} 引用了不存在的素材 {seg.material_id}"
            )
        if seg.src_start < 0 or seg.src_end < seg.src_start:
            raise EditError(f"片段 {seg.segment_no} 的源帧范围无效")
        if seg.src_end >= frame_count:
            raise EditError(
                f"片段 {seg.segment_no} 的源帧范围 {seg.src_start}-{seg.src_end} "
                f"超出素材 {seg.material_id}（共 {frame_count} 帧）"
            )


def resolve_reel_snapshots(
    db: Session, material_ids: set[str]
) -> dict[str, ReelSnapshot]:
    """Pin each reel to its current committed upload, in one query."""
    if not material_ids:
        return {}
    rows = db.execute(
        select(
            models.Material.id,
            models.MaterialUpload.id,
            models.MaterialUpload.frame_count,
        )
        .join(
            models.MaterialUpload,
            and_(
                models.MaterialUpload.id == models.Material.current_upload_id,
                models.MaterialUpload.material_id == models.Material.id,
            ),
        )
        .where(models.Material.id.in_(material_ids))
    ).all()

    snapshots = {
        material_id: ReelSnapshot(
            material_id=material_id,
            upload_id=upload_id,
            frame_count=frame_count,
        )
        for material_id, upload_id, frame_count in rows
    }
    missing = material_ids - snapshots.keys()
    if missing:
        raise EditError(
            "素材尚未有已提交的上传，无法读取亮度："
            + "、".join(sorted(missing))
        )
    return snapshots


def fetch_blocks(
    db: Session,
    upload_id: int,
    first_block: int,
    last_block: int,
    cache: dict[tuple[int, int], models.MaterialBlock] | None = None,
) -> list[models.MaterialBlock]:
    """Fetch the fixed-length blocks covering an inclusive block range.

    Only blocks intersecting the requested range are selected.  A per
    computation ``cache`` lets repeated segments of the same reel reuse blocks
    without extra queries.
    """
    if first_block > last_block:
        return []
    if cache is None:
        cache = {}

    missing = [
        index
        for index in range(first_block, last_block + 1)
        if (upload_id, index) not in cache
    ]
    if missing:
        rows = db.scalars(
            select(models.MaterialBlock)
            .where(
                models.MaterialBlock.upload_id == upload_id,
                models.MaterialBlock.block_index.in_(missing),
            )
            .order_by(models.MaterialBlock.block_index)
        ).all()
        for row in rows:
            cache[(upload_id, row.block_index)] = row

    blocks = []
    for index in range(first_block, last_block + 1):
        block = cache.get((upload_id, index))
        if block is None:
            raise EditError(
                f"上传 #{upload_id} 缺少帧块 {index}（{first_block}-{last_block}）"
            )
        blocks.append(block)
    return blocks


def load_segment_brightness(
    db: Session,
    snapshot: ReelSnapshot,
    src_start: int,
    src_end: int,
    cache: dict[tuple[int, int], models.MaterialBlock] | None = None,
) -> list[float]:
    """Return brightness for exactly ``[src_start, src_end]`` of one reel.

    The range is checked against the pinned upload's frame count.  Reads are
    performed block-wise at fixed length, so a short excerpt from a long reel
    touches only the blocks that intersect the excerpt (the block itself may
    contain neighbouring frames, which is explicitly allowed).
    """
    if src_start < 0 or src_end < src_start:
        raise EditError(
            f"素材 {snapshot.material_id} 的源帧范围 {src_start}-{src_end} 无效"
        )
    if src_end >= snapshot.frame_count:
        raise EditError(
            f"素材 {snapshot.material_id} 的源帧范围 {src_start}-{src_end} "
            f"超出本次计算固定上传 #{snapshot.upload_id}"
            f"（共 {snapshot.frame_count} 帧）"
        )

    first_block = src_start // BLOCK_FRAMES
    last_block = src_end // BLOCK_FRAMES
    blocks = fetch_blocks(db, snapshot.upload_id, first_block, last_block, cache)
    by_index = {block.block_index: block for block in blocks}

    values: list[float] = []
    for src in range(src_start, src_end + 1):
        block_index = src // BLOCK_FRAMES
        offset = src - block_index * BLOCK_FRAMES
        block = by_index[block_index]
        if block.frame_start != block_index * BLOCK_FRAMES:
            raise EditError(
                f"上传 #{snapshot.upload_id} 的帧块 {block_index} 起始帧不一致"
            )
        if offset >= len(block.values_json):
            raise EditError(
                f"上传 #{snapshot.upload_id} 的帧块 {block_index} 短于所需帧"
            )
        values.append(block.values_json[offset])
    return values
