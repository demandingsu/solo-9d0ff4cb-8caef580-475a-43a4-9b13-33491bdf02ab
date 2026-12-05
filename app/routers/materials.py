"""Material endpoints: upload per-frame brightness (same frame rate assumed)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models, schemas
from app.database import get_db
from app.material_store import EditError, write_upload

router = APIRouter(prefix="/materials", tags=["素材"])


@router.post("", response_model=schemas.MaterialOut, status_code=201)
def upsert_material(payload: schemas.MaterialIn, db: Session = Depends(get_db)):
    """登记/覆盖一个素材的逐帧亮度。

    每次提交都落成一个新的不可变上传（帧数与亮度同属一次提交），并把素材的
    当前指针指向它；旧上传保留，正在进行的计算不受影响。
    """
    try:
        write_upload(db, payload.material_id, payload.brightness)
        db.commit()
    except EditError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc
    material = db.get(models.Material, payload.material_id)
    db.refresh(material)
    return material


@router.get("", response_model=list[schemas.MaterialOut])
def list_materials(db: Session = Depends(get_db)):
    return list(db.scalars(select(models.Material).order_by(models.Material.id)))


@router.get("/{material_id}", response_model=schemas.MaterialOut)
def get_material(material_id: str, db: Session = Depends(get_db)):
    material = db.get(models.Material, material_id)
    if material is None:
        raise HTTPException(404, f"素材 {material_id} 不存在")
    return material
