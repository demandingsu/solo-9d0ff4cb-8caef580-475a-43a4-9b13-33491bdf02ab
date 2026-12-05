"""Edit-list endpoints: each submission is stored as an immutable new version."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app import models, schemas
from app.database import get_db
from app.services import EditError, build_timeline

router = APIRouter(prefix="/edit-lists", tags=["剪辑单"])


def _segment_out(seg: models.Segment) -> schemas.SegmentOut:
    return schemas.SegmentOut(
        position=seg.position,
        segment_no=seg.segment_no,
        material_id=seg.material_id,
        src_start=seg.src_start,
        src_end=seg.src_end,
        frame_count=seg.src_end - seg.src_start + 1,
    )


def _edit_list_out(el: models.EditList) -> schemas.EditListOut:
    return schemas.EditListOut(
        id=el.id,
        version=el.version,
        name=el.name,
        note=el.note,
        created_at=el.created_at,
        segments=[_segment_out(s) for s in el.segments],
    )


@router.post("", response_model=schemas.EditListOut, status_code=201)
def create_edit_list(payload: schemas.EditListIn, db: Session = Depends(get_db)):
    """收下一份剪辑单（改剪单），自动分配递增版本号。

    支持“先收改剪再算”：此接口只落库，不触发计算。收单时只用当前已提交
    上传的**帧数**核对取帧范围，不读亮度。
    """
    max_version = db.scalar(select(func.max(models.EditList.version))) or 0
    edit_list = models.EditList(
        version=max_version + 1, name=payload.name, note=payload.note
    )
    db.add(edit_list)
    db.flush()

    nos: set[int] = set()
    for position, seg in enumerate(payload.segments):
        if seg.segment_no in nos:
            db.rollback()
            raise HTTPException(
                422, f"片段编号 {seg.segment_no} 在同一剪辑单内重复"
            )
        nos.add(seg.segment_no)
        db.add(
            models.Segment(
                edit_list_id=edit_list.id,
                position=position,
                segment_no=seg.segment_no,
                material_id=seg.material_id,
                src_start=seg.src_start,
                src_end=seg.src_end,
            )
        )
    db.flush()

    # Frame-count-only validation: no brightness is read when accepting.
    try:
        build_timeline(db, edit_list)
    except EditError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc

    db.commit()
    db.refresh(edit_list)
    return _edit_list_out(edit_list)


@router.get("", response_model=list[schemas.EditListOut])
def list_edit_lists(db: Session = Depends(get_db)):
    rows = db.scalars(
        select(models.EditList)
        .options(selectinload(models.EditList.segments))
        .order_by(models.EditList.version)
    ).all()
    return [_edit_list_out(el) for el in rows]


@router.get("/{edit_list_id}", response_model=schemas.EditListOut)
def get_edit_list(edit_list_id: int, db: Session = Depends(get_db)):
    el = db.scalar(
        select(models.EditList)
        .where(models.EditList.id == edit_list_id)
        .options(selectinload(models.EditList.segments))
    )
    if el is None:
        raise HTTPException(404, f"剪辑单 {edit_list_id} 不存在")
    return _edit_list_out(el)
