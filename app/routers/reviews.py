"""Review endpoints: compute lists, query current/previous lists, submit reviews."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app import models, schemas
from app.database import get_db
from app.services import EditError, compute_review_list

router = APIRouter(tags=["复看清单"])


def _load_edit_list(db: Session, edit_list_id: int | None) -> models.EditList:
    stmt = (
        select(models.EditList)
        .options(selectinload(models.EditList.segments))
        .order_by(models.EditList.version.desc())
    )
    if edit_list_id is not None:
        el = db.scalar(stmt.where(models.EditList.id == edit_list_id))
        if el is None:
            raise HTTPException(404, f"剪辑单 {edit_list_id} 不存在")
        return el
    el = db.scalar(stmt)
    if el is None:
        raise HTTPException(404, "尚无剪辑单，请先 POST /edit-lists")
    return el


def _window_out(
    window: models.ReviewWindow, statuses: dict[str, str]
) -> schemas.WindowOut:
    return schemas.WindowOut(
        id=window.id,
        start_frame=window.start_frame,
        end_frame=window.end_frame,
        window_key=window.window_key,
        jump_count=window.jump_count,
        cut_jump_count=window.cut_jump_count,
        contains_cut=window.contains_cut,
        review_status=statuses.get(window.window_key, "pending"),
        inherited=window.inherited,
        jumps=[
            schemas.JumpOut(
                pair_index=j.pair_index,
                timeline_frame=j.timeline_frame,
                brightness_before=j.brightness_before,
                brightness_after=j.brightness_after,
                abs_diff=j.abs_diff,
                is_cut=j.is_cut,
                cut_segment_no=j.cut_segment_no,
                left_material_id=j.left_material_id,
                left_src_frame=j.left_src_frame,
                right_material_id=j.right_material_id,
                right_src_frame=j.right_src_frame,
            )
            for j in window.jumps
        ],
    )


def _list_out(
    rl: models.ReviewList, db: Session, with_windows: bool
) -> schemas.ReviewListOut | schemas.ReviewListSummary:
    el = db.get(models.EditList, rl.edit_list_id)
    summary_kwargs = dict(
        id=rl.id,
        edit_list_id=el.id,
        edit_list_version=el.version,
        edit_list_name=el.name,
        window_size=rl.window_size,
        threshold=rl.threshold,
        max_allowed=rl.max_allowed,
        stride=rl.stride,
        total_frames=rl.total_frames,
        flagged_count=rl.flagged_count,
        created_at=rl.created_at,
    )
    if not with_windows:
        return schemas.ReviewListSummary(**summary_kwargs)

    statuses = {
        r.window_key: r.status
        for r in db.scalars(select(models.WindowReview)).all()
    }
    return schemas.ReviewListOut(
        **summary_kwargs,
        windows=[_window_out(w, statuses) for w in rl.windows],
    )


@router.post(
    "/review-lists",
    response_model=schemas.ReviewListOut,
    status_code=201,
    summary="按 N/D/K 计算复看清单",
)
def create_review_list(payload: schemas.ComputeIn, db: Session = Depends(get_db)):
    """计算并持久化一份清单。

    改剪两种顺序都支持：可先 POST /edit-lists 收改剪再调本接口；
    也可先调本接口算旧单，确认改剪后再算新单——重算期间上一份清单仍可查。
    每份清单都带 ``edit_list_id`` / ``edit_list_version`` 标明所据剪辑单。
    """
    edit_list = _load_edit_list(db, payload.edit_list_id)
    try:
        rl = compute_review_list(
            db,
            edit_list,
            n=payload.n,
            d=payload.d,
            k=payload.k,
            stride=payload.stride,
        )
        db.commit()
    except EditError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc

    db.refresh(rl)
    return _list_out(rl, db, with_windows=True)


@router.get(
    "/review-lists",
    response_model=list[schemas.ReviewListSummary],
    summary="全部清单（含历史，标明所据剪辑单）",
)
def list_review_lists(db: Session = Depends(get_db)):
    rows = db.scalars(
        select(models.ReviewList).order_by(models.ReviewList.id)
    ).all()
    return [_list_out(rl, db, with_windows=False) for rl in rows]


@router.get(
    "/review-lists/{review_list_id}",
    response_model=schemas.ReviewListOut,
    summary="取某一份清单（重算时仍可查上一份）",
)
def get_review_list(review_list_id: int, db: Session = Depends(get_db)):
    rl = db.scalar(
        select(models.ReviewList)
        .where(models.ReviewList.id == review_list_id)
        .options(
            selectinload(models.ReviewList.windows).selectinload(
                models.ReviewWindow.jumps
            )
        )
    )
    if rl is None:
        raise HTTPException(404, f"复看清单 {review_list_id} 不存在")
    return _list_out(rl, db, with_windows=True)


@router.post(
    "/reviews",
    response_model=schemas.ReviewRecordOut,
    summary="提交一个窗口的复看结果",
)
def submit_review(payload: schemas.ReviewSubmitIn, db: Session = Depends(get_db)):
    record = db.scalar(
        select(models.WindowReview).where(
            models.WindowReview.window_key == payload.window_key
        )
    )
    if record is None:
        raise HTTPException(
            404,
            f"窗口 {payload.window_key} 不在任何清单中，无法提交复看",
        )
    if record.status == "returned":
        raise HTTPException(
            409,
            "该窗口已因改剪退回（片段或源帧发生变化），须在新清单中重看",
        )
    record.status = "submitted"
    record.note = payload.note
    db.commit()
    db.refresh(record)
    return record


@router.get(
    "/reviews",
    response_model=list[schemas.ReviewRecordOut],
    summary="复看记录台账（pending/submitted/returned）",
)
def list_reviews(db: Session = Depends(get_db)):
    return list(
        db.scalars(
            select(models.WindowReview).order_by(models.WindowReview.id)
        ).all()
    )


@router.get(
    "/reviews/by-key/{window_key}",
    response_model=schemas.ReviewRecordOut,
    summary="按窗口内容身份查复看记录（改剪移位后仍可查）",
)
def get_review_by_key(window_key: str, db: Session = Depends(get_db)):
    record = db.scalar(
        select(models.WindowReview).where(
            models.WindowReview.window_key == window_key
        )
    )
    if record is None:
        raise HTTPException(404, f"窗口 {window_key} 尚无复看记录")
    return record
