"""Domain logic: timeline build, flicker scanning and review-record inheritance."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models
from app.material_store import (
    EditError,
    ReelSnapshot,
    load_segment_brightness,
    resolve_reel_snapshots,
    validate_edit_list_ranges,
)

__all__ = [
    "EditError",
    "TimelineFrame",
    "PairInfo",
    "build_timeline",
    "compute_review_list",
]


@dataclass(frozen=True)
class TimelineFrame:
    material_id: str
    src_frame: int
    segment_no: int
    position_in_segment: int
    brightness: float


@dataclass(frozen=True)
class PairInfo:
    """Adjacent timeline pair; ``frame`` is the left frame's timeline index."""

    frame: int
    left: TimelineFrame
    right: TimelineFrame
    bright_left: float
    bright_right: float
    abs_diff: float
    is_cut: bool


def _window_key(frames: list[TimelineFrame]) -> str:
    """Content identity of a window: segment + material + source sequence.

    The key covers segment number, material id, source frame and the offset
    inside the segment, but never the timeline position. A re-cut that keeps
    every segment's frame range intact while moving the segment therefore
    leaves the key unchanged (a shifted window keeps its review record), while
    shrinking/extending a segment or replacing a source frame changes offsets
    or frames and yields a new key (re-watch; old submitted page returned).
    """
    payload = [
        (f.segment_no, f.material_id, f.src_frame, f.position_in_segment)
        for f in frames
    ]
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    )
    return digest.hexdigest()[:32]


def build_timeline(
    db: Session,
    edit_list: models.EditList,
    snapshots: dict[str, ReelSnapshot] | None = None,
):
    """Return (frames, pairs) for one edit-list version.

    When ``snapshots`` is supplied every reel is pinned to that upload; the
    brightness read then touches only blocks intersecting the segments.  When
    omitted (e.g. the eager check on edit-list arrival) only frame counts are
    needed, so no brightness is read.
    """
    segments = list(edit_list.segments)
    if snapshots is None:
        # Frame-count-only validation: no brightness is selected.
        validate_edit_list_ranges(db, segments)
        return [], []

    block_cache: dict[tuple[int, int], models.MaterialBlock] = {}
    segment_values: dict[int, list[float]] = {}
    for seg in segments:
        snapshot = snapshots[seg.material_id]
        segment_values[seg.segment_no] = load_segment_brightness(
            db,
            snapshot,
            seg.src_start,
            seg.src_end,
            cache=block_cache,
        )

    frames: list[TimelineFrame] = []
    for seg in segments:
        values = segment_values[seg.segment_no]
        for offset, (src, value) in enumerate(
            zip(range(seg.src_start, seg.src_end + 1), values)
        ):
            frames.append(
                TimelineFrame(
                    material_id=seg.material_id,
                    src_frame=src,
                    segment_no=seg.segment_no,
                    position_in_segment=offset,
                    brightness=value,
                )
            )

    pairs: list[PairInfo] = []
    for i in range(len(frames) - 1):
        left, right = frames[i], frames[i + 1]
        bl = left.brightness
        br = right.brightness
        pairs.append(
            PairInfo(
                frame=i,
                left=left,
                right=right,
                bright_left=bl,
                bright_right=br,
                abs_diff=abs(br - bl),
                is_cut=left.segment_no != right.segment_no,
            )
        )
    return frames, pairs


def compute_review_list(
    db: Session,
    edit_list: models.EditList,
    n: int,
    d: float,
    k: int,
    stride: int = 1,
) -> models.ReviewList:
    """Scan the spliced timeline and persist a new review list.

    Selection rule (按片方设定的 N、D、K):
      * every sliding N-frame window counts adjacent pairs whose absolute
        brightness difference reaches D;
      * only windows whose count exceeds K AND contain at least one
        over-threshold pair sitting on a cut are listed;
      * each listed cut jump is annotated with the cut segment number and the
        source frames on both sides.

    Material consistency:
      * every reel is pinned to one committed upload id for the whole scan;
      * frame counts and brightness for that reel come from the same pinned
        upload, so a concurrent overwrite mid-read cannot mix versions;
      * all reels are pinned up front, before any brightness is read;
      * any read past the pinned upload's frame count aborts with EditError
        before the review list is written (caller rolls back, old lists and
        review ledger stay intact).

    Re-review inheritance (改剪):
      * window identity is the segment/source-frame sequence (window_key);
      * unchanged windows keep their existing review record even if shifted;
      * windows whose segment or source frames changed are re-watched and the
        previous submitted page is returned (status -> returned).
    """
    material_ids = {seg.material_id for seg in edit_list.segments}
    snapshots = resolve_reel_snapshots(db, material_ids)
    frames, pairs = build_timeline(db, edit_list, snapshots)
    if len(frames) < n:
        raise EditError(
            f"成片共 {len(frames)} 帧，短于窗口 N={n}，无法形成窗口"
        )

    review_list = models.ReviewList(
        edit_list_id=edit_list.id,
        window_size=n,
        stride=stride,
        threshold=float(d),
        max_allowed=k,
        total_frames=len(frames),
        flagged_count=0,
    )
    db.add(review_list)
    db.flush()

    # Existing ledger records, keyed by content identity.
    existing: dict[str, models.WindowReview] = {
        r.window_key: r
        for r in db.scalars(select(models.WindowReview)).all()
    }
    seen_keys: set[str] = set()
    flagged = 0

    for start in range(0, len(frames) - n + 1, stride):
        window_frames = frames[start : start + n]
        window_pairs = [p for p in pairs if start <= p.frame < start + n - 1]
        jumps = [p for p in window_pairs if p.abs_diff >= d]
        cut_jumps = [p for p in jumps if p.is_cut]
        if len(jumps) <= k or not cut_jumps:
            continue  # 次数未超 K，或没有一次跳变落在剪口

        flagged += 1
        key = _window_key(window_frames)
        seen_keys.add(key)
        record = existing.get(key)
        inherited = record is not None and record.status == "submitted"

        window = models.ReviewWindow(
            review_list_id=review_list.id,
            start_frame=start,
            end_frame=start + n - 1,
            window_key=key,
            jump_count=len(jumps),
            cut_jump_count=len(cut_jumps),
            contains_cut=any(p.is_cut for p in window_pairs),
            inherited=inherited,
        )
        db.add(window)
        db.flush()

        for pair in jumps:
            cut_no = pair.left.segment_no if pair.is_cut else None
            db.add(
                models.WindowJump(
                    window_id=window.id,
                    pair_index=pair.frame - start,
                    timeline_frame=pair.frame,
                    brightness_before=pair.bright_left,
                    brightness_after=pair.bright_right,
                    abs_diff=pair.abs_diff,
                    is_cut=pair.is_cut,
                    cut_segment_no=cut_no,
                    left_material_id=pair.left.material_id,
                    left_src_frame=pair.left.src_frame,
                    right_material_id=pair.right.material_id,
                    right_src_frame=pair.right.src_frame,
                )
            )

        if record is None:
            db.add(
                models.WindowReview(
                    window_key=key,
                    status="pending",
                    last_seen_review_list_id=review_list.id,
                )
            )
        else:
            record.last_seen_review_list_id = review_list.id

    # 旧页提交退回：以前提交过、但本份清单里内容已变（key 消失）的窗口。
    for key, record in existing.items():
        if key not in seen_keys and record.status == "submitted":
            record.status = "returned"
            record.last_seen_review_list_id = review_list.id

    review_list.flagged_count = flagged
    db.flush()
    return review_list
