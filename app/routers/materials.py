"""Material endpoints: upload per-frame brightness (same frame rate assumed)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models, schemas
from app.database import get_db

router = APIRouter(prefix="/materials", tags=["素材"])


@router.post("", response_model=schemas.MaterialOut, status_code=201)
def upsert_material(payload: schemas.MaterialIn, db: Session = Depends(get_db)):
    """登记/覆盖一个素材的逐帧亮度。"""
    existing = db.get(models.Material, payload.material_id)
    if existing is not None:
        existing.frame_count = len(payload.brightness)
        existing.brightness_json = list(payload.brightness)
        db.commit()
        db.refresh(existing)
        return existing
    material = models.Material(
        id=payload.material_id,
        frame_count=len(payload.brightness),
        brightness_json=list(payload.brightness),
    )
    db.add(material)
    db.commit()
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
