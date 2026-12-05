"""Pydantic request/response schemas (also drive the /docs examples)."""
from __future__ import annotations

import datetime as _dt
from typing import Literal

from pydantic import BaseModel, Field, field_validator

ReviewStatus = Literal["pending", "submitted", "returned"]


# ---------- materials ----------

class MaterialIn(BaseModel):
    material_id: str = Field(..., min_length=1, examples=["reel_A"])
    brightness: list[float] = Field(
        ...,
        min_length=1,
        description="逐帧亮度，数组下标即源帧号（0 起）",
        examples=[[50.0, 51.0, 90.0, 52.0]],
    )


class MaterialOut(BaseModel):
    material_id: str = Field(..., validation_alias="id")
    frame_count: int
    created_at: _dt.datetime

    model_config = {"populate_by_name": True, "from_attributes": True}


# ---------- edit lists ----------

class SegmentIn(BaseModel):
    segment_no: int = Field(..., ge=1, description="片段独立编号")
    material_id: str = Field(..., examples=["reel_A"])
    src_start: int = Field(..., ge=0, description="源帧起（含）")
    src_end: int = Field(..., ge=0, description="源帧止（含）")

    @field_validator("src_end")
    @classmethod
    def _check_range(cls, v: int, info) -> int:
        start = info.data.get("src_start")
        if start is not None and v < start:
            raise ValueError("src_end 必须不小于 src_start")
        return v


class EditListIn(BaseModel):
    name: str = Field("", examples=["初剪"])
    note: str = ""
    segments: list[SegmentIn] = Field(..., min_length=1)


class SegmentOut(BaseModel):
    position: int
    segment_no: int
    material_id: str
    src_start: int
    src_end: int
    frame_count: int


class EditListOut(BaseModel):
    id: int
    version: int
    name: str
    note: str
    created_at: _dt.datetime
    segments: list[SegmentOut]


# ---------- computation ----------

class ComputeIn(BaseModel):
    edit_list_id: int | None = Field(
        None, description="所据剪辑单；缺省取最新版本（每份清单都会标明）"
    )
    n: int = Field(..., ge=2, description="窗口帧数 N")
    d: float = Field(..., gt=0, description="亮度绝对差阈值 D（达到即计数）")
    k: int = Field(..., ge=0, description="窗口内允许次数，超过 K 才入选")
    stride: int = Field(1, ge=1, description="窗口滑步，默认逐帧滑动")


class JumpOut(BaseModel):
    pair_index: int
    timeline_frame: int = Field(..., description="跳变对左帧在成片时间线上的帧号")
    brightness_before: float
    brightness_after: float
    abs_diff: float
    is_cut: bool
    cut_segment_no: int | None = Field(
        None, description="剪口编号（剪口=该片段与下一片段的接缝）"
    )
    left_material_id: str | None
    left_src_frame: int | None
    right_material_id: str | None
    right_src_frame: int | None


class WindowOut(BaseModel):
    id: int
    start_frame: int
    end_frame: int
    window_key: str
    jump_count: int
    cut_jump_count: int
    contains_cut: bool
    review_status: ReviewStatus
    inherited: bool
    jumps: list[JumpOut]


class ReviewListOut(BaseModel):
    id: int
    edit_list_id: int
    edit_list_version: int
    edit_list_name: str
    window_size: int
    threshold: float
    max_allowed: int
    stride: int
    total_frames: int
    flagged_count: int
    created_at: _dt.datetime
    windows: list[WindowOut]


class ReviewListSummary(BaseModel):
    id: int
    edit_list_id: int
    edit_list_version: int
    edit_list_name: str
    window_size: int
    threshold: float
    max_allowed: int
    stride: int
    total_frames: int
    flagged_count: int
    created_at: _dt.datetime


# ---------- review records ----------

class ReviewSubmitIn(BaseModel):
    window_key: str = Field(..., min_length=1)
    note: str = Field("", description="复看结论备注")


class ReviewRecordOut(BaseModel):
    window_key: str
    status: ReviewStatus
    note: str
    created_at: _dt.datetime
    updated_at: _dt.datetime
    last_seen_review_list_id: int | None
