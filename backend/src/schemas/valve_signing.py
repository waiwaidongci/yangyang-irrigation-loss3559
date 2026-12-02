"""Request contracts for the valve-zone signing reconciliation workflow."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SignLineInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)

    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    score: float = Field(allow_inf_nan=False)
    probability: float | None = Field(default=None, ge=0, le=1)


class HeldoutSampleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)

    score: float = Field(allow_inf_nan=False)
    confirmed_loss: int = Field(ge=0, le=1)


class LedgerCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=120)
    dataset_id: UUID | None = None
    run_id: UUID | None = None
    lines: list[SignLineInput] = Field(min_length=1, max_length=5000)
    heldout: list[HeldoutSampleInput] = Field(default_factory=list, max_length=5000)
    estimate: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    estimate_source: str = Field(default="spot_check", min_length=1, max_length=64)
    request_key: str | None = Field(default=None, min_length=1, max_length=96)

    @model_validator(mode="after")
    def _line_ids_unique_and_calibrated(self) -> "LedgerCreateInput":
        identifiers = [line.id for line in self.lines]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("Line ids must be unique within a batch.")
        if not self.heldout and any(line.probability is None for line in self.lines):
            raise ValueError(
                "Every line needs an explicit probability, or provide heldout samples "
                "to calibrate the scores."
            )
        return self


class EstimatePostInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    estimate: float = Field(ge=0, allow_inf_nan=False)
    source: str = Field(default="spot_check", min_length=1, max_length=64)
    record_ref: str | None = Field(default=None, max_length=120)
    correction_of: str | None = Field(default=None, min_length=1, max_length=64)
    request_key: str | None = Field(default=None, min_length=1, max_length=96)


class IssueInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    line_ids: list[str] | None = Field(default=None, min_length=1, max_length=5000)
    count: int | None = Field(default=None, ge=1, le=5000)
    note: str | None = Field(default=None, min_length=1, max_length=600)
    request_key: str | None = Field(default=None, min_length=1, max_length=96)

    @model_validator(mode="after")
    def _selection_present(self) -> "IssueInput":
        if self.line_ids is None and self.count is None:
            raise ValueError("Provide either line_ids or count (highest-score priority).")
        if self.line_ids is not None:
            if len(set(self.line_ids)) != len(self.line_ids):
                raise ValueError("line_ids must not contain duplicates.")
        return self


def ledger_payload(data: LedgerCreateInput) -> dict[str, Any]:
    return {
        "name": data.name,
        "dataset_id": str(data.dataset_id) if data.dataset_id else None,
        "run_id": str(data.run_id) if data.run_id else None,
        "lines": [line.model_dump() for line in data.lines],
        "heldout": [sample.model_dump() for sample in data.heldout],
        "estimate": data.estimate,
        "estimate_source": data.estimate_source,
    }
