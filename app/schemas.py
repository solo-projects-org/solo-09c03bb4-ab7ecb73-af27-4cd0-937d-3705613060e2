"""请求 / 响应模型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class GridCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class GridOut(BaseModel):
    id: int
    name: str


class ExposuresCreate(BaseModel):
    labels: list[str] = Field(min_length=1)

    @field_validator("labels")
    @classmethod
    def _no_duplicates(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("labels 中存在重复项")
        return v


class ExposureOut(BaseModel):
    id: int
    label: str
    canonical_id: int
    canonical_label: str
    is_canonical: bool


class ExposuresOut(BaseModel):
    grid_id: int
    exposures: list[ExposureOut]


class ImageCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["original", "stack"]
    readable: bool = True
    weights: dict[str, int] = Field(default_factory=dict)

    @field_validator("weights")
    @classmethod
    def _nonzero_weights(cls, v: dict[str, int]) -> dict[str, int]:
        zeros = sorted(k for k, w in v.items() if w == 0)
        if zeros:
            raise ValueError(f"权重必须为非零整数,以下曝光权重为 0: {zeros}")
        return v


class ImageOut(BaseModel):
    id: int
    grid_id: int
    name: str
    kind: str
    readable: bool
    # 按保留标签聚合后的权重(同一曝光的多个标签权重相加,省略和为零的项)
    weights: dict[str, int]


class ImagesOut(BaseModel):
    grid_id: int
    images: list[ImageOut]


class ReadabilityUpdate(BaseModel):
    readable: bool


class LabelMergeRequest(BaseModel):
    """标签归并:把 merge_labels 下登记的曝光并入 keep_label 所指曝光。"""

    keep_label: str = Field(min_length=1, max_length=200)
    merge_labels: list[str] = Field(min_length=1)

    @field_validator("merge_labels")
    @classmethod
    def _no_duplicates(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("merge_labels 中存在重复项")
        return v

    @model_validator(mode="after")
    def _keep_not_merged(self) -> "LabelMergeRequest":
        if self.keep_label in self.merge_labels:
            raise ValueError("keep_label 不能同时出现在 merge_labels 中")
        return self


class LabelMappingOut(BaseModel):
    label: str
    canonical_label: str
    is_canonical: bool


class LabelMergeOut(BaseModel):
    grid_id: int
    keep_label: str
    merged_labels: list[str]
    # 归并后本网格全部标签 → 最终保留标签的归属
    mappings: list[LabelMappingOut]
    # 因本次归属变化退回重算的未签发方案
    invalidated_plan_ids: list[int]


class ReconstructionRequest(BaseModel):
    old_image_id: int
    bad_exposures: list[str] = Field(default_factory=list)


class PlanTermOut(BaseModel):
    image_id: int
    image_name: str
    numerator: int
    denominator: int
    coefficient: str  # 形如 "3/2"、"-3"、"1"


class PlanOut(BaseModel):
    id: int
    grid_id: int
    old_image_id: int
    old_image_name: str
    status: str
    # 试算时刻的坏曝光标签与目标权重快照;已签发方案永远按试算时标签返回
    bad_exposures: list[str]
    target_weights: dict[str, int]
    terms: list[PlanTermOut]
